# Plays an HLS URL with the Windows Media Foundation adaptive streaming stack (the same family VRChat's AVPro uses on Windows)
# and prints how far behind the live edge the player is actually playing, once per second.
# Latency = (now) - (EXT-X-PROGRAM-DATE-TIME of the frame being played), via AdaptiveMediaSource.GetCorrelatedTimes().
# NOTE: keep this file ASCII-only (Windows PowerShell 5.1 reads BOM-less files as ANSI).
param([Parameter(Mandatory = $true)][string]$Url, [int]$Seconds = 40)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($op, $type) { $t = $asTask.MakeGenericMethod($type).Invoke($null, @($op)); [void]$t.Wait(-1); $t.Result }
[void][Windows.Media.Streaming.Adaptive.AdaptiveMediaSource, Windows.Media.Streaming.Adaptive, ContentType = WindowsRuntime]
[void][Windows.Media.Streaming.Adaptive.AdaptiveMediaSourceCreationResult, Windows.Media.Streaming.Adaptive, ContentType = WindowsRuntime]
[void][Windows.Media.Playback.MediaPlayer, Windows.Media.Playback, ContentType = WindowsRuntime]
[void][Windows.Media.Core.MediaSource, Windows.Media.Core, ContentType = WindowsRuntime]
$res = Await ([Windows.Media.Streaming.Adaptive.AdaptiveMediaSource]::CreateFromUriAsync([Uri]$Url)) ([Windows.Media.Streaming.Adaptive.AdaptiveMediaSourceCreationResult])
if ($res.Status -ne 'Success') { Write-Output ("ERROR create: " + $res.Status); exit 2 }
$ams = $res.MediaSource
Write-Output ("INFO desired_live_offset_ms=" + [math]::Round($ams.DesiredLiveOffset.TotalMilliseconds) + " min_live_offset_ms=" + [math]::Round($ams.MinLiveOffset.TotalMilliseconds) + " max_buffer_ms=" + [math]::Round($ams.MaxBufferDuration.TotalMilliseconds))
$player = New-Object Windows.Media.Playback.MediaPlayer
$player.IsMuted = $true
$player.Source = [Windows.Media.Core.MediaSource]::CreateFromAdaptiveMediaSource($ams)
$player.Play()
$t0 = Get-Date
while (((Get-Date) - $t0).TotalSeconds -lt $Seconds) {
  Start-Sleep -Milliseconds 1000
  try {
    $ct = $ams.GetCorrelatedTimes()
    $st = "" + $player.PlaybackSession.PlaybackState
    if ($ct -and $ct.ProgramDateTime) {
      $lag = ((Get-Date).ToUniversalTime() - $ct.ProgramDateTime.UtcDateTime).TotalMilliseconds
      Write-Output ("SAMPLE t=" + [math]::Round(((Get-Date) - $t0).TotalSeconds, 1) + " state=" + $st + " behind_live_ms=" + [math]::Round($lag) + " pos_s=" + [math]::Round($player.PlaybackSession.Position.TotalSeconds, 1))
    } else {
      Write-Output ("SAMPLE t=" + [math]::Round(((Get-Date) - $t0).TotalSeconds, 1) + " state=" + $st + " (no correlated time yet)")
    }
  } catch { Write-Output ("SAMPLE error " + $_.Exception.Message) }
}
$player.Pause()
$player.Dispose()

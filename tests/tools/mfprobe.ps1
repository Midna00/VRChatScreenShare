param([string]$Url, [int]$Secs = 25)
# Windows の MediaFoundation(VRChat の AVPro が使う経路と同じ土台)で、URL を再生して、映像が来るかを調べる
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Media.Playback.MediaPlayer, Windows.Media.Playback, ContentType = WindowsRuntime]
$null = [Windows.Media.Core.MediaSource, Windows.Media.Core, ContentType = WindowsRuntime]
$p = New-Object Windows.Media.Playback.MediaPlayer
$p.IsMuted = $true
$script:opened = $false; $script:failed = ""
Register-ObjectEvent $p MediaOpened -Action { $script:opened = $true } | Out-Null
Register-ObjectEvent $p MediaFailed -Action { $script:failed = "$($EventArgs.Error) / $($EventArgs.ErrorMessage)" } | Out-Null
$p.Source = [Windows.Media.Core.MediaSource]::CreateFromUri([Uri]$Url)
$p.Play()
$t0 = Get-Date; $w = 0; $h = 0; $pos0 = $null; $pos = 0
while (((Get-Date) - $t0).TotalSeconds -lt $Secs) {
    Start-Sleep -Milliseconds 500
    try { $s = $p.PlaybackSession; $w = $s.NaturalVideoWidth; $h = $s.NaturalVideoHeight; $pos = $s.Position.TotalSeconds } catch {}
    if ($script:failed) { break }
    if ($w -gt 0 -and $null -eq $pos0) { $pos0 = $pos; $tOpen = ((Get-Date) - $t0).TotalSeconds }
    if ($null -ne $pos0 -and ($pos - $pos0) -gt 3) { break }
}
$adv = if ($null -ne $pos0) { [math]::Round($pos - $pos0, 1) } else { 0 }
"opened=$($script:opened) size=${w}x${h} advanced=${adv}s first_size_at=$([math]::Round([double]$tOpen,1))s failed=[$($script:failed)] state=$($p.PlaybackSession.PlaybackState)"
$p.Dispose()

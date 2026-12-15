# Watches the Windows "System Media Transport Controls" (the media info Windows shows on the lock screen / volume flyout)
# and prints one JSON line per second: title, artist, album, playback status, and whether a cover image is available.
# The cover image (PNG) is written atomically to <OutDir>\cover_new.png whenever the track changes.
# This file must stay ASCII-only (Windows PowerShell 5.1 reads BOM-less files as ANSI).
param([Parameter(Mandatory = $true)][string]$OutDir, [string]$Prefer = 'auto')
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)

function Emit($obj) {
  [Console]::Out.WriteLine(($obj | ConvertTo-Json -Compress))
  [Console]::Out.Flush()
}

try {
  Add-Type -AssemblyName System.Runtime.WindowsRuntime
  $asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
  function Await($op, $type) {
    $t = $asTask.MakeGenericMethod($type).Invoke($null, @($op))
    if (-not $t.Wait(3000)) { throw 'WinRT timeout' }
    $t.Result
  }
  [void][Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager, Windows.Media.Control, ContentType = WindowsRuntime]
  [void][Windows.Media.Control.GlobalSystemMediaTransportControlsSessionMediaProperties, Windows.Media.Control, ContentType = WindowsRuntime]
  [void][Windows.Storage.Streams.IRandomAccessStreamWithContentType, Windows.Storage.Streams, ContentType = WindowsRuntime]
  [void][Windows.Storage.Streams.IInputStream, Windows.Storage.Streams, ContentType = WindowsRuntime]
  $asStream = [System.IO.WindowsRuntimeStreamExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsStreamForRead' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IInputStream' } | Select-Object -First 1
  $mgr = Await ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager]::RequestAsync()) ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager])
} catch {
  Emit @{ error = "init: $($_.Exception.Message)"; found = $false }
  exit 2
}

$musicApps = 'spotify|applemusic|itunes|tidal|amazon ?music|zunemusic|media\.player|deezer|youtubemusic|musicbee|foobar2000|aimp|winamp'
$lastKey = ''
$coverKey = ''
$coverTries = 0
while ($true) {
  try {
    $sel = $null
    $sessions = @($mgr.GetSessions())
    if ($Prefer -eq 'spotify') {
      foreach ($x in $sessions) {
        try { if ($x.SourceAppUserModelId -match 'Spotify') { $sel = $x; break } } catch {}
      }
      # Spotify only: never fall back to another app (its title would be shown on the stream)
    } else {
      if ($Prefer -ne 'any') {
        # 'auto' = music players only. Browsers (private videos) need the explicit 'any' choice.
        $sessions = @($sessions | Where-Object { try { $_.SourceAppUserModelId -match $musicApps } catch { $false } })
      }
      $playing = @()
      foreach ($x in $sessions) {
        try {
          $pb = $x.GetPlaybackInfo()
          if ($pb -and "$($pb.PlaybackStatus)" -eq 'Playing') { $playing += $x }
        } catch {}
      }
      if ($playing.Count -gt 0) {
        foreach ($x in $playing) {
          try { if ($x.SourceAppUserModelId -match 'Spotify') { $sel = $x; break } } catch {}
        }
        if (-not $sel) { $sel = $playing[0] }
      } else {
        foreach ($x in $sessions) {
          try { if ($x.SourceAppUserModelId -match 'Spotify') { $sel = $x; break } } catch {}
        }
        if (-not $sel -and $Prefer -eq 'any') { $sel = $mgr.GetCurrentSession() }
        if (-not $sel -and $sessions.Count -gt 0) { $sel = $sessions[0] }
      }
    }
    if (-not $sel) {
      Emit @{ found = $false }
    } else {
      $props = Await ($sel.TryGetMediaPropertiesAsync()) ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionMediaProperties])
      $pb = $sel.GetPlaybackInfo()
      $status = if ($pb) { "$($pb.PlaybackStatus)" } else { '' }
      $tl = $sel.GetTimelineProperties()
      $key = "$($sel.SourceAppUserModelId)|$($props.Title)|$($props.Artist)|$($props.AlbumTitle)"
      if ($key -ne $lastKey) {
        $lastKey = $key
        $coverKey = ''
        $coverTries = 0
      }
      if ((-not $coverKey) -and ($coverTries -lt 4) -and $props.Thumbnail) {
        $coverTries++
        $hasCover = $false
        $st = $null; $stream = $null; $ms = $null
        try {
          $st = Await ($props.Thumbnail.OpenReadAsync()) ([Windows.Storage.Streams.IRandomAccessStreamWithContentType])
          $stream = $asStream.Invoke($null, @($st))
          $ms = New-Object System.IO.MemoryStream
          $stream.CopyTo($ms)
          # M7: another app controls this data; drop anything larger than 10 MB
          if ($ms.Length -gt 0 -and $ms.Length -le 10000000) {
            $tmp = Join-Path $OutDir 'cover_new.tmp'
            $dst = Join-Path $OutDir 'cover_new.png'
            [System.IO.File]::WriteAllBytes($tmp, $ms.ToArray())
            Move-Item -LiteralPath $tmp -Destination $dst -Force
            $hasCover = $true
          }
        } catch { $hasCover = $false }
        finally {
          if ($ms) { try { $ms.Dispose() } catch {} }
          if ($stream) { try { $stream.Dispose() } catch {} }
          if ($st) { try { $st.Dispose() } catch {} }
        }
        if ($hasCover) { $coverKey = $key }
      }
      $posSec = if ($tl) { [math]::Round($tl.Position.TotalSeconds, 2) } else { 0 }
      $endSec = if ($tl) { [math]::Round($tl.EndTime.TotalSeconds, 2) } else { 0 }
      $updSec = 0
      if ($tl -and $tl.LastUpdatedTime.Year -ge 2000) {
        $updSec = [math]::Round($tl.LastUpdatedTime.ToUnixTimeMilliseconds() / 1000.0, 2)
      }
      Emit @{
        found = $true
        app = "$($sel.SourceAppUserModelId)"
        status = $status
        title = "$($props.Title)"
        artist = "$($props.Artist)"
        album = "$($props.AlbumTitle)"
        pos = $posSec
        end = $endSec
        upd = $updSec
        cover_key = $coverKey
      }
    }
  } catch {
    Emit @{ found = $false; error = "$($_.Exception.Message)" }
  }
  Start-Sleep -Milliseconds 1000
}

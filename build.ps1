# Distribution build: creates dist\VRChatScreenShare\ (runs without Python) and a release zip.
# Requires: pip install -r requirements.txt pyinstaller
#           bin\ containing mediamtx.exe, cloudflared.exe, ffmpeg.exe (LGPL shared build) and its DLLs.
# NOTE: keep this file ASCII-only (Windows PowerShell 5.1 reads BOM-less files as ANSI).
# Usage: .\build.ps1 [-Sign]   (-Sign signs our own executables with the one code-signing certificate in CurrentUser\My)
# Native commands write progress to stderr, which PowerShell 5.1 treats as an error under 'Stop'.
# So use 'Continue' and check $LASTEXITCODE explicitly.
param([switch]$Sign)
$ErrorActionPreference = 'Continue'
Set-Location -LiteralPath $PSScriptRoot
$version = (Select-String -Path server.py -Pattern 'VERSION = "([\d.]+)"').Matches[0].Groups[1].Value
$name = 'VRChatScreenShare'

foreach ($f in 'bin\mediamtx.exe', 'bin\cloudflared.exe', 'bin\ffmpeg.exe', 'bin\avcodec-62.dll', 'ui\index.html', 'scripts\smtc_watch.ps1', 'tools\proccap.cs') {
    if (-not (Test-Path $f)) { throw "Missing required file: $f" }
}

Write-Host '== proccap (per-app audio capture helper)'
# Compiled with the C# compiler that ships with Windows (csc.exe, C# 5). Rebuilt only when the source is newer.
$csc = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
if ((-not (Test-Path 'bin\proccap.exe')) -or ((Get-Item 'tools\proccap.cs').LastWriteTime -gt (Get-Item 'bin\proccap.exe').LastWriteTime)) {
    if (-not (Test-Path $csc)) { throw 'csc.exe not found (needed to build bin\proccap.exe)' }
    & $csc /nologo /optimize+ /target:exe /platform:x64 /codepage:65001 "/out:$PSScriptRoot\bin\proccap.exe" "$PSScriptRoot\tools\proccap.cs"
    if ($LASTEXITCODE -ne 0) { throw 'proccap build failed' }
}

Write-Host '== tests'
$testOut = python -X utf8 -m unittest discover -s tests 2>&1 | ForEach-Object { "$_" }
if ($LASTEXITCODE -ne 0) {
    $testOut | Out-File -Encoding utf8 build-test-failure.log
    $testOut | Select-String -Pattern '^(ERROR|FAIL):' -Context 0,25 | ForEach-Object { $_.Line; $_.Context.PostContext }
    throw 'tests failed (details: build-test-failure.log)'
}

Write-Host '== icon'
python tools\make_icon.py

Write-Host '== PyInstaller'
# Paths must be absolute: with --specpath, relative --add-data paths are resolved against the spec folder.
$root = $PSScriptRoot
python -m PyInstaller --noconfirm --clean --name $name --noconsole --icon "$root\assets\icon.ico" `
    --add-data "$root\ui;ui" --add-data "$root\bin;bin" --add-data "$root\scripts;scripts" `
    --exclude-module tkinter --exclude-module unittest --exclude-module pydoc `
    --distpath "$root\dist" --workpath "$root\build\work" --specpath "$root\build" "$root\main.py"
if ($LASTEXITCODE -ne 0) { throw 'PyInstaller failed' }

# PyInstaller also copies the FFmpeg DLLs that bin\ffmpeg.exe needs next to python (unused: ffmpeg.exe loads its own copies in bin)
Write-Host '== drop duplicated FFmpeg DLLs'
python -X utf8 tools\release_checks.py dedupe "$root\dist\$name"
if ($LASTEXITCODE -ne 0) { throw 'Could not drop the duplicated FFmpeg DLLs' }

Write-Host '== docs'
Copy-Item README.md, THIRD_PARTY_NOTICES.md "dist\$name\" -Force -ErrorAction Stop

if ($Sign) {
    Write-Host '== sign'
    $certs = @(Get-ChildItem Cert:\CurrentUser\My -CodeSigningCert | Where-Object { $_.NotAfter -gt (Get-Date) })
    if ($certs.Count -ne 1) { throw "Expected exactly one code-signing certificate in CurrentUser\My, found $($certs.Count)" }
    # Only our own binaries. Third-party ones (ffmpeg, mediamtx, cloudflared) keep their original files.
    foreach ($f in "dist\$name\$name.exe", "dist\$name\_internal\bin\proccap.exe") {
        $null = Set-AuthenticodeSignature -FilePath $f -Certificate $certs[0] -HashAlgorithm SHA256
        $chk = Get-AuthenticodeSignature $f
        if ((-not $chk.SignerCertificate) -or ($chk.SignerCertificate.Thumbprint -ne $certs[0].Thumbprint)) { throw "signing failed: $f ($($chk.StatusMessage))" }
        Write-Host ("signed: $f  [" + $chk.Status + "]")
    }
}

Write-Host '== zip'
$zip = "dist\$name-$version-win64.zip"
if (Test-Path $zip) { Remove-Item $zip -Force }
Compress-Archive -Path "dist\$name" -DestinationPath $zip -CompressionLevel Optimal
$mb = [math]::Round((Get-Item $zip).Length / 1MB, 1)
Write-Host "done: $zip ($mb MB)"

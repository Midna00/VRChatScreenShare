# Release helper: bump VERSION (optional), test, build, sign, create zip + SHA256SUMS.txt, and deploy locally.
# NOTE: keep this file ASCII-only (Windows PowerShell 5.1 reads BOM-less files as ANSI).
# Usage:
#   .\release.ps1 -Version 1.0.1
#   .\release.ps1                  (builds current VERSION in server.py)
#   .\release.ps1 -SkipTests -NoSign      (zip gets -UNTESTED / -UNSIGNED in its name: never publish it)
#   .\release.ps1 -CertThumbprint <40 hex>  (pick the signing cert when more than one pinned cert is installed)
param(
    [string]$Version = '',
    [switch]$SkipTests,
    [switch]$NoSign,
    [string]$CertThumbprint = '',
    [string]$DeployDir = 'C:\APP\VRChatScreenShare_new'
)

$ErrorActionPreference = 'Continue'
Set-Location -LiteralPath $PSScriptRoot
$root = $PSScriptRoot
$name = 'VRChatScreenShare'
$repo = 'Midna00/VRChatScreenShare'

if ($Version) {
    if ($Version -notmatch '^\d+\.\d+\.\d+$') {
        throw "Version must be like 1.0.1 (got: $Version)"
    }
    $srvPath = Join-Path $root 'server.py'
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    $text = [System.IO.File]::ReadAllText($srvPath, $utf8NoBom)
    $updated = [regex]::Replace($text, 'VERSION = "[\d.]+"', ('VERSION = "' + $Version + '"'), 1)
    if ($updated -eq $text) {
        Write-Host "VERSION in server.py is already $Version"
    } else {
        [System.IO.File]::WriteAllText($srvPath, $updated, $utf8NoBom)
        Write-Host "Updated server.py VERSION -> $Version"
    }
}

$m = Select-String -Path 'server.py' -Pattern 'VERSION = "([\d.]+)"'
if (-not $m) { throw 'Could not read VERSION from server.py' }
$ver = $m.Matches[0].Groups[1].Value
Write-Host "== Building $name v$ver"

foreach ($f in 'bin\mediamtx.exe', 'bin\cloudflared.exe', 'bin\ffmpeg.exe', 'bin\avcodec-62.dll', 'ui\index.html', 'scripts\smtc_watch.ps1', 'tools\proccap.cs') {
    if (-not (Test-Path $f)) { throw "Missing required file: $f" }
}

# S16: build only with the pinned tool versions and the known bundled parts
Write-Host '== reproducibility checks'
python -X utf8 tools\release_checks.py lock
if ($LASTEXITCODE -ne 0) { throw 'Installed packages differ from requirements.lock' }
python -X utf8 tools\release_checks.py bin
if ($LASTEXITCODE -ne 0) { throw 'bin\ files differ from bin\SHA256.txt (if you replaced a part on purpose: python tools\release_checks.py bin --write)' }

# M23: never /MIR into a folder that is not a dedicated deploy folder
if ($DeployDir -and ((Split-Path -Leaf $DeployDir) -notmatch '(?i)_new$')) {
    throw "DeployDir must be a dedicated folder whose name ends with _new (got: $DeployDir). Use -DeployDir '' to skip."
}

Write-Host '== proccap'
$csc = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
if ((-not (Test-Path 'bin\proccap.exe')) -or ((Get-Item 'tools\proccap.cs').LastWriteTime -gt (Get-Item 'bin\proccap.exe').LastWriteTime)) {
    if (-not (Test-Path $csc)) { throw 'csc.exe not found' }
    & $csc /nologo /optimize+ /target:exe /platform:x64 /codepage:65001 "/out:$root\bin\proccap.exe" "$root\tools\proccap.cs"
    if ($LASTEXITCODE -ne 0) { throw 'proccap build failed' }
}

if (-not $SkipTests) {
    Write-Host '== tests'
    # S15: run every test module (a fixed list missed the v1.2.2 bug)
    python -X utf8 -B -W ignore -m unittest discover -s tests -t .
    if ($LASTEXITCODE -ne 0) { throw 'tests failed' }
}

Write-Host '== icon'
python tools\make_icon.py
if ($LASTEXITCODE -ne 0) { throw 'make_icon failed' }

Write-Host '== PyInstaller'
$stage = Join-Path $root 'build\stage'
if (-not (Test-Path 'dist')) { New-Item -ItemType Directory -Path 'dist' | Out-Null }
python -m PyInstaller --noconfirm --clean --name $name --noconsole --icon "$root\assets\icon.ico" `
    --add-data "$root\ui;ui" --add-data "$root\bin;bin" --add-data "$root\scripts;scripts" `
    --collect-all yt_dlp --collect-all yt_dlp_ejs `
    --exclude-module tkinter --exclude-module unittest --exclude-module pydoc `
    --distpath "$stage" --workpath "$root\build\work" --specpath "$root\build" "$root\main.py"
if ($LASTEXITCODE -ne 0) { throw 'PyInstaller failed' }

$appOut = Join-Path $stage $name
# PyInstaller also copies the FFmpeg DLLs that bin\ffmpeg.exe needs next to python. ffmpeg.exe loads its own copies in bin,
# so the extra copies only make the zip about 70 MB bigger.
Write-Host '== drop duplicated FFmpeg DLLs'
python -X utf8 tools\release_checks.py dedupe "$appOut"
if ($LASTEXITCODE -ne 0) { throw 'Could not drop the duplicated FFmpeg DLLs' }
Write-Host '== docs'
Copy-Item README.md, THIRD_PARTY_NOTICES.md "$appOut\" -Force -ErrorAction Stop
# S10 / S13: the ZIP gets a short README.txt (how to start, SmartScreen, uninstall) and the full license texts
Copy-Item README.txt "$appOut\" -Force -ErrorAction Stop
Copy-Item licenses "$appOut\licenses" -Recurse -Force -ErrorAction Stop

if (-not $NoSign) {
    Write-Host '== sign'
    # R2 / M23: ask app_updater itself for the pinned thumbprints (no regex over the source)
    $allowedThumbs = @((python -X utf8 tools\release_checks.py thumbprints) -split '\s+' | Where-Object { $_ -match '^[0-9A-F]{40}$' })
    if ($LASTEXITCODE -ne 0 -or $allowedThumbs.Count -lt 1) { throw 'Could not read ALLOWED_SIGNER_THUMBPRINTS from app_updater.py' }
    $certs = @(Get-ChildItem Cert:\CurrentUser\My -CodeSigningCert -ErrorAction Stop | Where-Object {
        ($_.NotAfter -gt (Get-Date)) -and ($allowedThumbs -contains $_.Thumbprint.ToUpperInvariant())
    })
    # C4: during a certificate change both certs are pinned; never pick one silently
    if ($CertThumbprint) {
        $certs = @($certs | Where-Object { $_.Thumbprint.ToUpperInvariant() -eq $CertThumbprint.Trim().ToUpperInvariant() })
    }
    if ($certs.Count -lt 1) {
        throw ('No valid pinned code-signing certificate found in Cert:\CurrentUser\My (allowed: ' + ($allowedThumbs -join ', ') + ')')
    }
    if ($certs.Count -gt 1) {
        throw ('More than one pinned certificate is installed. Choose one with -CertThumbprint: ' + (($certs | ForEach-Object { $_.Thumbprint }) -join ', '))
    }
    $cert = $certs[0]
    $daysLeft = [int]($cert.NotAfter - (Get-Date)).TotalDays
    if ($daysLeft -lt 180) { Write-Warning "The signing certificate expires in $daysLeft days. Follow docs/11 (certificate change) now." }
    Write-Host ("cert: $($cert.Subject) [$($cert.Thumbprint)]")

    function Sign-FilePinned([string]$targetPath) {
        # M20: a signature without a timestamp dies with the certificate, so never fall back to one
        $sig = $null
        foreach ($tsa in 'http://timestamp.digicert.com', 'http://timestamp.sectigo.com') {
            $sig = Set-AuthenticodeSignature -FilePath $targetPath -Certificate $cert -HashAlgorithm SHA256 -TimestampServer $tsa -ErrorAction SilentlyContinue
            if ($sig -and $sig.SignerCertificate -and $sig.TimeStamperCertificate) { break }
            Write-Warning "Timestamp server failed ($tsa): $targetPath"
            $sig = $null
        }
        if (-not $sig) { throw "No timestamp server answered. Check the network and run again: $targetPath" }
        $chk = Get-AuthenticodeSignature -LiteralPath $targetPath -ErrorAction Stop
        if ((-not $chk.SignerCertificate) -or ($chk.SignerCertificate.Thumbprint.ToUpperInvariant() -ne $cert.Thumbprint.ToUpperInvariant())) {
            throw "signing failed: $targetPath ($($chk.StatusMessage))"
        }
        if (-not $chk.TimeStamperCertificate) { throw "signed without a timestamp: $targetPath" }
        Write-Host ("signed: $targetPath  [" + $chk.Status + "]")
    }

    foreach ($f in "$appOut\$name.exe", "$appOut\_internal\bin\proccap.exe") {
        Sign-FilePinned $f
    }

    # A6: Write version manifest + full-package signed catalog (.cat) covering all files including _internal
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    $manifestPath = Join-Path $appOut 'release_manifest.json'
    $manifestJson = "{`"app`":`"$name`",`"version`":`"$ver`"}"
    [System.IO.File]::WriteAllText($manifestPath, $manifestJson + "`r`n", $utf8NoBom)

    $tmpCat = Join-Path $root "build\$name.cat"
    if (Test-Path $tmpCat) { Remove-Item $tmpCat -Force -ErrorAction Stop }
    New-FileCatalog -CatalogFilePath $tmpCat -Path $appOut -CatalogVersion 2.0 -ErrorAction Stop | Out-Null
    Sign-FilePinned $tmpCat
    Copy-Item $tmpCat (Join-Path $appOut "$name.cat") -Force -ErrorAction Stop
    Remove-Item $tmpCat -Force -ErrorAction SilentlyContinue

    # R2 + A6 self-check: run the real app_updater verifier against the built package before zipping
    Write-Host '== verify signed package'
    $env:VRC_VERIFY_DIR = $appOut
    $env:VRC_VERIFY_VER = $ver
    python -X utf8 -c "import os, pathlib, app_updater; app_updater.verify_release_package(pathlib.Path(os.environ['VRC_VERIFY_DIR']), expected_version=os.environ['VRC_VERIFY_VER']); print('package verify OK')"
    if ($LASTEXITCODE -ne 0) { throw 'verify_release_package self-check failed' }
}

# S17: start the built exe once before shipping it (data folders point to a temp folder)
Write-Host '== smoke test (start the built exe)'
python -X utf8 tools\release_checks.py smoke "$appOut"
if ($LASTEXITCODE -ne 0) { throw 'The built exe did not start' }

Write-Host '== zip & SHA256SUMS.txt'
# M23: a zip that skipped signing or tests gets a name the auto-updater never accepts
$tag = ''
if ($NoSign) { $tag += '-UNSIGNED' }
if ($SkipTests) { $tag += '-UNTESTED' }
$zipName = "$name-$ver-win64$tag.zip"
$zip = Join-Path 'dist' $zipName
if (Test-Path $zip) { Remove-Item $zip -Force -ErrorAction Stop }
Compress-Archive -Path "$appOut" -DestinationPath $zip -CompressionLevel Optimal -ErrorAction Stop
$sha = (Get-FileHash -Path $zip -Algorithm SHA256 -ErrorAction Stop).Hash.ToLowerInvariant()
if ($sha -notmatch '^[0-9a-f]{64}$') { throw "Invalid SHA-256 hash: $sha" }
$sumsPath = Join-Path $root ("dist\SHA256SUMS$tag.txt")
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[System.IO.File]::WriteAllText($sumsPath, "$sha  $zipName`r`n", $utf8NoBom)
$mb = [math]::Round((Get-Item $zip -ErrorAction Stop).Length / 1MB, 1)
Write-Host "zip:  $zip ($mb MB)"
Write-Host "sha:  $sha"
Write-Host "sums: $sumsPath"
if ($tag) { Write-Warning "This build is$tag. Do NOT publish it." }

if ($DeployDir -and (Test-Path $DeployDir)) {
    Write-Host "== deploy to $DeployDir"
    robocopy "$appOut" $DeployDir /MIR /NFL /NDL /NJH /NJS /NP | Out-Null
    if ($LASTEXITCODE -ge 8) { throw "robocopy deploy failed (exit $LASTEXITCODE)" }
    Write-Host "deployed: $DeployDir\$name.exe"
}

Write-Host ''
Write-Host '=== Next step: Publish on GitHub Releases ==='
Write-Host "1. Open: https://github.com/$repo/releases/new?tag=v$ver"
Write-Host "2. Set tag: v$ver  (Title: v$ver)"
Write-Host "3. Attach BOTH files from dist\ :"
Write-Host "     - $root\dist\$zipName"
Write-Host "     - $root\dist\SHA256SUMS.txt"
Write-Host '4. Click "Publish release".'

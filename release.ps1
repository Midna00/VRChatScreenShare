# Release helper: bump VERSION (optional), test, build, sign, create zip + SHA256SUMS.txt, and deploy locally.
# NOTE: keep this file ASCII-only (Windows PowerShell 5.1 reads BOM-less files as ANSI).
# Usage:
#   .\release.ps1 -Version 1.0.1
#   .\release.ps1                  (builds current VERSION in server.py)
#   .\release.ps1 -SkipTests -NoSign
param(
    [string]$Version = '',
    [switch]$SkipTests,
    [switch]$NoSign,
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

Write-Host '== proccap'
$csc = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
if ((-not (Test-Path 'bin\proccap.exe')) -or ((Get-Item 'tools\proccap.cs').LastWriteTime -gt (Get-Item 'bin\proccap.exe').LastWriteTime)) {
    if (-not (Test-Path $csc)) { throw 'csc.exe not found' }
    & $csc /nologo /optimize+ /target:exe /platform:x64 /codepage:65001 "/out:$root\bin\proccap.exe" "$root\tools\proccap.cs"
    if ($LASTEXITCODE -ne 0) { throw 'proccap build failed' }
}

if (-not $SkipTests) {
    Write-Host '== tests'
    python -X utf8 -m unittest `
        tests.test_app_updater tests.test_v11_features tests.test_phonecam `
        tests.test_ui tests.test_ux_agy tests.test_server tests.test_safety tests.test_updater `
        tests.test_engine tests.test_pip tests.test_link_token tests.test_blackout tests.test_profiles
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
    --exclude-module tkinter --exclude-module unittest --exclude-module pydoc `
    --distpath "$stage" --workpath "$root\build\work" --specpath "$root\build" "$root\main.py"
if ($LASTEXITCODE -ne 0) { throw 'PyInstaller failed' }

$appOut = Join-Path $stage $name
Write-Host '== docs'
Copy-Item README.md, THIRD_PARTY_NOTICES.md "$appOut\" -Force -ErrorAction Stop

if (-not $NoSign) {
    Write-Host '== sign'
    # R2: Read ALLOWED_SIGNER_THUMBPRINTS from app_updater.py so we never sign with an unpinned cert
    $updaterTxt = [System.IO.File]::ReadAllText((Join-Path $root 'app_updater.py'), (New-Object System.Text.UTF8Encoding($false)))
    $allowedThumbs = @([regex]::Matches($updaterTxt, '(?i)ALLOWED_SIGNER_THUMBPRINTS[\s\S]*?\(([\s\S]*?)\)') | ForEach-Object {
        [regex]::Matches($_.Groups[1].Value, '[0-9A-Fa-f]{40}') | ForEach-Object { $_.Value.ToUpperInvariant() }
    })
    if ($allowedThumbs.Count -lt 1) { throw 'Could not read ALLOWED_SIGNER_THUMBPRINTS from app_updater.py' }
    $certs = @(Get-ChildItem Cert:\CurrentUser\My -CodeSigningCert -ErrorAction Stop | Where-Object {
        ($_.NotAfter -gt (Get-Date)) -and ($allowedThumbs -contains $_.Thumbprint.ToUpperInvariant())
    })
    if ($certs.Count -lt 1) {
        throw ('No valid pinned code-signing certificate found in Cert:\CurrentUser\My (allowed: ' + ($allowedThumbs -join ', ') + ')')
    }
    $cert = $certs[0]
    Write-Host ("cert: $($cert.Subject) [$($cert.Thumbprint)]")

    function Sign-FilePinned([string]$targetPath) {
        $sig = Set-AuthenticodeSignature -FilePath $targetPath -Certificate $cert -HashAlgorithm SHA256 -TimestampServer 'http://timestamp.digicert.com' -ErrorAction SilentlyContinue
        if ((-not $sig) -or (-not $sig.SignerCertificate)) {
            Write-Warning "Timestamp server unavailable; signing without RFC3161 timestamp: $targetPath"
            $sig = Set-AuthenticodeSignature -FilePath $targetPath -Certificate $cert -HashAlgorithm SHA256 -ErrorAction Stop
        }
        $chk = Get-AuthenticodeSignature -LiteralPath $targetPath -ErrorAction Stop
        if ((-not $chk.SignerCertificate) -or ($chk.SignerCertificate.Thumbprint.ToUpperInvariant() -ne $cert.Thumbprint.ToUpperInvariant())) {
            throw "signing failed: $targetPath ($($chk.StatusMessage))"
        }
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

Write-Host '== zip & SHA256SUMS.txt'
$zipName = "$name-$ver-win64.zip"
$zip = Join-Path 'dist' $zipName
if (Test-Path $zip) { Remove-Item $zip -Force -ErrorAction Stop }
Compress-Archive -Path "$appOut" -DestinationPath $zip -CompressionLevel Optimal -ErrorAction Stop
$sha = (Get-FileHash -Path $zip -Algorithm SHA256 -ErrorAction Stop).Hash.ToLowerInvariant()
if ($sha -notmatch '^[0-9a-f]{64}$') { throw "Invalid SHA-256 hash: $sha" }
$sumsPath = Join-Path $root 'dist\SHA256SUMS.txt'
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[System.IO.File]::WriteAllText($sumsPath, "$sha  $zipName`r`n", $utf8NoBom)
$mb = [math]::Round((Get-Item $zip -ErrorAction Stop).Length / 1MB, 1)
Write-Host "zip:  $zip ($mb MB)"
Write-Host "sha:  $sha"
Write-Host "sums: dist\SHA256SUMS.txt"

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

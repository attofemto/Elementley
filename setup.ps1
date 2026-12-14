#Requires -Version 5.1

[CmdletBinding()]
param(
    [string]$Python = 'python',
    [string]$Npm = 'npm.cmd',
    [switch]$BundledAssets
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

function Invoke-Tool {
    param([string]$Program, [string[]]$Arguments)

    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$Program exited with code $LASTEXITCODE."
    }
}

function Install-CslFile {
    param([string]$Url, [string]$Destination, [string]$Sha256)

    if ((Test-Path -LiteralPath $Destination -PathType Leaf) -and
        (Get-FileHash -LiteralPath $Destination -Algorithm SHA256).Hash -eq $Sha256) {
        return
    }

    $stagedFile = "$Destination.$([Guid]::NewGuid().ToString('N')).download"
    try {
        Invoke-WebRequest -UseBasicParsing -Uri $Url -OutFile $stagedFile
        if ((Get-FileHash -LiteralPath $stagedFile -Algorithm SHA256).Hash -ne $Sha256) {
            throw "Integrity verification failed for $(Split-Path -Path $Destination -Leaf)."
        }
        Move-Item -LiteralPath $stagedFile -Destination $Destination -Force
    } finally {
        if (Test-Path -LiteralPath $stagedFile -PathType Leaf) {
            Remove-Item -LiteralPath $stagedFile
        }
    }
}

function Confirm-BundledAssets {
    param([string]$Vendor)
    if (-not (Test-Path -LiteralPath 'Elementley.exe' -PathType Leaf)) {
        throw 'Elementley.exe is missing. Extract the complete Windows package.'
    }

    $manifest = Get-Content -LiteralPath 'frontend-assets.json' -Raw -Encoding UTF8 | ConvertFrom-Json
    foreach ($asset in @('pdf.mjs', 'pdf.worker.mjs', 'locales-en-US.xml')) {
        if ($manifest.path -notcontains $asset) {
            throw "The bundled frontend manifest is missing $asset."
        }
    }
    foreach ($asset in $manifest) {
        if ($asset.path -notmatch '^[\w.-]+(/[\w.-]+)*$' -or ($asset.path -split '/') -contains '..') {
            throw 'The bundled frontend manifest contains an invalid path.'
        }
        $file = Join-Path $Vendor $asset.path
        if ((Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash -ne $asset.sha256) {
            throw "Integrity verification failed for $($asset.path). Extract a fresh copy of the package."
        }
    }
}

function Install-FrontendAssets {
    param([string]$Vendor)
    Invoke-Tool -Program $Npm -Arguments @(
        'ci', '--ignore-scripts', '--omit=optional', '--no-audit', '--no-fund'
    )

    New-Item -Path $Vendor -ItemType Directory -Force | Out-Null
    $pdfPackage = Join-Path $PSScriptRoot 'node_modules/pdfjs-dist'
    foreach ($asset in @('build/pdf.mjs', 'build/pdf.worker.mjs', 'cmaps', 'standard_fonts', 'wasm', 'iccs')) {
        Copy-Item -LiteralPath (Join-Path $pdfPackage $asset) -Destination $Vendor -Recurse -Force
    }
    Copy-Item -LiteralPath (Join-Path $pdfPackage 'LICENSE') -Destination (Join-Path $Vendor 'PDF.js-LICENSE') -Force

    $styles = 'https://raw.githubusercontent.com/citation-style-language/styles/3e7cf0b65bafe78080e78beba9050a7b7acf7d6e'
    $locales = 'https://raw.githubusercontent.com/citation-style-language/locales/1d8cae8dcf374f0afc637d4b2085ccba99efde97'
    $citationStyles = Get-Content -LiteralPath 'paper_library/citation_styles.json' -Raw -Encoding UTF8 | ConvertFrom-Json
    foreach ($style in $citationStyles) {
        $file = "$($style.id).csl"
        Install-CslFile -Url "$styles/$file" -Destination (Join-Path $Vendor $file) -Sha256 $style.sha256
    }
    Install-CslFile -Url "$styles/README.md" -Destination (Join-Path $Vendor 'CSL-styles-README.md') `
        -Sha256 'EEDA35E6AB1C71EF74BA98E8D63F3F5C07E1B1C458B92D54CDD7515AFCB1B04E'
    Install-CslFile -Url "$locales/locales-en-US.xml" -Destination (Join-Path $Vendor 'locales-en-US.xml') `
        -Sha256 'AC864C7C21166B4390D82C31792CDC509400727FA0060B43D8AA17E07F9CB079'
    Install-CslFile -Url "$locales/README.md" -Destination (Join-Path $Vendor 'CSL-locales-README.md') `
        -Sha256 'F8E1B34D3E1B66F101B45BC45E5FCA0397AA923FE4ABEAB6F98139C8F731C320'
}

Push-Location -LiteralPath $PSScriptRoot
try {
    if (Test-Path -LiteralPath 'frontend-assets.json' -PathType Leaf) {
        $BundledAssets = $true
    }
    $vendor = Join-Path $PSScriptRoot 'paper_library/static/vendor'
    if ($BundledAssets) {
        Confirm-BundledAssets -Vendor $vendor
    }
    if (-not (Test-Path -LiteralPath '.venv/Scripts/python.exe' -PathType Leaf)) {
        Invoke-Tool -Program $Python -Arguments @('-m', 'venv', '.venv')
    }
    Invoke-Tool -Program '.\.venv\Scripts\python.exe' -Arguments @(
        '-m', 'pip', '--disable-pip-version-check', 'install', '-e', '.'
    )

    if (-not $BundledAssets) {
        Install-FrontendAssets -Vendor $vendor
        & (Join-Path $PSScriptRoot 'launcher/build.ps1')
    }
    Write-Host 'Setup complete. Start Elementley.exe.'
} finally {
    Pop-Location
}

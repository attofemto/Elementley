#Requires -Version 5.1

[CmdletBinding()]
param(
    [string]$Python,
    [string]$Npm,
    [switch]$BundledAssets,
    [switch]$Launch
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
Set-StrictMode -Version Latest

if ($env:OS -ne 'Windows_NT' -or -not [Environment]::Is64BitOperatingSystem) {
    throw 'Elementley setup requires 64-bit Windows.'
}

function Invoke-Tool {
    param([string]$Program, [string[]]$Arguments, [string]$Step)

    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$Step failed with exit code $LASTEXITCODE. See the output above."
    }
}

function Test-SetupPython {
    param([string]$Program)

    try {
        & $Program -I -c 'import sqlite3, ssl, sys, venv; sys.exit(0 if sys.version_info >= (3, 11) and sys.maxsize > 2**32 else 1)' 2>$null
        return $LASTEXITCODE -eq 0
    } catch {
        return $false
    }
}

function Get-SetupSha256 {
    param([string]$Path)

    $stream = [IO.File]::OpenRead($Path)
    $hash = [Security.Cryptography.SHA256]::Create()
    try {
        return [BitConverter]::ToString($hash.ComputeHash($stream)).Replace('-', '')
    } finally {
        $hash.Dispose()
        $stream.Dispose()
    }
}

function Install-VerifiedFile {
    param([string]$Url, [string]$Destination, [string]$Sha256)

    if ((Test-Path -LiteralPath $Destination -PathType Leaf) -and
        (Get-SetupSha256 $Destination) -eq $Sha256) {
        return
    }

    $stagedFile = "$Destination.$([Guid]::NewGuid().ToString('N')).download"
    try {
        Invoke-WebRequest -UseBasicParsing -Uri $Url -OutFile $stagedFile
        if ((Get-SetupSha256 $stagedFile) -ne $Sha256) {
            throw "Integrity verification failed for $(Split-Path -Path $Destination -Leaf)."
        }
        Move-Item -LiteralPath $stagedFile -Destination $Destination -Force
    } finally {
        if (Test-Path -LiteralPath $stagedFile -PathType Leaf) {
            Remove-Item -LiteralPath $stagedFile
        }
    }
}

function Install-LocalPython {
    param([string]$Cache)

    $version = '3.13.17'
    $runtime = Join-Path $Cache "python-$version"
    $executable = Join-Path $runtime 'tools\python.exe'
    $complete = Join-Path $runtime '.complete'
    if ((Test-Path -LiteralPath $complete -PathType Leaf) -and (Test-SetupPython $executable)) {
        return $executable
    }

    Write-Host "Preparing Python $version for Elementley..."
    $archive = Join-Path $Cache "python-$version-amd64.zip"
    Install-VerifiedFile -Url "https://api.nuget.org/v3-flatcontainer/python/$version/python.$version.nupkg" `
        -Destination $archive -Sha256 'DCE409744B088F94C6E37BA41F8100C384C27E029E843237364C602D30D475E5'
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $package = [IO.Compression.ZipFile]::OpenRead($archive)
    try {
        foreach ($entry in $package.Entries) {
            if ($entry.Name) {
                $destination = Join-Path $runtime $entry.FullName
                [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($destination))
                [IO.Compression.ZipFileExtensions]::ExtractToFile($entry, $destination, $true)
            }
        }
    } finally {
        $package.Dispose()
    }
    if (-not (Test-SetupPython $executable)) {
        throw 'The downloaded Python runtime could not start.'
    }
    Set-Content -LiteralPath $complete -Value $version -Encoding ASCII
    Remove-Item -LiteralPath $archive
    return $executable
}

function Confirm-BundledAssets {
    param([string]$Vendor)
    if (-not (Test-Path -LiteralPath 'frontend-assets.json' -PathType Leaf) -or
        -not (Test-Path -LiteralPath 'Elementley.exe' -PathType Leaf)) {
        throw 'The bundled launcher or asset manifest is missing. Extract the complete Windows package.'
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
        if ((Get-SetupSha256 $file) -ne $asset.sha256) {
            throw "Integrity verification failed for $($asset.path). Extract a fresh copy of the package."
        }
    }
}

function Install-FrontendAssets {
    param([string]$Vendor, [string]$VenvPython, [string]$Cache)

    Write-Host 'Preparing the PDF viewer and citation styles...'
    if ($Npm) {
        Invoke-Tool -Program $Npm -Step 'PDF.js preparation' -Arguments @(
            'ci', '--ignore-scripts', '--omit=optional', '--no-audit', '--no-fund'
        )
        New-Item -Path $Vendor -ItemType Directory -Force | Out-Null
        $pdfPackage = Join-Path $PSScriptRoot 'node_modules/pdfjs-dist'
        foreach ($asset in @('build/pdf.mjs', 'build/pdf.worker.mjs', 'cmaps', 'standard_fonts', 'wasm', 'iccs')) {
            Copy-Item -LiteralPath (Join-Path $pdfPackage $asset) -Destination $Vendor -Recurse -Force
        }
        Copy-Item -LiteralPath (Join-Path $pdfPackage 'LICENSE') -Destination (Join-Path $Vendor 'PDF.js-LICENSE') -Force
    } else {
        Invoke-Tool -Program $VenvPython -Step 'PDF.js preparation' -Arguments @(
            '-I', (Join-Path $PSScriptRoot 'launcher/install_pdfjs.py'), $Cache
        )
    }

    $styles = 'https://raw.githubusercontent.com/citation-style-language/styles/3e7cf0b65bafe78080e78beba9050a7b7acf7d6e'
    $locales = 'https://raw.githubusercontent.com/citation-style-language/locales/1d8cae8dcf374f0afc637d4b2085ccba99efde97'
    $citationStyles = Get-Content -LiteralPath 'paper_library/citation_styles.json' -Raw -Encoding UTF8 | ConvertFrom-Json
    foreach ($style in $citationStyles) {
        $file = "$($style.id).csl"
        Install-VerifiedFile -Url "$styles/$file" -Destination (Join-Path $Vendor $file) -Sha256 $style.sha256
    }
    Install-VerifiedFile -Url "$styles/README.md" -Destination (Join-Path $Vendor 'CSL-styles-README.md') `
        -Sha256 'EEDA35E6AB1C71EF74BA98E8D63F3F5C07E1B1C458B92D54CDD7515AFCB1B04E'
    Install-VerifiedFile -Url "$locales/locales-en-US.xml" -Destination (Join-Path $Vendor 'locales-en-US.xml') `
        -Sha256 'AC864C7C21166B4390D82C31792CDC509400727FA0060B43D8AA17E07F9CB079'
    Install-VerifiedFile -Url "$locales/README.md" -Destination (Join-Path $Vendor 'CSL-locales-README.md') `
        -Sha256 'F8E1B34D3E1B66F101B45BC45E5FCA0397AA923FE4ABEAB6F98139C8F731C320'
}

$cache = Join-Path $PSScriptRoot '.elementley-setup'
New-Item -Path $cache -ItemType Directory -Force | Out-Null
try {
    $setupLock = [IO.File]::Open((Join-Path $cache 'install.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
} catch [IO.IOException] {
    throw "Could not open the setup lock. Close any other installer for this folder and retry. $($_.Exception.Message)"
}
$protocols = [Net.ServicePointManager]::SecurityProtocol
Push-Location -LiteralPath $PSScriptRoot
try {
    if ($PSVersionTable.PSVersion.Major -lt 6) {
        [Net.ServicePointManager]::SecurityProtocol = $protocols -bor [Net.SecurityProtocolType]::Tls12
    }
    if (Test-Path -LiteralPath 'frontend-assets.json' -PathType Leaf) {
        $BundledAssets = $true
    }
    $vendor = Join-Path $PSScriptRoot 'paper_library/static/vendor'
    if ($BundledAssets) {
        Confirm-BundledAssets -Vendor $vendor
    }
    $venvPython = Join-Path $PSScriptRoot '.venv/Scripts/python.exe'
    $venvPythonw = Join-Path $PSScriptRoot '.venv/Scripts/pythonw.exe'
    if (-not (Test-SetupPython $venvPython) -or -not (Test-Path -LiteralPath $venvPythonw -PathType Leaf)) {
        $basePython = if ($Python) { $Python } else { Install-LocalPython -Cache $cache }
        if (-not (Test-SetupPython $basePython)) {
            throw 'Choose a working 64-bit Python 3.11 or newer with -Python, or run Install Elementley.cmd to use the included setup.'
        }
        Invoke-Tool -Program $basePython -Step 'Creating the Python environment' -Arguments @('-I', '-m', 'venv', '.venv')
    }

    if (-not (Test-Path -LiteralPath '.venv/Lib/site-packages/pip/__init__.py' -PathType Leaf)) {
        Invoke-Tool -Program $venvPython -Step 'Preparing pip' -Arguments @('-I', '-m', 'ensurepip', '--upgrade')
    }
    Write-Host 'Installing Elementley and its Python libraries...'
    Invoke-Tool -Program $venvPython -Step 'Python dependency installation' -Arguments @(
        '-I', '-m', 'pip', '--disable-pip-version-check', '--no-cache-dir', 'install', '--only-binary=:all:', '-e', '.'
    )
    Invoke-Tool -Program $venvPython -Step 'Checking the installed Python libraries' -Arguments @(
        '-I', '-c', 'import paper_library.api, pypdfium2'
    )

    if (-not $BundledAssets) {
        Install-FrontendAssets -Vendor $vendor -VenvPython $venvPython -Cache $cache
        & (Join-Path $PSScriptRoot 'launcher/build.ps1')
    }

    if ($Launch) {
        Write-Host 'Setup complete. Opening Elementley...'
        Start-Process -FilePath (Join-Path $PSScriptRoot 'Elementley.exe') -WorkingDirectory $PSScriptRoot
    } else {
        Write-Host 'Setup complete. Open Elementley.exe.'
    }
} finally {
    if ($PSVersionTable.PSVersion.Major -lt 6) {
        [Net.ServicePointManager]::SecurityProtocol = $protocols
    }
    Pop-Location
    $setupLock.Dispose()
}

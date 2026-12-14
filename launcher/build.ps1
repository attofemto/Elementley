#Requires -Version 5.1

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$compiler = @(
    (Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe')
    (Join-Path $env:WINDIR 'Microsoft.NET\Framework\v4.0.30319\csc.exe')
) | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
if (-not $compiler) {
    throw 'The Windows .NET Framework C# compiler is unavailable.'
}

$appDirectory = Split-Path -Path $PSScriptRoot -Parent
$executable = Join-Path $appDirectory 'Elementley.exe'
$icon = Join-Path $appDirectory 'paper_library\static\favicon.ico'
$buildDirectory = Join-Path $PSScriptRoot ('.build-' + [Guid]::NewGuid().ToString('N'))
$builtExecutable = Join-Path $buildDirectory 'Elementley.exe'
New-Item -ItemType Directory -Path $buildDirectory | Out-Null
try {
    & $compiler /nologo /target:winexe /platform:anycpu /optimize+ /debug- `
        /reference:System.Windows.Forms.dll /reference:System.Web.Extensions.dll /reference:System.Management.dll `
        "/win32icon:$icon" "/out:$builtExecutable" (Join-Path $PSScriptRoot 'Program.cs')
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $builtExecutable -PathType Leaf)) {
        throw 'Building the Elementley executable failed.'
    }
    Move-Item -LiteralPath $builtExecutable -Destination $executable -Force
    Write-Host "Built $executable"
} finally {
    if (Test-Path -LiteralPath $builtExecutable -PathType Leaf) {
        Remove-Item -LiteralPath $builtExecutable
    }
    Remove-Item -LiteralPath $buildDirectory
}

# Windows release build. Keep the signing identity outside the checkout.
param(
    [string]$Sdk = $env:ANDROID_HOME,
    [string]$Jdk = $env:JAVA_HOME,
    [string]$SigningDirectory = (Join-Path $env:LOCALAPPDATA 'ElementleySigning')
)
$ErrorActionPreference = 'Stop'
if (-not $Sdk -or -not $Jdk) { throw 'Set ANDROID_HOME and JAVA_HOME or pass -Sdk and -Jdk.' }
$signer = Join-Path $Sdk 'build-tools\36.0.0\lib\apksigner.jar'
$java = Join-Path $Jdk 'bin\java.exe'
$keytool = Join-Path $Jdk 'bin\keytool.exe'
foreach ($tool in @($signer, $java, $keytool)) {
    if (-not (Test-Path -LiteralPath $tool -PathType Leaf)) { throw "Missing $tool" }
}
$originalSdk = $env:ANDROID_HOME
$originalJdk = $env:JAVA_HOME
$env:ANDROID_HOME = $Sdk
$env:JAVA_HOME = $Jdk
Push-Location $PSScriptRoot
try {
    & .\gradlew.bat --console=plain testDebugUnitTest lintDebug assembleRelease
    if ($LASTEXITCODE) { throw 'Android build failed.' }
    $output = Join-Path $PSScriptRoot 'app\build\outputs\apk\release'
    $apk = (Get-Content -Raw -LiteralPath (Join-Path $output 'output-metadata.json') | ConvertFrom-Json).elements[0]
    $unsigned = Join-Path $output $apk.outputFile
    $keystore = Join-Path $SigningDirectory 'elementley.p12'
    $protected = Join-Path $SigningDirectory 'password.dpapi'
    if (-not (Test-Path -LiteralPath $SigningDirectory)) {
        New-Item -ItemType Directory -Path $SigningDirectory | Out-Null
        $bytes = New-Object byte[] 32
        $random = [System.Security.Cryptography.RandomNumberGenerator]::Create()
        try { $random.GetBytes($bytes) } finally { $random.Dispose() }
        $env:ELEMENTLEY_APK_PASSWORD = [Convert]::ToBase64String($bytes)
        ConvertTo-SecureString $env:ELEMENTLEY_APK_PASSWORD -AsPlainText -Force |
            ConvertFrom-SecureString | Set-Content -LiteralPath $protected -Encoding ASCII
        & $keytool -genkeypair -alias elementley -keyalg RSA -keysize 3072 -validity 10000 -storetype PKCS12 -keystore $keystore -storepass:env ELEMENTLEY_APK_PASSWORD -dname 'CN=Elementley Android'
        if ($LASTEXITCODE) { throw 'Could not create the signing identity.' }
    } else {
        if (-not (Test-Path -LiteralPath $keystore) -or -not (Test-Path -LiteralPath $protected)) {
            throw 'The signing directory is incomplete. Restore the signing identity before rebuilding.'
        }
        $secure = Get-Content -LiteralPath $protected | ConvertTo-SecureString
        $env:ELEMENTLEY_APK_PASSWORD = [Net.NetworkCredential]::new('', $secure).Password
    }
    $filename = "Elementley-$($apk.versionName)-android.apk"
    $signed = Join-Path $output $filename
    & $java -jar $signer sign --ks $keystore --ks-key-alias elementley --ks-pass env:ELEMENTLEY_APK_PASSWORD --v4-signing-enabled false --out $signed $unsigned
    if ($LASTEXITCODE) { throw 'Signing failed.' }
    & $java -jar $signer verify --verbose --print-certs $signed
    if ($LASTEXITCODE) { throw 'Signature verification failed.' }
    $dist = Join-Path (Split-Path -Parent $PSScriptRoot) 'dist'
    New-Item -ItemType Directory -Force -Path $dist | Out-Null
    $target = Join-Path $dist $filename
    Copy-Item -LiteralPath $signed -Destination $target
    $digest = (Get-FileHash -Algorithm SHA256 -LiteralPath $target).Hash.ToLowerInvariant()
    "$digest  $filename" | Set-Content -LiteralPath "$target.sha256" -Encoding ASCII
    Write-Output "Verified $target"
} finally {
    $env:ELEMENTLEY_APK_PASSWORD = $null
    $env:ANDROID_HOME = $originalSdk
    $env:JAVA_HOME = $originalJdk
    Pop-Location
}

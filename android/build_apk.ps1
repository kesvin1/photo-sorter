param(
    [string]$JavaHome = $env:JAVA_HOME,
    [string]$AndroidHome = $env:ANDROID_HOME,
    [string]$GradleBat = 'C:\Android\gradle-8.7\bin\gradle.bat'
)

$ErrorActionPreference = 'Stop'
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path

if (-not $JavaHome -or -not (Test-Path (Join-Path $JavaHome 'bin\java.exe'))) {
    $JavaHome = 'C:\Android\jdk-17'
}
if (-not $AndroidHome -or -not (Test-Path (Join-Path $AndroidHome 'platforms\android-34\android.jar'))) {
    $AndroidHome = 'C:\Android\sdk'
}
if (-not (Test-Path $GradleBat)) {
    $GradleBat = 'C:\Android\gradle-8.7\bin\gradle.bat'
}
if (-not (Test-Path (Join-Path $JavaHome 'bin\java.exe'))) {
    Write-Error "JAVA_HOME not found: $JavaHome"
    exit 1
}
if (-not (Test-Path (Join-Path $AndroidHome 'platforms\android-34\android.jar'))) {
    Write-Error "ANDROID_HOME (platform android-34) not found: $AndroidHome"
    exit 1
}
if (-not (Test-Path $GradleBat)) {
    Write-Error "gradle.bat not found: $GradleBat"
    exit 1
}

$env:JAVA_HOME = $JavaHome
$env:ANDROID_HOME = $AndroidHome
$env:ANDROID_SDK_ROOT = $AndroidHome
$javaBin = Join-Path $JavaHome 'bin'
if ($env:Path -notlike "*$javaBin*") {
    $env:Path = "$javaBin;$env:Path"
}

Write-Output "JAVA_HOME=$JavaHome"
Write-Output "ANDROID_HOME=$AndroidHome"
Write-Output "GRADLE=$GradleBat"
Write-Output "Project=$scriptDir"

Push-Location $scriptDir
try {
    & $GradleBat -p $scriptDir assembleDebug --no-daemon --console=plain
    $exitCode = $LASTEXITCODE
} finally {
    Pop-Location
}
if ($exitCode -ne 0) {
    Write-Error "Gradle build failed with exit code $exitCode"
    exit $exitCode
}

$apkPath = Join-Path $scriptDir 'app\build\outputs\apk\debug\app-debug.apk'
if (-not (Test-Path $apkPath)) {
    $candidate = Get-ChildItem -Path (Join-Path $scriptDir 'app\build\outputs\apk\debug') -Filter '*.apk' -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($candidate) { $apkPath = $candidate.FullName }
}
if (-not (Test-Path $apkPath)) {
    Write-Error "APK output not found under android\app\build\outputs\apk\debug"
    exit 1
}

$distDir = Join-Path $scriptDir 'dist'
if (-not (Test-Path $distDir)) {
    New-Item -ItemType Directory -Path $distDir | Out-Null
}
$outApk = Join-Path $distDir 'PhotoSorter-mobile.apk'
Copy-Item -Path $apkPath -Destination $outApk -Force
$info = Get-Item $outApk
Write-Output ("APK built OK: {0} ({1} bytes / {2:N2} MB)" -f $outApk, $info.Length, ($info.Length / 1MB))
exit 0

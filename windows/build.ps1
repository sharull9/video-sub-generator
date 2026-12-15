param(
    [string] $Version = "0.1.0",
    [string] $WhisperDir,
    [string] $FFmpegDir,
    [string] $InnoCompiler,
    [string] $Python,
    [string] $WhisperLicense,
    [string] $FFmpegLicense
)

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot
if ($Version -notmatch '^\d+\.\d+\.\d+(?:-[A-Za-z0-9.-]+)?$') {
    throw "Use a version such as 0.1.0."
}
if (-not $Python) {
    $Python = Join-Path $repoRoot ".venv\Scripts\python.exe"
}
if (-not $WhisperDir) {
    $WhisperDir = Join-Path $repoRoot ".runtime\whisper"
}
if (-not $FFmpegDir) {
    $FFmpegDir = Split-Path -Parent (Get-Command ffmpeg.exe -ErrorAction Stop).Source
}
if (-not $InnoCompiler) {
    $InnoCompiler = (Get-Command ISCC.exe -ErrorAction SilentlyContinue).Source
    if (-not $InnoCompiler) {
        $InnoCompiler = "C:\Program Files (x86)\Inno Setup 6\ISCC.exe"
    }
}
if (-not $WhisperLicense) {
    $WhisperLicense = Join-Path $WhisperDir "LICENSE"
}
if (-not $FFmpegLicense) {
    $FFmpegLicense = Join-Path (Split-Path -Parent $FFmpegDir) "LICENSE"
}

$required = @(
    $Python, $InnoCompiler, $WhisperLicense, $FFmpegLicense,
    (Join-Path $WhisperDir "whisper-cli.exe"), (Join-Path $FFmpegDir "ffmpeg.exe"),
    (Join-Path $FFmpegDir "ffprobe.exe")
)
foreach ($item in $required) {
    if (-not (Test-Path -LiteralPath $item -PathType Leaf)) {
        throw "Required build file is missing: $item"
    }
}

Push-Location $repoRoot
try {
    $noticesDir = Join-Path $repoRoot "build\notices"
    New-Item -ItemType Directory -Path $noticesDir -Force | Out-Null
    Copy-Item -LiteralPath $WhisperLicense -Destination (Join-Path $noticesDir "whisper.cpp.txt") -Force
    Copy-Item -LiteralPath $FFmpegLicense -Destination (Join-Path $noticesDir "FFmpeg.txt") -Force
    & (Join-Path $FFmpegDir "ffmpeg.exe") -version | Set-Content -LiteralPath (Join-Path $noticesDir "FFmpeg-build.txt")
    $env:SUBTITLE_BUILD_WHISPER_DIR = (Resolve-Path -LiteralPath $WhisperDir).Path
    $env:SUBTITLE_BUILD_FFMPEG_DIR = (Resolve-Path -LiteralPath $FFmpegDir).Path
    $env:SUBTITLE_BUILD_NOTICES = $noticesDir
    & $Python -m PyInstaller --noconfirm --log-level WARN --distpath dist --workpath "build\pyinstaller" "windows\workbench.spec"
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller exited with code $LASTEXITCODE." }
    & $InnoCompiler "/DAppVersion=$Version" "windows\installer.iss"
    if ($LASTEXITCODE -ne 0) { throw "Inno Setup exited with code $LASTEXITCODE." }
    $product = Get-Item -LiteralPath "dist\installer\Subtitle-Workbench-$Version-Windows-x64-Setup.exe"
    $hash = (Get-FileHash -LiteralPath $product.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
    "$hash  $($product.Name)" | Set-Content -LiteralPath ($product.FullName + ".sha256") -Encoding ascii
    $product | Select-Object FullName, Length
} finally {
    Pop-Location
}

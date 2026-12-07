$ErrorActionPreference = "Stop"

function Get-ShortPath([string]$Path) {
    if (-not $Path -or -not (Test-Path $Path)) {
        return $Path
    }
    return (cmd /c "for %I in (`"$Path`") do @echo %~sI").Trim()
}

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$SrcTauri = Join-Path $Root "src-tauri"
$RustInfo = (& rustc -vV) -join "`n"
$IsGnuToolchain = $RustInfo -match "host:\s*x86_64-pc-windows-gnu"

if ($IsGnuToolchain) {
    $WinGetWinLibs = Get-ChildItem -Path (Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Packages\BrechtSanders.WinLibs.*\mingw64\bin") -ErrorAction SilentlyContinue |
        Select-Object -First 1 -ExpandProperty FullName
    if ($WinGetWinLibs) {
        $env:PATH = "$(Get-ShortPath $WinGetWinLibs);$env:PATH"
    }
    $RustSysroot = (& rustc --print sysroot).Trim()
    $SelfGccRaw = Join-Path $RustSysroot "lib\rustlib\x86_64-pc-windows-gnu\bin\self-contained\x86_64-w64-mingw32-gcc.exe"
    if (Test-Path $SelfGccRaw) {
        $env:CARGO_TARGET_X86_64_PC_WINDOWS_GNU_LINKER = Get-ShortPath $SelfGccRaw
        $env:RUSTFLAGS = "-C link-self-contained=yes"
    }
}

$env:CARGO_HTTP_MULTIPLEXING = "false"
$env:CARGO_HTTP_CHECK_REVOKE = "false"
$env:CARGO_TARGET_DIR = (Get-ShortPath $env:TEMP) + "\ig_desk_target"

Push-Location $SrcTauri
try {
    cargo build --release
    if ($LASTEXITCODE -ne 0) {
        exit $LASTEXITCODE
    }
}
finally {
    Pop-Location
}

$ReleaseDir = Join-Path $env:CARGO_TARGET_DIR "release"
$BuiltExe = Join-Path $ReleaseDir "instagrammar-desktop.exe"
$OutExe = Join-Path $Root "Instagrammar.exe"
Copy-Item $BuiltExe $OutExe -Force

$LoaderSrc = Join-Path $ReleaseDir "WebView2Loader.dll"
if (-not (Test-Path $LoaderSrc)) {
    $LoaderItem = Get-ChildItem -Path $ReleaseDir -Recurse -Filter "WebView2Loader.dll" -ErrorAction SilentlyContinue |
        Where-Object { $_.FullName -match "\\x64\\" } |
        Select-Object -First 1
    if ($LoaderItem) {
        $LoaderSrc = $LoaderItem.FullName
    }
}
if (Test-Path $LoaderSrc) {
    $OutLoader = Join-Path $Root "WebView2Loader.dll"
    Copy-Item $LoaderSrc $OutLoader -Force
    Write-Host "Built standalone app: $OutExe (with $OutLoader)"
}
elseif ($IsGnuToolchain) {
    throw "WebView2Loader.dll not found under $ReleaseDir"
}
else {
    Write-Host "Built standalone app: $OutExe"
}

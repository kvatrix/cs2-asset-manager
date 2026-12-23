param([string]$CliArchive)
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
$module = 'CS2_ASSET_MANAGER_FULL_V3'
$dist = Join-Path $PSScriptRoot 'dist'
$tools = Join-Path $PSScriptRoot "$module\tools"
New-Item $dist -ItemType Directory -Force | Out-Null
if (!$CliArchive) {
    $CliArchive = Join-Path $dist 'cli-windows-x64-21.2.zip'
    if (!(Test-Path $CliArchive)) {
        curl.exe -fLsS --retry 3 'https://github.com/ValveResourceFormat/ValveResourceFormat/releases/download/21.2/cli-windows-x64.zip' -o $CliArchive
        if ($LASTEXITCODE) {throw 'Failed to download the converter'}
    }
}
if ((Get-FileHash $CliArchive).Hash -ne 'baf2c34a5d6a7b8424a9f67444823871bdf585f3a3be8d1bd1c2e92974da41ba') {
    throw 'Unexpected Source2Viewer CLI archive. Use the 21.2 Windows x64 release.'
}
Expand-Archive -LiteralPath $CliArchive -DestinationPath $tools -Force
cargo build --locked --release --manifest-path native/Cargo.toml --target-dir native/target
if ($LASTEXITCODE) {throw 'Rust build failed'}
Copy-Item 'native\target\release\cs2-assets.exe' $tools -Force
$files = @(git ls-files -- $module)
if ($LASTEXITCODE -or $files.Count -lt 200) {throw 'Run in a Git checkout'}
$files += @('cs2-assets.exe','Source2Viewer-CLI.exe','libSkiaSharp.dll','spirv-cross.dll') | ForEach-Object {"$module/tools/$_"}
if ($files -match 'addon_prefs|__pycache__|\.pyc$|\.log$|\.blend1$') {throw 'Unexpected local files'}
if ($files -match '/animation_packs/|\.(zip|vnmclip_c|vsnd_c)$') {throw 'Local animation packs cannot be distributed'}
Add-Type -AssemblyName System.IO.Compression.FileSystem
if ($files -match '\.(vmdl_c|vmat_c|vtex_c)$|/portrait\.png$') {throw 'Local agent assets cannot be distributed'}
$target = Join-Path $dist 'CS2_Asset_Manager_3.3.4_Windows_x64.zip'
$part = "$target.$([guid]::NewGuid()).part"
$zip = [IO.Compression.ZipFile]::Open($part,'Create')
try {
    foreach ($file in $files) {
        [IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zip,(Join-Path $PSScriptRoot $file),$file,'Optimal') | Out-Null
    }
} finally {
    $zip.Dispose()
}
Move-Item $part $target -Force
Get-FileHash $target | Format-List Path,Hash

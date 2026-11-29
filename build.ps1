param(
    [Parameter(Mandatory = $true)]
    [string]$BundlePath,
    [string]$WorkPath = (Join-Path ([System.IO.Path]::GetTempPath()) ('USBOSStudio-build-' + [guid]::NewGuid()))
)
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
$bundle = (Resolve-Path -LiteralPath $BundlePath).Path
foreach ($name in @('engine', 'licenses', 'sources', 'bundle.json')) {
    if (-not (Test-Path -LiteralPath (Join-Path $bundle $name))) {
        throw "Missing standalone bundle component: $name. Run prepare-bundle.py first."
    }
}
python -m PyInstaller --noconfirm --onefile --windowed --uac-admin --name USBOSStudio `
    --workpath $WorkPath --specpath $WorkPath `
    --add-data "$bundle\engine;engine" --add-data "$bundle\licenses;licenses" `
    --add-data "$bundle\sources;sources" --add-data "$bundle\bundle.json;." `
    --add-data "$PSScriptRoot\README.md;." --add-data "$PSScriptRoot\THIRD-PARTY-NOTICES.txt;." `
    --add-data "$PSScriptRoot\LICENSE;." `
    --add-data "$PSScriptRoot\docs;docs" `
    "$PSScriptRoot\launcher.py"
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller failed with exit code $LASTEXITCODE."
}
Write-Host "Created dist\USBOSStudio.exe with embedded x64/ARM64 engines, firmware, notices and sources."

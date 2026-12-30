$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
& .\venv\Scripts\python.exe -m PyInstaller --noconfirm --clean --windowed --uac-admin --name PrinterAuto `
    --icon printerauto.ico --add-data "samsung_a4.spl;." --add-data "assets/bee-eater.png;assets" --collect-data sv_ttk --hidden-import win32ui printer_auto.py
if ($LASTEXITCODE) { throw "PyInstaller failed" }
$out = Join-Path $PSScriptRoot 'dist\PrinterAuto'
foreach ($f in 'config.json', 'printerauto.ico', 'install.ps1') {
    Copy-Item $f $out -Force
}
$runtime = Join-Path $out 'ewr'
New-Item -ItemType Directory -Path $runtime -Force | Out-Null
foreach ($f in 'ewr.exe', 'database.json', 'LICENSE', 'NOTICE.txt') {
    Copy-Item (Join-Path 'ewr' $f) $runtime -Force
}
"built: $out"

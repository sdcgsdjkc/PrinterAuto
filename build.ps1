# Builds a portable PrinterAuto: dist\PrinterAuto\PrinterAuto.exe + everything it needs next to it.
# Copy the whole dist\PrinterAuto folder to another PC (any place) and run PrinterAuto.exe or install.ps1 there.
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
& .\venv\Scripts\python.exe -m PyInstaller --noconfirm --clean --windowed --uac-admin --name PrinterAuto `
    --icon printerauto.ico --add-data "printerauto.ico;." --collect-data sv_ttk --hidden-import win32ui printer_auto.py
if ($LASTEXITCODE) { throw "PyInstaller failed" }
$out = Join-Path $PSScriptRoot 'dist\PrinterAuto'
foreach ($f in 'config.json', 'printerauto.ico', 'adjprog_index.json', 'run_renumber.ps1', 'renumber_port.ps1', 'install.ps1') {
    Copy-Item $f $out -Force
}
robocopy adjprog "$out\adjprog" /E /COPY:DAT /DCOPY:T /NFL /NDL /NJH /NJS /NP | Out-Null
robocopy ewr "$out\ewr" /E /XD backups /XF ewr_trace.log ewr_dump_*.txt database.update.json database.update.json.tmp database.json.bak database.json.staged /COPY:DAT /DCOPY:T /NFL /NDL /NJH /NJS /NP | Out-Null
"built: $out"

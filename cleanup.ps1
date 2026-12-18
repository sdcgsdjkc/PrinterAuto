# One-off cleanup for "Communication error" in AdjProg. Run elevated. Writes backup + restore script.
$ErrorActionPreference = 'Continue'
$dir = 'C:\PrinterAuto\backup_' + (Get-Date -Format 'yyyyMMdd_HHmmss')
New-Item -ItemType Directory -Force $dir | Out-Null
Start-Transcript "$dir\cleanup.log" | Out-Null

# --- backup
Get-Printer | Select-Object Name, DriverName, PortName | Export-Csv "$dir\queues.csv" -NoTypeInformation -Encoding UTF8
$svcNames = 'HPPrintScanDoctorService', 'HPAppPrintScanDoctorService', 'HPSIService', 'IJPLMSVC'
Get-Service $svcNames -ErrorAction SilentlyContinue | ForEach-Object {
    [pscustomobject]@{ Name = $_.Name; StartType = (Get-CimInstance Win32_Service -Filter "Name='$($_.Name)'").StartMode }
} | Export-Csv "$dir\services.csv" -NoTypeInformation -Encoding UTF8
$runKeys = 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Run', 'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Run',
           'HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\Run'
$runBackup = foreach ($k in $runKeys) {
    $p = Get-ItemProperty $k -ErrorAction SilentlyContinue
    if ($p) { $p.PSObject.Properties | Where-Object { "$($_.Value)" -match 'EPSDNMON' } |
              ForEach-Object { [pscustomobject]@{ Key = $k; Name = $_.Name; Value = $_.Value } } }
}
$runBackup | Export-Csv "$dir\run.csv" -NoTypeInformation -Encoding UTF8

# --- ports with a printer physically connected right now
$present = Get-PnpDevice -PresentOnly | Where-Object InstanceId -like 'USBPRINT\*' |
    ForEach-Object { if ($_.InstanceId -match '(USB\d{3})$') { $Matches[1] } }
"Подключено сейчас: $($present -join ', ')"

# --- 1. Epson queues of printers that are not connected (incl. "копия N")
Get-Printer | Where-Object { $_.Name -match '^EPSON' -and $_.PortName -match '^USB\d{3}$' -and $present -notcontains $_.PortName } |
    ForEach-Object { "удаляю очередь: $($_.Name) [$($_.PortName)]"; Remove-Printer -Name $_.Name }

# --- 2. ghost USB printer devices + unused USB ports
Get-PnpDevice | Where-Object { $_.InstanceId -like 'USBPRINT\*' -and $_.Status -eq 'Unknown' } | ForEach-Object {
    "удаляю отключённое устройство: $($_.FriendlyName) $($_.InstanceId)"
    pnputil /remove-device "$($_.InstanceId)" | Out-Null
}
$used = (Get-Printer).PortName
Get-PrinterPort | Where-Object { $_.Name -match '^USB\d{3}$' -and $used -notcontains $_.Name -and $present -notcontains $_.Name } |
    ForEach-Object {
        try { Remove-PrinterPort -Name $_.Name -ErrorAction Stop; "удалён порт $($_.Name)" }
        catch { "порт $($_.Name) не удалился: $($_.Exception.Message)" }
    }

# --- 3. background pollers
foreach ($s in $svcNames) {
    if (Get-Service $s -ErrorAction SilentlyContinue) {
        Stop-Service $s -Force -ErrorAction SilentlyContinue; Set-Service $s -StartupType Disabled; "служба $s отключена"
    }
}
foreach ($r in $runBackup) { Remove-ItemProperty -Path $r.Key -Name $r.Name; "убран автозапуск $($r.Name)" }
Get-Process EPSDNMON -ErrorAction SilentlyContinue | Stop-Process -Force

Restart-Service Spooler -Force
"Портов USB осталось: $((Get-PrinterPort | Where-Object Name -match '^USB\d{3}$').Count)"
"Очередей Epson осталось: $((Get-Printer | Where-Object Name -match '^EPSON').Count)"

# --- restore script
@"
# Run elevated to undo PrinterAuto cleanup (services + autostart). Queues are recreated by Windows on reconnect.
Import-Csv '$dir\services.csv' | ForEach-Object { Set-Service `$_.Name -StartupType (@{Auto='Automatic';Manual='Manual';Disabled='Disabled'}[`$_.StartType]); Start-Service `$_.Name -ErrorAction SilentlyContinue }
Import-Csv '$dir\run.csv' | ForEach-Object { New-ItemProperty -Path `$_.Key -Name `$_.Name -Value `$_.Value -Force | Out-Null }
"@ | Out-File "$dir\restore.ps1" -Encoding utf8
Stop-Transcript | Out-Null
$dir | Out-File 'C:\PrinterAuto\last_cleanup.txt' -Encoding utf8

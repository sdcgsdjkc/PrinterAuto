# Runs as SYSTEM (via run_renumber.ps1): forgets the connected printer's USB devnodes, queue and port
# registration so that Windows re-detects it on the lowest free USBnnn port. Old AdjProg builds (apdadrv.dll)
# cannot talk to printers on high port numbers -> Communication error 20000010.
# Port registrations of disconnected printers without a queue are dropped too, so numbers stay low.
param([Parameter(Mandatory)][string]$Instance)
$out = "$PSScriptRoot\renumber_port.log"
$guid = '{28d78fad-5a12-11d1-ae5b-0000f803a8c2}'
$base = "HKLM:\SYSTEM\CurrentControlSet\Control\DeviceClasses\$guid"
$um = 'HKLM:\SYSTEM\CurrentControlSet\Control\Print\Monitors\USB Monitor'
$bak = "$PSScriptRoot\backup_renumber_" + (Get-Date -Format 'yyyyMMdd_HHmmss') + '.reg'
reg export "HKLM\SYSTEM\CurrentControlSet\Control\DeviceClasses\$guid" $bak /y | Out-Null
"$(Get-Date -Format s) $Instance, backup: $bak" | Out-File $out -Encoding utf8

function PortOf($k) { 'USB{0:D3}' -f (Get-ItemProperty (Join-Path $k.PSPath '#\Device Parameters') -ErrorAction SilentlyContinue).'Port Number' }
$keys = @(Get-ChildItem $base)
$key = $keys | Where-Object { (Get-ItemProperty $_.PSPath).DeviceInstance -eq $Instance } | Select-Object -First 1
if (-not $key) { "ERROR: no port registration for $Instance" | Out-File $out -Append -Encoding utf8; exit 1 }
$oldName = PortOf $key
$child = @(Get-PnpDevice | Where-Object { $_.InstanceId -like 'USBPRINT\*' -and $_.InstanceId -like "*&$oldName" })
"old port $oldName" | Out-File $out -Append -Encoding utf8

# the queue on the old port pins the old number, so it goes too (driver stays; Windows recreates the queue)
foreach ($q in Get-Printer | Where-Object PortName -eq $oldName) {
    Remove-Printer -Name $q.Name; "removed queue '$($q.Name)' (driver $($q.DriverName))" | Out-File $out -Append -Encoding utf8
}
$used = @(Get-Printer | ForEach-Object PortName)
$present = @(Get-PnpDevice -PresentOnly | ForEach-Object { $_.InstanceId.ToUpper() })

Stop-Service Spooler -Force
foreach ($c in $child) { pnputil /remove-device "$($c.InstanceId)" | Out-Null; "removed $($c.InstanceId)" | Out-File $out -Append -Encoding utf8 }
pnputil /remove-device "$Instance" | Out-Null
Remove-Item $key.PSPath -Recurse -Force
Remove-Item "$um\Ports\$oldName" -Recurse -Force -ErrorAction SilentlyContinue
Remove-ItemProperty "$um\UsbPortList" -Name $oldName -ErrorAction SilentlyContinue
$dropped = 0
foreach ($k in $keys | Where-Object { $_.PSChildName -ne $key.PSChildName }) {
    $inst = (Get-ItemProperty $k.PSPath -Name DeviceInstance -ErrorAction SilentlyContinue).DeviceInstance
    if (($inst -and $present -contains $inst.ToUpper()) -or $used -contains (PortOf $k)) { continue }
    Remove-Item $k.PSPath -Recurse -Force -ErrorAction SilentlyContinue; $dropped++
}
"dropped registrations of disconnected printers: $dropped" | Out-File $out -Append -Encoding utf8
Start-Service Spooler
pnputil /scan-devices | Out-Null
Start-Sleep 15
Restart-Service Spooler -Force  # usbmon picks up the new port only after a restart
$new = Get-ChildItem $base | Where-Object { (Get-ItemProperty $_.PSPath).DeviceInstance -eq $Instance } | ForEach-Object { PortOf $_ }
"new port: $new" | Out-File $out -Append -Encoding utf8

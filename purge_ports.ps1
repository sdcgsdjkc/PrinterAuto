# Runs as SYSTEM (via a one-shot scheduled task): removes USB printer port registrations (USBPRINT device
# interfaces) of printers that are NOT connected now. Backup of the whole key is exported first.
$guid = '{28d78fad-5a12-11d1-ae5b-0000f803a8c2}'
$base = "HKLM:\SYSTEM\CurrentControlSet\Control\DeviceClasses\$guid"
$out = 'C:\PrinterAuto\purge_ports.log'
$bak = 'C:\PrinterAuto\backup_ports_' + (Get-Date -Format 'yyyyMMdd_HHmmss') + '.reg'
reg export "HKLM\SYSTEM\CurrentControlSet\Control\DeviceClasses\$guid" $bak /y | Out-Null
"backup: $bak" | Out-File $out -Encoding utf8

$present = @(Get-PnpDevice -PresentOnly | ForEach-Object { $_.InstanceId.ToUpper() })
$removed = 0; $kept = 0
foreach ($k in Get-ChildItem $base) {
    $inst = (Get-ItemProperty $k.PSPath -Name DeviceInstance -ErrorAction SilentlyContinue).DeviceInstance
    if ($inst -and $present -contains $inst.ToUpper()) { $kept++; "kept: $inst" | Out-File $out -Append -Encoding utf8; continue }
    Remove-Item $k.PSPath -Recurse -Force -ErrorAction SilentlyContinue
    if (Test-Path $k.PSPath) { "FAILED: $($k.PSChildName)" | Out-File $out -Append -Encoding utf8 } else { $removed++ }
}
Restart-Service Spooler -Force
"removed=$removed kept=$kept ports_now=$((Get-PrinterPort | Where-Object Name -match '^USB\d{3}$').Count)" | Out-File $out -Append -Encoding utf8

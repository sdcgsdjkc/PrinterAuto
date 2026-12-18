# Run elevated: removes dead ports from USB Monitor\Ports (the list EnumPorts returns). With ~150 dead
# USBnnn ports AdjProg never sees the live one and fails with Communication error 20000010.
# Keeps ports used by a printer queue or belonging to a connected device. Backup is exported first.
$key = 'HKLM\SYSTEM\CurrentControlSet\Control\Print\Monitors\USB Monitor\Ports'
$out = 'C:\PrinterAuto\purge_usbmon_ports.log'
$bak = 'C:\PrinterAuto\backup_usbmon_ports_' + (Get-Date -Format 'yyyyMMdd_HHmmss') + '.reg'
reg export $key $bak /y | Out-Null
"backup: $bak" | Out-File $out -Encoding utf8

$used = @(Get-Printer | ForEach-Object { $_.PortName.ToUpper() })
$present = @(Get-PnpDevice -PresentOnly | ForEach-Object { $_.InstanceId.ToUpper() })
Stop-Service Spooler -Force
$removed = 0
foreach ($k in Get-ChildItem "Registry::$key") {
    $dev = (Get-ItemProperty $k.PSPath -Name 'Device Id' -ErrorAction SilentlyContinue).'Device Id'
    if ($used -contains $k.PSChildName.ToUpper() -or ($dev -and $present -contains $dev.ToUpper())) {
        "kept: $($k.PSChildName) $dev" | Out-File $out -Append -Encoding utf8; continue
    }
    Remove-Item $k.PSPath -Recurse -Force -ErrorAction SilentlyContinue
    if (Test-Path $k.PSPath) { "FAILED: $($k.PSChildName)" | Out-File $out -Append -Encoding utf8 } else { $removed++ }
}
Start-Service Spooler
"removed=$removed ports_now=$((Get-PrinterPort).Count)" | Out-File $out -Append -Encoding utf8

# Run elevated: drops USB Monitor\UsbPortList entries of ports that no longer exist (usbmon recreates
# ports from this list), restarts the spooler twice and logs whether dead ports come back.
$k = 'HKLM\SYSTEM\CurrentControlSet\Control\Print\Monitors\USB Monitor'
$out = 'C:\PrinterAuto\purge_usbportlist.log'
$bak = 'C:\PrinterAuto\backup_usbportlist_' + (Get-Date -Format 'yyyyMMdd_HHmmss') + '.reg'
reg export "$k\UsbPortList" $bak /y | Out-Null
"backup: $bak" | Out-File $out -Encoding utf8
$keep = @(Get-ChildItem "Registry::$k\Ports" | ForEach-Object PSChildName)
Stop-Service Spooler -Force
$list = Get-Item "Registry::$k\UsbPortList"
$removed = 0
foreach ($n in $list.GetValueNames()) {
    if ($keep -notcontains $n) { Remove-ItemProperty "Registry::$k\UsbPortList" -Name $n; $removed++ }
}
Start-Service Spooler
Start-Sleep 5
"removed=$removed after_restart_1: ports=$((Get-PrinterPort | Where-Object Name -match '^USB\d{3}$').Count) list=$((Get-Item "Registry::$k\UsbPortList").ValueCount)" | Out-File $out -Append -Encoding utf8
Restart-Service Spooler -Force
Start-Sleep 5
"after_restart_2: ports=$((Get-PrinterPort | Where-Object Name -match '^USB\d{3}$').Count) list=$((Get-Item "Registry::$k\UsbPortList").ValueCount)" | Out-File $out -Append -Encoding utf8

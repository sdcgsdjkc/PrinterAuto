# Run elevated: removes the orphaned "Send to OneNote" App Monitor port. Its ~130-char name breaks
# port enumeration in old 32-bit tools (Epson AdjProg sees no USB ports -> Communication error 20000010).
$k = 'HKLM\SYSTEM\CurrentControlSet\Control\Print\Monitors\Appmon\Ports'
$out = 'C:\PrinterAuto\remove_onenote_port.log'
$bak = 'C:\PrinterAuto\backup_appmon_ports_' + (Get-Date -Format 'yyyyMMdd_HHmmss') + '.reg'
reg export $k $bak /y | Out-Null
"backup: $bak" | Out-File $out -Encoding utf8
$used = @(Get-Printer | ForEach-Object PortName)
foreach ($p in Get-PrinterPort | Where-Object { $_.PortMonitor -eq 'App Monitor' -and $used -notcontains $_.Name }) {
    try { Remove-PrinterPort -Name $p.Name -ErrorAction Stop; "removed: $($p.Name)" | Out-File $out -Append -Encoding utf8 }
    catch { "Remove-PrinterPort failed: $($_.Exception.Message)" | Out-File $out -Append -Encoding utf8 }
}
Stop-Service Spooler -Force
Get-ChildItem "Registry::$k" | Where-Object { $used -notcontains $_.PSChildName } | ForEach-Object {
    Remove-Item $_.PSPath -Recurse -Force; "removed key: $($_.PSChildName)" | Out-File $out -Append -Encoding utf8
}
Start-Service Spooler
Start-Sleep 3
"app monitor ports now: $((Get-PrinterPort | Where-Object PortMonitor -eq 'App Monitor').Count)" | Out-File $out -Append -Encoding utf8

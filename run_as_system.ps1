# Run elevated: executes purge_ports.ps1 once as SYSTEM through a temporary scheduled task, then deletes the task.
$name = 'PrinterAuto-PurgePorts'
$a = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument '-NoProfile -ExecutionPolicy Bypass -File "C:\PrinterAuto\purge_ports.ps1"'
Register-ScheduledTask -TaskName $name -Action $a -User 'SYSTEM' -RunLevel Highest -Force | Out-Null
Start-ScheduledTask -TaskName $name
do { Start-Sleep 2 } while ((Get-ScheduledTask -TaskName $name).State -eq 'Running')
Unregister-ScheduledTask -TaskName $name -Confirm:$false

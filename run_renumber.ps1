# Run elevated: executes renumber_port.ps1 once as SYSTEM through a temporary scheduled task, then deletes the task.
param([Parameter(Mandatory)][string]$Instance)
$name = 'PrinterAuto-Renumber'
$a = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$PSScriptRoot\renumber_port.ps1`" -Instance `"$Instance`""
Register-ScheduledTask -TaskName $name -Action $a -User 'SYSTEM' -RunLevel Highest -Force | Out-Null
Start-ScheduledTask -TaskName $name
do { Start-Sleep 2 } while ((Get-ScheduledTask -TaskName $name).State -eq 'Running')
Unregister-ScheduledTask -TaskName $name -Confirm:$false

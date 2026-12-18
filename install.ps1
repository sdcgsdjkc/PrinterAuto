# Registers PrinterAuto to start at logon with admin rights (needed for driver installs / port changes)
# and puts a desktop shortcut that opens already-connected printers. Run elevated, from the PrinterAuto folder
# (works for the built PrinterAuto.exe on any PC and for the Python sources with venv).
$app = $PSScriptRoot
$user = "$env:USERDOMAIN\$env:USERNAME"
if (Test-Path "$app\PrinterAuto.exe") {
    $exe = "$app\PrinterAuto.exe"; $arg = ''
} else {
    $exe = "$app\venv\Scripts\pythonw.exe"; $arg = "`"$app\printer_auto.py`""
}

$set = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit 0 -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Highest

$a1 = if ($arg) { New-ScheduledTaskAction -Execute $exe -Argument $arg -WorkingDirectory $app } else { New-ScheduledTaskAction -Execute $exe -WorkingDirectory $app }
Register-ScheduledTask -TaskName 'PrinterAuto' -Action $a1 -Trigger (New-ScheduledTaskTrigger -AtLogOn -User $user) `
    -Principal $principal -Settings $set -Force | Out-Null

$a2 = New-ScheduledTaskAction -Execute $exe -Argument "$arg --now".Trim() -WorkingDirectory $app
Register-ScheduledTask -TaskName 'PrinterAuto-Now' -Action $a2 -Principal $principal -Settings $set -Force | Out-Null

$desktop = [Environment]::GetFolderPath('Desktop')
$ws = New-Object -ComObject WScript.Shell
$lnk = $ws.CreateShortcut("$desktop\PrinterAuto.lnk")
$lnk.TargetPath = "$env:SystemRoot\System32\schtasks.exe"
$lnk.Arguments = '/run /tn PrinterAuto-Now'
$lnk.IconLocation = "$app\printerauto.ico,0"
$lnk.WindowStyle = 7
$lnk.Save()

Start-ScheduledTask -TaskName 'PrinterAuto'
"installed: $exe" | Out-File "$app\install.log" -Encoding utf8

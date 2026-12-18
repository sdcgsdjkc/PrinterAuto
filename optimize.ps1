# PC optimisation requested by the user. Run elevated. Startup entries are disabled the same way
# Task Manager does it (StartupApproved), so they can be re-enabled there. Writes backup + restore.ps1.
$ErrorActionPreference = 'Continue'
$dir = 'C:\PrinterAuto\backup_optimize_' + (Get-Date -Format 'yyyyMMdd_HHmmss')
New-Item -ItemType Directory -Force $dir | Out-Null
Start-Transcript "$dir\optimize.log" | Out-Null

# ---------- 1. startup
$names = 'OneDrive', 'MicrosoftEdgeAutoLaunch_*', 'iTunesHelper', 'CDAServer', 'PTM6500Monitor', 'Pantum-P2500-Series',
         'EPLTarget\P*', 'DualSenseX', 'AirPodsDesktop', 'Warp'
$disabled = [byte[]](3, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
$pairs = @(
    @{ Run = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'; Appr = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run' },
    @{ Run = 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Run'; Appr = 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run' },
    @{ Run = 'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Run'; Appr = 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run32' }
)
$undo = @()
foreach ($p in $pairs) {
    $run = Get-ItemProperty $p.Run -ErrorAction SilentlyContinue
    if (-not $run) { continue }
    if (-not (Test-Path $p.Appr)) { New-Item -Path $p.Appr -Force | Out-Null }
    foreach ($prop in $run.PSObject.Properties) {
        if ($prop.Name -like 'PS*') { continue }
        if (-not ($names | Where-Object { $prop.Name -like $_ })) { continue }
        $old = (Get-ItemProperty $p.Appr -Name $prop.Name -ErrorAction SilentlyContinue).($prop.Name)
        $undo += [pscustomobject]@{ Key = $p.Appr; Name = $prop.Name; Old = if ($old) { [Convert]::ToBase64String($old) } else { '' } }
        New-ItemProperty -Path $p.Appr -Name $prop.Name -Value $disabled -PropertyType Binary -Force | Out-Null
        "автозапуск выключен: $($prop.Name)"
    }
}
# Startup-folder shortcuts with matching names
foreach ($folder in "$env:APPDATA\Microsoft\Windows\Start Menu\Programs\Startup", "$env:ProgramData\Microsoft\Windows\Start Menu\Programs\Startup") {
    $appr = if ($folder -like "$env:APPDATA*") { 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\StartupFolder' }
            else { 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\StartupFolder' }
    Get-ChildItem $folder -ErrorAction SilentlyContinue | Where-Object { $n = $_.BaseName; $names | Where-Object { $n -like "$_*" } } | ForEach-Object {
        if (-not (Test-Path $appr)) { New-Item -Path $appr -Force | Out-Null }
        $undo += [pscustomobject]@{ Key = $appr; Name = $_.Name; Old = '' }
        New-ItemProperty -Path $appr -Name $_.Name -Value $disabled -PropertyType Binary -Force | Out-Null
        "автозапуск выключен: $($_.Name)"
    }
}
$undo | Export-Csv "$dir\startup.csv" -NoTypeInformation -Encoding UTF8
foreach ($proc in 'OneDrive', 'iTunesHelper', 'CDASrv', 'ptm6500PushMonitor', 'pt2500Csm', 'E_YATIPRE', 'DualSenseX',
                  'AirPodsDesktop', 'warp', 'copilotapphost') {
    Get-Process $proc -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
}

# ---------- 2. services + telemetry + background apps
$svc = 'DiagTrack', 'dmwappushservice', 'WSearch', 'MapsBroker', 'RetailDemo', 'WerSvc'
Get-Service $svc -ErrorAction SilentlyContinue | ForEach-Object {
    [pscustomobject]@{ Name = $_.Name; StartType = (Get-CimInstance Win32_Service -Filter "Name='$($_.Name)'").StartMode }
} | Export-Csv "$dir\services.csv" -NoTypeInformation -Encoding UTF8
foreach ($s in $svc) {
    if (Get-Service $s -ErrorAction SilentlyContinue) {
        Stop-Service $s -Force -ErrorAction SilentlyContinue; Set-Service $s -StartupType Disabled; "служба выключена: $s"
    }
}
New-Item 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\DataCollection' -Force | Out-Null
Set-ItemProperty 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\DataCollection' -Name AllowTelemetry -Value 0 -Type DWord
Set-ItemProperty 'HKCU:\Software\Microsoft\Windows\CurrentVersion\BackgroundAccessApplications' -Name GlobalUserDisabled -Value 1 -Type DWord
Set-ItemProperty 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Search' -Name BackgroundAppGlobalToggle -Value 0 -Type DWord -ErrorAction SilentlyContinue
foreach ($t in '\Microsoft\Windows\Application Experience\Microsoft Compatibility Appraiser',
               '\Microsoft\Windows\Application Experience\ProgramDataUpdater',
               '\Microsoft\Windows\Customer Experience Improvement Program\Consolidator',
               '\Microsoft\Windows\Customer Experience Improvement Program\UsbCeip') {
    schtasks /Change /TN $t /Disable 2>$null | Out-Null; "задание телеметрии выключено: $t"
}
"фоновые приложения и телеметрия выключены"

# ---------- 3. temp files (keeps anything in use, and Claude's own working folder)
$before = (Get-PSDrive C).Free
Get-ChildItem $env:TEMP -Force -ErrorAction SilentlyContinue | Where-Object Name -ne 'claude' |
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
Get-ChildItem 'C:\Windows\Temp' -Force -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
Stop-Service wuauserv, bits -Force -ErrorAction SilentlyContinue
Get-ChildItem 'C:\Windows\SoftwareDistribution\Download' -Force -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
Start-Service wuauserv, bits -ErrorAction SilentlyContinue
"освобождено на диске C: {0:N0} МБ" -f (((Get-PSDrive C).Free - $before) / 1MB)

# ---------- restore script
@"
# Run elevated to undo PrinterAuto optimisation.
Import-Csv '$dir\services.csv' | ForEach-Object { Set-Service `$_.Name -StartupType (@{Auto='Automatic';Manual='Manual';Disabled='Disabled'}[`$_.StartType]) }
Import-Csv '$dir\startup.csv' | ForEach-Object { if (`$_.Old) { New-ItemProperty -Path `$_.Key -Name `$_.Name -Value ([Convert]::FromBase64String(`$_.Old)) -PropertyType Binary -Force | Out-Null } else { Remove-ItemProperty -Path `$_.Key -Name `$_.Name -ErrorAction SilentlyContinue } }
Remove-ItemProperty 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\DataCollection' -Name AllowTelemetry -ErrorAction SilentlyContinue
Set-ItemProperty 'HKCU:\Software\Microsoft\Windows\CurrentVersion\BackgroundAccessApplications' -Name GlobalUserDisabled -Value 0
"@ | Out-File "$dir\restore.ps1" -Encoding utf8
Stop-Transcript | Out-Null
$dir | Out-File 'C:\PrinterAuto\last_optimize.txt' -Encoding utf8

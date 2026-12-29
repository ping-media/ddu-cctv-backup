# Run through Setup.bat. Safe to run again.
param([string]$RegisterFor)
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent

if ($RegisterFor) {   # second, administrator part: create the background task
    try {
        $action = New-ScheduledTaskAction -Execute "$env:SystemRoot\System32\cmd.exe" `
            -Argument "/d /c `"`"$PSScriptRoot\background.bat`"`"" -WorkingDirectory $root
        $trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).Date -RepetitionInterval (New-TimeSpan -Minutes 30)   # no end
        # S4U: runs with no window, even when nobody is signed in, without storing the Windows password
        $who = New-ScheduledTaskPrincipal -UserId $RegisterFor -LogonType S4U -RunLevel Limited
        $settings = New-ScheduledTaskSettingsSet -WakeToRun -StartWhenAvailable -AllowStartIfOnBatteries `
            -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Days 3)
        Register-ScheduledTask -TaskName 'CCTV Backup' -Action $action -Trigger $trigger -Principal $who -Settings $settings -Force | Out-Null

        # Nothing uploads while Windows sleeps. When plugged in: never sleep by itself or on closing the lid,
        # and if someone puts it to sleep, let the task wake it. The screen still turns off; battery settings stay.
        $power = '/change standby-timeout-ac 0', '/change hibernate-timeout-ac 0',
            '/setacvalueindex SCHEME_CURRENT SUB_BUTTONS LIDACTION 0',
            '/setacvalueindex SCHEME_CURRENT SUB_SLEEP RTCWAKE 1', '/setactive SCHEME_CURRENT'
        $failed = $false
        foreach ($p in $power) { & powercfg $p.Split(' '); if ($LASTEXITCODE) { $failed = $true } }
        if ($failed) {
            Write-Host 'Could not change every power setting. In Windows power settings, set sleep to "Never" while plugged in.' -ForegroundColor Yellow
            Read-Host 'Press Enter to continue'
        }
        exit 0
    } catch { Write-Host $_ -ForegroundColor Red; Read-Host 'Press Enter to close'; exit 1 }
}

if (-not $root.StartsWith("$env:USERPROFILE\", [StringComparison]::OrdinalIgnoreCase)) {
    # Elsewhere, other accounts could have planted files before the folder is locked below
    Write-Host "Wrong place. Delete this copy, copy the folder again from the original to $env:USERPROFILE\cctv-backup, and run Setup there." -ForegroundColor Yellow
    exit 1
}
# Rebuilding the Python folder under a running backup deletes its files and breaks both. A running .exe cannot be
# opened for writing, so this also sees a backup that runs in the background.
foreach ($exe in "$root\.venv\Scripts\python.exe", "$root\.venv\Scripts\pythonw.exe") {
    if (-not (Test-Path $exe)) { continue }
    try { [IO.File]::Open($exe, 'Open', 'ReadWrite').Close() } catch {
        Write-Host 'A backup or the CCTV Backup window is running. Restart the PC, then run Setup again.' -ForegroundColor Yellow
        exit 1
    }
}
if (-not (Get-Command py -ErrorAction SilentlyContinue)) {
    Write-Host 'Python is not installed. Run this, then start Setup again:' -ForegroundColor Yellow
    Write-Host '  winget install Python.Python.3.13'
    exit 1
}
$me = [Security.Principal.WindowsIdentity]::GetCurrent().Name
# The background task runs these files and .env holds passwords, so allow only
# this user, Administrators (S-1-5-32-544) and SYSTEM (S-1-5-18), before anything is installed or elevated.
& icacls $root /inheritance:r /grant:r "${me}:(OI)(CI)F" '*S-1-5-32-544:(OI)(CI)F' '*S-1-5-18:(OI)(CI)F' /Q | Out-Null
if ($LASTEXITCODE) { throw "Could not protect the folder $root" }
& icacls "$root\*" /reset /T /Q | Out-Null
if ($LASTEXITCODE) { throw "Could not protect the files in $root" }

$python = "$root\.venv\Scripts\python.exe"
& py -3 -m venv --clear "$root\.venv"   # always rebuilt: never run a Python that was already lying here
if ($LASTEXITCODE) { throw 'Could not create the Python environment. Is a backup running?' }
& $python -m pip install --quiet --disable-pip-version-check 'boto3>=1.36,<2' tzdata 'imageio-ffmpeg>=0.6,<1'
if ($LASTEXITCODE) { throw 'Could not install the Python packages. Is the internet working?' }

if (-not (Test-Path "$root\.env")) {
    Copy-Item "$root\config.example.env" "$root\.env"
    Write-Host 'Fill in the settings, save, and close Notepad.'
    Start-Process notepad "$root\.env" -Wait
}
& icacls "$root\.env" /inheritance:r /grant:r "${me}:F" | Out-Null   # passwords: this user only
if ($LASTEXITCODE) { throw 'Could not protect the .env file' }

Write-Host 'Checking the NVR login and recordings (about 30 seconds)...'
& $python "$root\backup.py" --config "$root\.env" --list
if ($LASTEXITCODE) { throw 'The NVR check failed. Fix .env, then run Setup again.' }

Write-Host 'Windows will now ask for permission to create the background task.'
$arguments = "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" -RegisterFor `"$me`""
$p = Start-Process powershell -Verb RunAs -Wait -PassThru -ArgumentList $arguments
if ($p.ExitCode) { throw 'The background task was not created.' }

& "$PSScriptRoot\icon.ps1"
Write-Host 'Done. The backup now checks for new recordings every 30 minutes, in the background. Open "CCTV Backup" on the desktop to see it or to upload by hand.' -ForegroundColor Green

# Puts the CCTV Backup icon on the desktop. Setup runs this, and so does every background check, so a deleted or
# broken icon comes back within 30 minutes.
$root = Split-Path $PSScriptRoot -Parent
$target = "$root\.venv\Scripts\pythonw.exe"   # pythonw: no black window behind it
$arguments = "`"$root\gui.py`""
$file = "$([Environment]::GetFolderPath('Desktop'))\CCTV Backup.lnk"
$shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut($file)   # opens the icon if it exists
if ((Test-Path $file) -and $shortcut.TargetPath -eq $target -and $shortcut.Arguments -eq $arguments) { return }
$shortcut.TargetPath = $target
$shortcut.Arguments = $arguments
$shortcut.WorkingDirectory = $root
$shortcut.IconLocation = "$env:SystemRoot\System32\imageres.dll,18"
$shortcut.Save()

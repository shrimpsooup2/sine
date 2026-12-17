# Installs Sine's Python dependencies and adds Desktop + Start Menu shortcuts.
# Run:  powershell -ExecutionPolicy Bypass -File install.ps1
$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path

$python = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $python) { throw "Python 3.10+ is required: https://www.python.org/downloads/" }
& $python -m pip install --upgrade -r "$here\requirements.txt"

$pythonw = Join-Path (Split-Path $python) "pythonw.exe"
$shell = New-Object -ComObject WScript.Shell
foreach ($dir in @([Environment]::GetFolderPath("Desktop"), [Environment]::GetFolderPath("Programs"))) {
    $lnk = $shell.CreateShortcut((Join-Path $dir "Sine.lnk"))
    $lnk.TargetPath = $pythonw
    $lnk.Arguments = "`"$here\sine.pyw`""
    $lnk.WorkingDirectory = $here
    $lnk.Description = "Sine desktop buddy"
    $lnk.Save()
}
Write-Host "Done. Launch Sine from the Desktop or Start Menu shortcut."

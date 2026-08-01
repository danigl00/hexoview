# Creates a desktop shortcut that launches the recording viewer.
#
# The shortcut runs uv.exe directly, with no .vbs or .bat in between, because
# hospital policy commonly blocks scripts from starting other programs.
#
# Run once per machine, from the repo root:
#     powershell -ExecutionPolicy Bypass -File launch\create_shortcut.ps1

# Where the file browser should open. Change this to suit the machine.
$startDir = 'path/to/Hexoskin/recordings/'

$repo = Split-Path -Parent $PSScriptRoot
$icon = Join-Path $PSScriptRoot 'recording_viewer.ico'
$desktop = [Environment]::GetFolderPath('Desktop')
$link = Join-Path $desktop 'Recording Viewer.lnk'

$uv = Get-Command uv -ErrorAction SilentlyContinue
if (-not $uv) {
    Write-Error "uv is not on PATH for this user. Install uv, then run this again."
    exit 1
}

$shell = New-Object -ComObject WScript.Shell
$sc = $shell.CreateShortcut($link)
$sc.TargetPath = $uv.Source
$sc.Arguments = "run hexoview run --start-dir `"$startDir`""
$sc.WorkingDirectory = $repo
$sc.Description = 'Hexoskin recording viewer'
$sc.WindowStyle = 7          # start minimised
if (Test-Path $icon) { $sc.IconLocation = $icon }
$sc.Save()

Write-Host "Desktop shortcut created: $link"
Write-Host "Target : $($uv.Source) run hexoview run"
Write-Host "Folder : $repo"
Write-Host ""
Write-Host "Test it now by double-clicking the icon on the desktop."

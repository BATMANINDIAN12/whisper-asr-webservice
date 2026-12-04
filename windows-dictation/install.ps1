$ErrorActionPreference = "Stop"

$ClientDirectory = Split-Path -Parent $MyInvocation.MyCommand.Path
$ProjectRoot = Split-Path -Parent $ClientDirectory
$EnvironmentDirectory = Join-Path $ClientDirectory ".venv"
$Python = Join-Path $EnvironmentDirectory "Scripts\python.exe"
$PythonWindowed = Join-Path $EnvironmentDirectory "Scripts\pythonw.exe"

$PythonExecutable = $null
$PythonArguments = @()
$PythonVersion = $null
if ($PythonCommand = Get-Command python -ErrorAction SilentlyContinue) {
    $VersionOutput = & $PythonCommand.Source --version
    if ($LASTEXITCODE -eq 0 -and $VersionOutput -match "^Python 3\.(12|13)\.") {
        $PythonExecutable = $PythonCommand.Source
        $PythonVersion = $Matches[1]
    }
}

if (-not $PythonExecutable -and (Get-Command py -ErrorAction SilentlyContinue)) {
    $PreviousErrorActionPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = "Continue"
        foreach ($Version in @("3.12", "3.13")) {
            & py "-$Version" --version *> $null
            if ($LASTEXITCODE -eq 0) {
                $PythonExecutable = (Get-Command py).Source
                $PythonArguments = @("-$Version")
                $PythonVersion = $Version
                break
            }
        }
    } finally {
        $ErrorActionPreference = $PreviousErrorActionPreference
    }
}

if (-not $PythonExecutable) {
    throw "Install Python 3.12 or 3.13 for Windows, then run this script again."
}

if (-not (Test-Path $Python)) {
    & $PythonExecutable @PythonArguments -m venv $EnvironmentDirectory
    if ($LASTEXITCODE -ne 0) {
        throw "Could not create the helper's virtual environment."
    }
}

& $Python -m pip install --disable-pip-version-check -r (Join-Path $ClientDirectory "requirements.txt")
if ($LASTEXITCODE -ne 0) {
    throw "Could not install the microphone helper dependencies."
}

$StartupDirectory = [Environment]::GetFolderPath("Startup")
$ShortcutPath = Join-Path $StartupDirectory "Whisper Dictation.lnk"
$Shell = New-Object -ComObject WScript.Shell
$Shortcut = $Shell.CreateShortcut($ShortcutPath)
$Shortcut.TargetPath = $PythonWindowed
$Shortcut.Arguments = "`"$(Join-Path $ClientDirectory 'bridge.py')`""
$Shortcut.WorkingDirectory = $ProjectRoot
$Shortcut.Description = "Global Alt+3 microphone bridge for Whisper ASR"
$Shortcut.Save()

Write-Host "Installed the Alt+3 bridge for Windows login."
Write-Host "It will start Docker Desktop and the dictation service when Alt+3 is first pressed."
Write-Host "Logs: $env:LOCALAPPDATA\WhisperDictation\bridge.log"

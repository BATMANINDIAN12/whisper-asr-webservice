$StartupDirectory = [Environment]::GetFolderPath("Startup")
$ShortcutPath = Join-Path $StartupDirectory "Whisper Dictation.lnk"
if (Test-Path -LiteralPath $ShortcutPath) {
    Remove-Item -LiteralPath $ShortcutPath
    Write-Host "Removed the Whisper Dictation startup shortcut."
} else {
    Write-Host "The Whisper Dictation startup shortcut is not installed."
}

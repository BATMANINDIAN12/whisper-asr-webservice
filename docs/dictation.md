# Windows Dictation with Docker

The optional dictation setup records microphone audio on Windows and transcribes it with the GPU Docker service in this
repository. The Windows helper listens for the global `Alt+3` shortcut. The first press starts recording and starts
Docker Desktop plus the service if they are not ready. The second press stops recording, waits for the model if needed,
and uploads the audio. Docker stays running until you stop it yourself.

## Requirements

- Windows 10 or 11 with Docker Desktop using its WSL 2 backend
- An NVIDIA GPU with Docker GPU passthrough enabled
- Python 3.12 or 3.13 on Windows for the small microphone and hotkey helper
- Internet access the first time the image is built; later starts use the model bundled in that image

The GPU container setup follows Docker Desktop's [GPU support for Windows](https://docs.docker.com/desktop/features/gpu)
requirements. Confirm Docker can start a GPU container before relying on this workflow.

## Install the Windows helper

From the repository directory, run this once in PowerShell:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\windows-dictation\install.ps1
```

The helper starts at your next Windows login. To start it immediately, run:

```powershell
& .\windows-dictation\.venv\Scripts\pythonw.exe .\windows-dictation\bridge.py
```

The helper records from the default Windows microphone. It stores an unfinished take in memory while Docker starts or
while a failed upload is retried; it does not write recordings to the Windows filesystem. Press `Alt+3` again to retry a
pending upload. The transcript is copied to the clipboard when ready.

## Container and files

On the first `Alt+3` press, the helper starts Docker Desktop if needed. It builds the local `large-v3` image if the image
is missing, then starts the service and waits for `/health` to report that the model is loaded. The first build downloads
the model; later runs work offline as long as the image remains on the machine.

The service is available locally on `http://127.0.0.1:9001`. Each successful upload saves a UTC timestamped `.wav` and `.txt`
under `/recordings` inside the container. Stopping and starting the same container keeps those files. Removing the
container deletes them. Removing only the container leaves the image and model installed.

Stop the service but keep its files with:

```powershell
docker compose -f docker-compose.dictation.yml stop
```

Start that same container again with:

```powershell
docker compose -f docker-compose.dictation.yml start
```

Remove the container and its bundled model image with:

```powershell
docker compose -f docker-compose.dictation.yml down --rmi all
```

The helper will rebuild the image on a later hotkey press if it has been removed. Rebuilding requires internet access.
The helper's diagnostic log is at `%LOCALAPPDATA%\WhisperDictation\bridge.log`.

To remove the Windows login shortcut, run `windows-dictation\uninstall.ps1`. This does not remove Docker files or the
helper's Python environment.

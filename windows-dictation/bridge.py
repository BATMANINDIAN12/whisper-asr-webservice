"""Windows global-hotkey and microphone bridge for the Docker dictation service."""

from __future__ import annotations

import ctypes
import io
import json
import logging
import os
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
import wave
import winsound
from ctypes import wintypes
from datetime import datetime, timezone
from pathlib import Path

import sounddevice as sd


PROJECT_ROOT = Path(__file__).resolve().parents[1]
COMPOSE_FILE = PROJECT_ROOT / "docker-compose.dictation.yml"
COMPOSE_SERVICE = "whisper-dictation"
IMAGE_NAME = "whisper-asr-dictation:large-v3"
API_BASE_URL = "http://127.0.0.1:9001"
HOTKEY_ID = 1
MUTEX_NAME = "Local\\WhisperDictationAlt3Bridge"
ERROR_ALREADY_EXISTS = 183
WM_HOTKEY = 0x0312
MOD_ALT = 0x0001
MOD_NOREPEAT = 0x4000
CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
DOCKER_START_TIMEOUT_SECONDS = 300
SERVICE_READY_TIMEOUT_SECONDS = 30 * 60

LOG_DIR = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "WhisperDictation"
LOG_DIR.mkdir(parents=True, exist_ok=True)
logging.basicConfig(
    filename=LOG_DIR / "bridge.log",
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(threadName)s %(message)s",
)
logger = logging.getLogger("whisper_dictation")

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
user32.RegisterHotKey.restype = wintypes.BOOL
user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
user32.UnregisterHotKey.restype = wintypes.BOOL
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = ctypes.c_int
user32.MessageBoxW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
user32.MessageBoxW.restype = ctypes.c_int
user32.OpenClipboard.argtypes = [wintypes.HWND]
user32.OpenClipboard.restype = wintypes.BOOL
user32.CloseClipboard.argtypes = []
user32.CloseClipboard.restype = wintypes.BOOL
user32.EmptyClipboard.argtypes = []
user32.EmptyClipboard.restype = wintypes.BOOL
user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
user32.SetClipboardData.restype = ctypes.c_void_p
kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = ctypes.c_void_p
kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
kernel32.GlobalUnlock.restype = wintypes.BOOL
kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
kernel32.GlobalFree.restype = ctypes.c_void_p
kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateMutexW.restype = ctypes.c_void_p
kernel32.GetLastError.argtypes = []
kernel32.GetLastError.restype = wintypes.DWORD
kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
kernel32.CloseHandle.restype = wintypes.BOOL


def notify_error(message: str) -> None:
    logger.error(message)
    winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
    user32.MessageBoxW(None, message, "Whisper Dictation", 0x30)


def copy_to_clipboard(text: str) -> None:
    encoded = (text + "\0").encode("utf-16-le")
    memory = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(encoded))
    if not memory:
        raise ctypes.WinError(ctypes.get_last_error())
    pointer = kernel32.GlobalLock(memory)
    if not pointer:
        kernel32.GlobalFree(memory)
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        ctypes.memmove(pointer, encoded, len(encoded))
    finally:
        kernel32.GlobalUnlock(memory)

    for attempt in range(10):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.05 * (attempt + 1))
    else:
        kernel32.GlobalFree(memory)
        raise RuntimeError("Could not open the Windows clipboard")

    try:
        user32.EmptyClipboard()
        if not user32.SetClipboardData(CF_UNICODETEXT, memory):
            kernel32.GlobalFree(memory)
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        user32.CloseClipboard()


def _desktop_executable() -> Path | None:
    roots = [
        Path(os.environ.get("ProgramW6432", r"C:\Program Files")),
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")),
        Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "Programs",
    ]
    candidates = [root / "Docker" / "Docker" / "Docker Desktop.exe" for root in roots]
    return next((candidate for candidate in candidates if candidate.is_file()), None)


def _docker_executable() -> str:
    executable = shutil.which("docker")
    if executable:
        return executable
    roots = [
        Path(os.environ.get("ProgramW6432", r"C:\Program Files")),
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")),
    ]
    candidates = [root / "Docker" / "Docker" / "resources" / "bin" / "docker.exe" for root in roots]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    raise FileNotFoundError("Docker CLI was not found. Install Docker Desktop and its command-line tools.")


def _docker_command(*arguments: str, timeout: int = 30, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [_docker_executable(), *arguments],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=timeout,
        check=check,
    )


def _compose_command(*arguments: str, timeout: int | None = 120) -> subprocess.CompletedProcess[str]:
    command = [_docker_executable(), "compose", "-f", str(COMPOSE_FILE), *arguments]
    if timeout is None:
        with (LOG_DIR / "bridge.log").open("a", encoding="utf-8") as output:
            return subprocess.run(
                command,
                cwd=PROJECT_ROOT,
                stdout=output,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
                check=True,
            )
    return subprocess.run(
        command,
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=timeout,
        check=True,
    )


def _is_docker_available() -> bool:
    try:
        _docker_command("info", "--format", "{{.ServerVersion}}", timeout=5)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def _is_service_ready() -> bool:
    try:
        with urllib.request.urlopen(f"{API_BASE_URL}/health", timeout=2) as response:
            return response.status == 200
    except (OSError, urllib.error.URLError):
        return False


class DictationBridge:
    def __init__(self) -> None:
        self._state_lock = threading.Lock()
        self._audio_lock = threading.Lock()
        self._startup_lock = threading.Lock()
        self._stream: sd.InputStream | None = None
        self._recording_id: str | None = None
        self._audio_chunks: list[bytes] = []
        self._pending_recording: tuple[str, bytes] | None = None
        self._uploading = False

    def on_hotkey(self) -> None:
        with self._state_lock:
            if self._stream is not None:
                try:
                    self._stop_recording()
                except Exception as exc:
                    logger.exception("Could not stop microphone capture")
                    notify_error(f"Could not stop the microphone recording.\n\n{exc}")
                return
            if self._pending_recording is not None:
                if self._uploading:
                    logger.info("Ignored Alt+3 while a transcription is in progress")
                    winsound.MessageBeep(winsound.MB_ICONASTERISK)
                    return
                self._uploading = True
                threading.Thread(target=self._upload_pending, name="dictation-retry", daemon=True).start()
                return
            try:
                self._start_recording()
            except Exception as exc:
                logger.exception("Could not start microphone capture")
                notify_error(f"Could not start microphone recording. Check the microphone settings.\n\n{exc}")
                return

        winsound.MessageBeep(winsound.MB_OK)
        logger.info("Recording %s started", self._recording_id)
        threading.Thread(target=self._ensure_service_in_background, name="docker-startup", daemon=True).start()

    def _start_recording(self) -> None:
        device = sd.query_devices(kind="input")
        sample_rate = int(round(device["default_samplerate"]))
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
        self._recording_id = f"{timestamp}-{uuid.uuid4().hex}"
        with self._audio_lock:
            self._audio_chunks = []

        stream = sd.InputStream(
            device=None,
            channels=1,
            samplerate=sample_rate,
            dtype="int16",
            callback=self._capture_audio,
        )
        stream.start()
        self._stream = stream
        self._sample_rate = sample_rate

    def _capture_audio(self, audio, frames, time_info, status) -> None:
        if status:
            logger.warning("Microphone stream status: %s", status)
        with self._audio_lock:
            self._audio_chunks.append(audio.tobytes())

    def _stop_recording(self) -> None:
        stream = self._stream
        self._stream = None
        try:
            stream.stop()
        except Exception:
            logger.exception("Microphone stream reported an error while stopping")
        try:
            stream.close()
        except Exception:
            logger.exception("Microphone stream reported an error while closing")
        with self._audio_lock:
            raw_audio = b"".join(self._audio_chunks)
            self._audio_chunks = []
        recording_id = self._recording_id
        self._recording_id = None
        if not raw_audio or recording_id is None:
            notify_error("No microphone audio was captured.")
            return

        wav_buffer = io.BytesIO()
        with wave.open(wav_buffer, "wb") as audio_file:
            audio_file.setnchannels(1)
            audio_file.setsampwidth(2)
            audio_file.setframerate(self._sample_rate)
            audio_file.writeframes(raw_audio)

        self._pending_recording = (recording_id, wav_buffer.getvalue())
        self._uploading = True
        logger.info("Recording %s stopped; waiting for transcription", recording_id)
        winsound.MessageBeep(winsound.MB_ICONASTERISK)
        threading.Thread(target=self._upload_pending, name="dictation-upload", daemon=True).start()

    def _start_docker_desktop(self) -> None:
        executable = _desktop_executable()
        if executable is None:
            raise RuntimeError("Docker Desktop was not found. Install it and enable the WSL 2 backend.")
        logger.info("Starting Docker Desktop: %s", executable)
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        subprocess.Popen([str(executable)], cwd=PROJECT_ROOT, creationflags=flags)

    def _ensure_docker_daemon(self) -> None:
        _docker_executable()
        if _is_docker_available():
            return
        self._start_docker_desktop()
        deadline = time.monotonic() + DOCKER_START_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            if _is_docker_available():
                logger.info("Docker engine is ready")
                return
            time.sleep(2)
        raise TimeoutError("Docker Desktop did not become ready within five minutes")

    def _ensure_service_in_background(self) -> None:
        try:
            self._ensure_service()
        except Exception:
            # The active take stays in memory; the upload path will surface an error or retry.
            logger.exception("Background service startup failed while recording")

    def _ensure_service(self) -> None:
        try:
            with self._startup_lock:
                if _is_service_ready():
                    return
                self._ensure_docker_daemon()
                image = _docker_command("image", "inspect", IMAGE_NAME, check=False, timeout=15)
                if image.returncode != 0:
                    logger.info("Building the local dictation image and downloading large-v3")
                    _compose_command("build", COMPOSE_SERVICE, timeout=None)

                logger.info("Starting the dictation container if needed")
                _compose_command("up", "-d", "--no-build", COMPOSE_SERVICE)

                deadline = time.monotonic() + SERVICE_READY_TIMEOUT_SECONDS
                last_restart_check = 0.0
                restart_attempts = 0
                while time.monotonic() < deadline:
                    if _is_service_ready():
                        logger.info("Dictation API and model are ready")
                        return
                    now = time.monotonic()
                    if now - last_restart_check >= 30:
                        last_restart_check = now
                        status = _compose_command("ps", "--status", "running", "-q", COMPOSE_SERVICE)
                        if not status.stdout.strip():
                            restart_attempts += 1
                            if restart_attempts > 2:
                                raise RuntimeError("The dictation container exited repeatedly; inspect Docker logs.")
                            logger.warning("Dictation container is not running; starting it again")
                            _compose_command("up", "-d", "--no-build", COMPOSE_SERVICE)
                    time.sleep(2)
                raise TimeoutError("The dictation service did not become ready within 30 minutes")
        except Exception as exc:
            logger.exception("Could not start the dictation service")
            raise RuntimeError(f"Could not start Docker dictation: {exc}") from exc

    @staticmethod
    def _multipart_body(recording_id: str, wav_data: bytes) -> tuple[str, bytes]:
        boundary = f"----WhisperDictation{uuid.uuid4().hex}"
        body = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="recording_id"\r\n\r\n'
            f"{recording_id}\r\n"
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="recording.wav"\r\n'
            "Content-Type: audio/wav\r\n\r\n"
        ).encode("utf-8") + wav_data + f"\r\n--{boundary}--\r\n".encode("ascii")
        return boundary, body

    def _send_recording(self, recording_id: str, wav_data: bytes) -> dict:
        boundary, body = self._multipart_body(recording_id, wav_data)
        request = urllib.request.Request(
            f"{API_BASE_URL}/dictation/transcriptions",
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=30 * 60) as response:
            payload = json.loads(response.read().decode("utf-8"))
        if payload.get("recording_id") != recording_id or not isinstance(payload.get("text"), str):
            raise RuntimeError("The transcription service returned an invalid response")
        return payload

    def _upload_pending(self) -> None:
        with self._state_lock:
            pending = self._pending_recording
        if pending is None:
            with self._state_lock:
                self._uploading = False
            return

        recording_id, wav_data = pending
        try:
            self._ensure_service()
            result = self._send_recording(recording_id, wav_data)
            copy_to_clipboard(result["text"])
            with self._state_lock:
                if self._pending_recording and self._pending_recording[0] == recording_id:
                    self._pending_recording = None
                self._uploading = False
            logger.info(
                "Transcribed %s; saved %s and %s; copied transcript to clipboard",
                recording_id,
                result.get("audio_file"),
                result.get("transcript_file"),
            )
            winsound.MessageBeep(winsound.MB_OK)
        except Exception as exc:
            with self._state_lock:
                self._uploading = False
            logger.exception("Transcription failed; keeping recording in memory for retry")
            notify_error(
                "Transcription did not finish. The recording is still held in memory. "
                "Press Alt+3 to retry after checking Docker.\n\n"
                f"{exc}"
            )


def run() -> None:
    mutex = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if not mutex:
        raise ctypes.WinError(ctypes.get_last_error())
    if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(mutex)
        logger.info("Another Whisper Dictation bridge instance is already running")
        return

    bridge = DictationBridge()
    try:
        if not user32.RegisterHotKey(None, HOTKEY_ID, MOD_ALT | MOD_NOREPEAT, ord("3")):
            error = ctypes.get_last_error()
            raise OSError(error, "Could not register global Alt+3; another app may already use it")

        logger.info("Whisper Dictation bridge ready; Alt+3 toggles microphone recording")
        winsound.MessageBeep(winsound.MB_OK)
        message = wintypes.MSG()
        while True:
            result = user32.GetMessageW(ctypes.byref(message), None, 0, 0)
            if result == -1:
                raise ctypes.WinError(ctypes.get_last_error())
            if result == 0:
                return
            if message.message == WM_HOTKEY and message.wParam == HOTKEY_ID:
                bridge.on_hotkey()
    finally:
        user32.UnregisterHotKey(None, HOTKEY_ID)
        kernel32.CloseHandle(mutex)


if __name__ == "__main__":
    try:
        run()
    except Exception as exc:
        logger.exception("Whisper Dictation bridge stopped")
        notify_error(str(exc))

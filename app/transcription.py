"""Local speech-to-text via faster-whisper (no API key)."""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import os
import re
import signal
import subprocess
import tempfile
import wave
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_models: dict[str, Any] = {}
_lock = asyncio.Lock()
_TIMEOUT = 120
_MAX_SECONDS = 600
_MAX_OUTPUT = 1 << 20
_MAX_CONCURRENT = 2
_slots = asyncio.Semaphore(_MAX_CONCURRENT)
_AUDIO_SUFFIXES = frozenset({
    ".ogg", ".oga", ".opus", ".mp3", ".m4a", ".mp4", ".aac", ".wav", ".flac",
})
# Demuxers ffmpeg may pick when probing untrusted media; excludes playlist-like
# demuxers (hls, concat, ...) that dereference external file:/http: references.
_FFMPEG_FORMATS = "ogg,mp3,mov,mp4,m4a,aac,wav,flac,matroska,webm"

# whisper.cpp's supported language codes (src/whisper.cpp g_lang). Keep this
# synchronized with the binary family the backend shells out to.
WHISPER_LANGUAGE_CODES = frozenset({
    "en", "zh", "de", "es", "ru", "ko", "fr", "ja", "pt", "tr",
    "pl", "ca", "nl", "ar", "sv", "it", "id", "hi", "fi", "vi",
    "he", "uk", "el", "ms", "cs", "ro", "da", "hu", "ta", "no",
    "th", "ur", "hr", "bg", "lt", "la", "mi", "ml", "cy", "sk",
    "te", "fa", "lv", "bn", "sr", "az", "sl", "kn", "et", "mk",
    "br", "eu", "is", "hy", "ne", "mn", "bs", "kk", "sq", "sw",
    "gl", "mr", "pa", "si", "km", "sn", "yo", "so", "af", "oc",
    "ka", "be", "tg", "sd", "gu", "am", "yi", "lo", "uz", "fo",
    "ht", "ps", "tk", "nn", "mt", "sa", "lb", "my", "bo", "tl",
    "mg", "as", "tt", "haw", "ln", "ha", "ba", "jw", "su", "yue",
})
_DETECTED_LANGUAGE_RE = re.compile(rb"auto-detected language: ([a-z]{2,3})\b")

def _suffix(filename: str) -> str:
    suffix = Path(filename).suffix.lower()
    return suffix if suffix in _AUDIO_SUFFIXES else ".audio"


def _load(name: str) -> Any:
    from faster_whisper import WhisperModel

    return WhisperModel(name, device="cpu", compute_type="int8")


def _transcribe(
    model: Any,
    content: bytes,
    filename: str,
    language: str | None,
) -> str:
    options = {
        "language": language,
        "beam_size": 5,
        "vad_filter": True,
    }
    try:
        segments, _ = model.transcribe(io.BytesIO(content), **options)
    except Exception:  # noqa: BLE001
        with tempfile.NamedTemporaryFile(suffix=_suffix(filename)) as handle:
            handle.write(content)
            handle.flush()
            segments, _ = model.transcribe(handle.name, **options)
    return " ".join(segment.text.strip() for segment in segments).strip()


async def transcribe_local(
    content: bytes,
    filename: str,
    model_name: str,
    language: str | None,
) -> str | None:
    if not await _acquire_slot():
        return None
    job: asyncio.Future[str] | None = None
    try:
        async with _lock:
            model = _models.get(model_name)
            if model is None:
                model = await asyncio.to_thread(_load, model_name)
                _models[model_name] = model
        job = asyncio.ensure_future(
            asyncio.to_thread(_transcribe, model, content, filename, language)
        )
        text = await asyncio.wait_for(asyncio.shield(job), _TIMEOUT)
    except TimeoutError:
        logger.warning("Local transcription timed out")
        return None
    except Exception:
        logger.warning("Local transcription failed", exc_info=True)
        return None
    finally:
        # The thread cannot be interrupted, so the slot stays held until it exits.
        if job is not None and not job.done():
            job.add_done_callback(_release_slot)
        else:
            _slots.release()
    return text or None


async def _acquire_slot() -> bool:
    try:
        await asyncio.wait_for(_slots.acquire(), _TIMEOUT)
    except TimeoutError:
        logger.warning("Transcription rejected: all slots busy")
        return False
    return True


def _release_slot(job: asyncio.Future[str]) -> None:
    if not job.cancelled() and job.exception() is not None:
        logger.warning("Late local transcription failed", exc_info=job.exception())
    _slots.release()


def _kill(process: asyncio.subprocess.Process) -> None:
    with contextlib.suppress(ProcessLookupError):
        if os.name == "nt":
            # no process groups on Windows: /T walks the child tree instead
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                capture_output=True,
                check=False,
            )
            process.kill()
        else:
            # Children run in their own session, so this reaches sh -c
            # grandchildren.
            os.killpg(process.pid, signal.SIGKILL)


async def _reap(process: asyncio.subprocess.Process) -> None:
    _kill(process)
    await process.wait()


async def _read_capped(
    stream: asyncio.StreamReader,
    process: asyncio.subprocess.Process,
    on_chunk: Callable[[bytes], bool] | None = None,
) -> bytes | None:
    # Past the cap: kill, but keep draining so the pipe reaches EOF and wait()
    # can complete.
    buffer = bytearray()
    while chunk := await stream.read(65536):
        if on_chunk is not None and not on_chunk(chunk):
            _kill(process)
        if buffer is None:
            continue
        buffer += chunk
        if len(buffer) > _MAX_OUTPUT:
            buffer = None
            _kill(process)
    return None if buffer is None else bytes(buffer)


async def _communicate(
    process: asyncio.subprocess.Process,
    on_stderr_chunk: Callable[[bytes], bool] | None = None,
) -> tuple[bytes, bytes, bool]:
    assert process.stdout is not None and process.stderr is not None
    stderr_rejected = False

    def inspect_stderr(chunk: bytes) -> bool:
        nonlocal stderr_rejected
        assert on_stderr_chunk is not None
        accepted = on_stderr_chunk(chunk)
        stderr_rejected = stderr_rejected or not accepted
        return accepted

    stdout, stderr = await asyncio.gather(
        _read_capped(process.stdout, process),
        _read_capped(
            process.stderr,
            process,
            inspect_stderr if on_stderr_chunk is not None else None,
        ),
    )
    await process.wait()
    if stdout is None or stderr is None:
        raise ValueError("output limit exceeded")
    return stdout, stderr, stderr_rejected


async def _run_whispercpp_command(
    *args: str,
    stdin_path: Path | None = None,
    env: dict[str, str] | None = None,
    on_stderr_chunk: Callable[[bytes], bool] | None = None,
) -> bytes | None:
    try:
        stdin = os.open(stdin_path, os.O_RDONLY) if stdin_path is not None else None
        try:
            process = await asyncio.create_subprocess_exec(
                *args,
                stdin=stdin,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                start_new_session=os.name != "nt",
            )
        finally:
            if stdin is not None:
                os.close(stdin)
    except OSError:
        logger.warning("command transcription failed", exc_info=True)
        return None
    try:
        stdout, stderr, stderr_rejected = await asyncio.wait_for(
            _communicate(process, on_stderr_chunk), _TIMEOUT
        )
    except (TimeoutError, ValueError) as exc:
        logger.warning("command transcription aborted (%s): %s", exc, args[0])
        await _reap(process)
        return None
    except asyncio.CancelledError:
        await _reap(process)
        raise
    if stderr_rejected:
        return None
    if process.returncode != 0:
        logger.warning(
            "command transcription failed (exit %s): %s",
            process.returncode,
            stderr.decode(errors="replace")[:200],
        )
        return None
    return stdout


async def _to_wav16k(input_path: Path, wav_path: Path) -> bool:
    # -t caps decoded PCM at 32 kB/s * _MAX_SECONDS regardless of input bitrate.
    return (
        await _run_whispercpp_command(
            "ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            "-y",
            "-t",
            str(_MAX_SECONDS),
            "-protocol_whitelist",
            "file",
            "-format_whitelist",
            _FFMPEG_FORMATS,
            "-i",
            str(input_path),
            "-ar",
            "16000",
            "-ac",
            "1",
            "-c:a",
            "pcm_s16le",
            str(wav_path),
        )
        is not None
    )


def _wav_duration_seconds(path: Path) -> float | None:
    try:
        with wave.open(str(path), "rb") as wav:
            return wav.getnframes() / wav.getframerate()
    except (wave.Error, OSError, EOFError, ZeroDivisionError):
        return None


def whispercpp_args(
    binary: str,
    model_path: str,
    wav_path: Path,
    language: str | None,
    duration_seconds: float | None,
    fast: bool,
    extra_args: Sequence[str],
    *,
    log_language: bool = False,
) -> list[str]:
    args = [
        binary,
        "-m",
        model_path,
        "-f",
        str(wav_path),
        "-nt",
    ]
    if not log_language:
        args.append("-np")
    args += ["-l", language or "auto"]
    if fast:
        args += ["-bs", "1", "-bo", "1"]
        # the encoder always processes a 30 s window (audio ctx 1500);
        # shrink it proportionally to the clip so short voice notes
        # skip decoding silence
        if duration_seconds is not None:
            ctx = min(1500, int(duration_seconds / 30 * 1500) + 128)
            if ctx < 1500:
                args += ["-ac", str(ctx)]
    # Language validation needs stderr detection logs; an explicit no-prints
    # extra flag would silently disable them.
    args += [
        arg
        for arg in extra_args
        if not log_language or arg not in {"-np", "--no-prints"}
    ]
    return args


class _LanguageGuard:
    # shortcut: whisper-cli exposes early detection only as a stderr log line;
    # upgrade if it grows a machine-readable language event.
    def __init__(self, allowed_languages: frozenset[str]) -> None:
        self.allowed_languages = allowed_languages
        self.detected: str | None = None
        self.tail = b""

    def __call__(self, chunk: bytes) -> bool:
        if self.detected is not None:
            return self.detected in self.allowed_languages
        data = self.tail + chunk
        self.tail = data[-128:]
        match = _DETECTED_LANGUAGE_RE.search(data)
        if match is None:
            return True
        self.detected = match[1].decode().casefold()
        if self.detected in self.allowed_languages:
            return True
        logger.info(
            "whisper.cpp language %s rejected by allowlist", self.detected
        )
        return False


async def transcribe_whispercpp(
    content: bytes,
    filename: str,
    binary: str,
    model_path: str,
    language: str | None,
    *,
    fast: bool = True,
    extra_args: Sequence[str] = (),
    allowed_languages: frozenset[str] = frozenset(),
) -> str | None:
    if not await _acquire_slot():
        return None
    try:
        with tempfile.TemporaryDirectory() as directory:
            input_path = Path(directory) / f"input{_suffix(filename)}"
            wav_path = Path(directory) / "audio.wav"
            input_path.write_bytes(content)
            if not await _to_wav16k(input_path, wav_path):
                return None
            validate_language = bool(allowed_languages) and (
                not language or language.casefold() == "auto"
            )
            guard = _LanguageGuard(allowed_languages) if validate_language else None
            stdout = await _run_whispercpp_command(
                *whispercpp_args(
                    binary,
                    model_path,
                    wav_path,
                    language,
                    _wav_duration_seconds(wav_path),
                    fast,
                    extra_args,
                    log_language=validate_language,
                ),
                on_stderr_chunk=guard,
            )
            if stdout is None:
                return None
            if guard is not None and guard.detected is None:
                logger.warning("whisper.cpp language detection was unavailable")
                return None
    except OSError:
        logger.warning("whisper.cpp transcription failed", exc_info=True)
        return None
    finally:
        _slots.release()
    text = " ".join(stdout.decode(errors="replace").split())
    return text or None


async def transcribe_command(
    content: bytes,
    filename: str,
    command: Sequence[str],
    language: str | None,
    cleanup: Sequence[str] = (),
) -> str | None:
    """Run ``command`` with 16 kHz WAV on stdin; ``cleanup`` runs after any failure
    (timeout, kill, non-zero exit) for work the process group kill cannot reach,
    e.g. a daemon-owned docker container."""
    if not command or not await _acquire_slot():
        return None
    stdout = None
    started = False
    try:
        with tempfile.TemporaryDirectory() as directory:
            input_path = Path(directory) / f"input{_suffix(filename)}"
            wav_path = Path(directory) / "audio.wav"
            input_path.write_bytes(content)
            if not await _to_wav16k(input_path, wav_path):
                return None
            env = dict(os.environ)
            env.pop("TRANSCRIPTION_LANGUAGE", None)
            if language:
                env["TRANSCRIPTION_LANGUAGE"] = language
            started = True
            stdout = await _run_whispercpp_command(
                *command,
                stdin_path=wav_path,
                env=env,
            )
            if stdout is None:
                return None
    except OSError:
        logger.warning("command transcription failed", exc_info=True)
        return None
    finally:
        try:
            if started and stdout is None and cleanup:
                # Shielded so cancellation (e.g. shutdown) still removes the
                # container.
                await asyncio.shield(_run_whispercpp_command(*cleanup))
        finally:
            _slots.release()
    text = " ".join(stdout.decode(errors="replace").split())
    if not text:
        logger.warning("command transcription produced no output")
        return None
    return text


def docker_transcription_command(image: str, memory: str, name: str) -> list[str]:
    # --pull never: only locally built images; --network none: no network;
    # no volume mounts — audio goes in via stdin only; no capabilities, no
    # privilege escalation, bounded process count; --env NAME copies the client's
    # TRANSCRIPTION_LANGUAGE only when set (unset for auto).
    return [
        "docker",
        "run",
        "--rm",
        "-i",
        "--pull",
        "never",
        "--network",
        "none",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--pids-limit",
        "64",
        "--env",
        "TRANSCRIPTION_LANGUAGE",
        "--memory",
        memory,
        "--name",
        name,
        image,
    ]


def docker_cleanup_command(name: str) -> list[str]:
    return ["docker", "rm", "-f", name]

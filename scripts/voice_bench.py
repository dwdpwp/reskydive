#!/usr/bin/env python3
"""Reproducible local voice-pipeline benchmark for Reskydive.

What it does
------------
* Synthesizes two fixed sentences with the Windows SAPI voice engine
  (``System.Speech``, no playback, no microphone, nothing recorded) into
  temporary WAV files: Chinese with Microsoft Huihui Desktop, English with
  Microsoft Zira Desktop.  Only ``SetOutputToWaveFile`` is used.
* Resamples the WAVs to 16 kHz mono PCM16 (Kaiser-windowed sinc interpolator,
  numpy only; the source WAV is never modified).
* Imports the *real* ``backend/app/audio.py`` classes unchanged and times
  them: ``SileroVad`` (``silero_vad.onnx``), ``VadSegmenter`` and
  ``LocalRecognizer`` (sherpa-onnx SenseVoice-Small int8).  Load time, VAD
  windows, utterance segmentation and recognition are measured several times;
  RTF = elapsed seconds / audio duration.

Safety / reproducibility
------------------------
* Read-only for the repository and the user's Reskydive profile: every
  artifact lives in a temporary directory (``--keep-wav`` keeps it), no
  config/secrets are read and no network request is made.
* ``RESKYDIVE_DATA_DIR`` is pointed at the temporary directory *before*
  ``app.audio`` is imported, so the backend's data-directory writability
  probe cannot create or touch the real profile.  Model discovery below is
  done read-only by this script and follows the backend order: CLI flag ->
  environment -> data directory -> bundled resources -> cwd -> (last resort)
  the local-machine reference path documented in ``docs/VOICE_BENCHMARK.md``.
  The local fallback is always reported as a notice; ``--no-local-fallback``
  disables it.
* ``--json`` prints the raw result; ``--json-out PATH`` writes it as JSON.
  Without ``--json`` a Markdown report is printed to stdout.

Examples
--------
    backend/.venv/Scripts/python.exe scripts/voice_bench.py --synthetic-sapi
    backend/.venv/Scripts/python.exe scripts/voice_bench.py --synthetic-sapi \\
        --sensevoice-dir D:/MiniSkydive-Windows/models/sensevoice \\
        --repeats 3 --json-out .e2e-tmp/voice-bench.json
    backend/.venv/Scripts/python.exe scripts/voice_bench.py --wav sample.wav --wav-lang zh

Exit codes: 0 = every requested sample was measured; 2 = blocked by missing
models / SAPI / a sample failure (the report still contains the details).
"""

from __future__ import annotations

import argparse
import base64
import importlib.metadata
import json
import os
import platform
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import unicodedata
import wave
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "backend"
LOCAL_MACHINE_SENSEVOICE_DIR = Path("D:/MiniSkydive-Windows/models/sensevoice")
DEFAULT_ZH_VOICE = "Microsoft Huihui Desktop"
DEFAULT_EN_VOICE = "Microsoft Zira Desktop"
VAD_FILE_NAME = "silero_vad.onnx"
WAV_EXTENSIONS = (".wav", ".wave")

# Built-in benchmark sentences (kept identical to docs/VOICE_BENCHMARK.md so
# numbers can be compared across runs).  "auto" means language="" (auto).
SAPI_SAMPLES = (
    {
        "id": "zh",
        "lang": "zh",
        "label": "中文",
        "text": "帮我把桌面上的会议纪要整理成三条要点",
        "voice_default": DEFAULT_ZH_VOICE,
    },
    {
        "id": "en",
        "lang": "auto",
        "label": "英文",
        "text": "Hello, please open the notepad application and type hello world.",
        "voice_default": DEFAULT_EN_VOICE,
    },
)


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------


def _iso_now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _slug(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "-", value).strip("-.")
    return cleaned[:40] or "audio"


def _median(values: list[float]) -> float:
    return float(statistics.median(values)) if values else 0.0


def _md_cell(value: Any) -> str:
    text = str(value).replace("\r\n", "\n").replace("\r", "\n").replace("|", "\\|")
    return text.replace("\n", "<br>")


def _normalize_text(text: str) -> str:
    """Compare texts case-insensitively, ignoring punctuation and whitespace."""
    normalized = unicodedata.normalize("NFKC", text or "").lower()
    kept = []
    for ch in normalized:
        category = unicodedata.category(ch)
        if category[0] in ("P", "Z") or category in ("Cc", "Cf"):
            continue
        kept.append(ch)
    return "".join(kept)


def _fmt(value: float, digits: int = 3) -> str:
    return f"{value:.{digits}f}"


def _format_series(values: list[float]) -> str:
    return " / ".join(_fmt(v) for v in values)


# ---------------------------------------------------------------------------
# Environment information
# ---------------------------------------------------------------------------


def _cpu_name() -> str:
    if os.name == "nt":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0",
            ) as key:
                value = winreg.QueryValueEx(key, "ProcessorNameString")[0]
                if value:
                    return str(value).strip()
        except Exception:  # noqa: BLE001
            pass
    return platform.processor() or platform.machine() or ""


def _total_ram_gb() -> float | None:
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", wintypes.DWORD),
                    ("dwMemoryLoad", wintypes.DWORD),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            status = _MemoryStatusEx()
            status.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return round(status.ullTotalPhys / (1024**3), 1)
            return None
        page_size = os.sysconf("SC_PAGE_SIZE")
        pages = os.sysconf("SC_PHYS_PAGES")
        return round(page_size * pages / (1024**3), 1)
    except Exception:  # noqa: BLE001
        return None


def _package_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None
    except Exception:  # noqa: BLE001
        return None


def _environment_info() -> dict[str, Any]:
    return {
        "timestamp": _iso_now(),
        "os": platform.platform(),
        "system": platform.system(),
        "release": platform.release(),
        "version": platform.version(),
        "machine": platform.machine(),
        "cpu": _cpu_name(),
        "logical_cpus": os.cpu_count(),
        "ram_gb": _total_ram_gb(),
        "python": platform.python_version(),
        "python_implementation": platform.python_implementation(),
        "python_executable": sys.executable,
        "packages": {
            "numpy": _package_version("numpy"),
            "onnxruntime": _package_version("onnxruntime"),
            "sherpa-onnx": _package_version("sherpa-onnx"),
        },
    }


# ---------------------------------------------------------------------------
# WAV I/O and resampling
# ---------------------------------------------------------------------------


def read_wav(path: Path) -> tuple[np.ndarray, int, dict[str, Any]]:
    """Read a PCM WAV file into mono float32 samples plus format metadata."""
    with wave.open(str(path), "rb") as wav:
        channels = wav.getnchannels()
        width = wav.getsampwidth()
        rate = wav.getframerate()
        frames = wav.getnframes()
        raw = wav.readframes(frames)
    if channels < 1:
        raise ValueError(f"WAV 声道数无效：{channels}")
    if width == 2:
        data = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    elif width == 1:
        data = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    elif width == 4:
        data = np.frombuffer(raw, dtype="<i4").astype(np.float32) / 2147483648.0
    else:
        raise ValueError(f"不支持的 WAV 位深：{width * 8} bit（仅支持 8/16/32-bit PCM）")
    if channels > 1:
        frame_count = data.size // channels
        data = data[: frame_count * channels].reshape(frame_count, channels).mean(axis=1)
    info = {
        "path": str(path),
        "sample_rate": int(rate),
        "channels": int(channels),
        "bits": int(width * 8),
        "frames": int(frames),
        "duration_s": float(frames) / float(rate) if rate else 0.0,
        "bytes": path.stat().st_size if path.is_file() else 0,
    }
    return data.astype(np.float32), int(rate), info


def resample_audio(
    samples: np.ndarray,
    src_rate: int,
    dst_rate: int,
    *,
    half_taps: int = 24,
    beta: float = 8.0,
) -> np.ndarray:
    """Resample mono audio with a Kaiser-windowed sinc interpolator.

    This is a clean band-limited resampler implemented with numpy alone
    (the backend requirements do not include scipy/soundfile).  Output length
    is ``round(len * dst_rate / src_rate)``; edge taps are normalized so the
    gain stays flat and silence stays silent.
    """
    source = np.asarray(samples, dtype=np.float64).reshape(-1)
    if src_rate <= 0 or dst_rate <= 0:
        raise ValueError("采样率必须为正数")
    if source.size == 0 or int(src_rate) == int(dst_rate):
        return source.astype(np.float32)
    out_len = int(round(source.size * float(dst_rate) / float(src_rate)))
    if out_len <= 0:
        return np.zeros(0, dtype=np.float32)
    cutoff = min(1.0, float(dst_rate) / float(src_rate))
    offsets = np.arange(-half_taps + 1, half_taps + 1, dtype=np.int64)
    i0_beta = float(np.i0(beta))
    result = np.empty(out_len, dtype=np.float64)
    step = float(src_rate) / float(dst_rate)
    chunk = 8192
    for start in range(0, out_len, chunk):
        stop = min(out_len, start + chunk)
        positions = np.arange(start, stop, dtype=np.float64) * step
        base = np.floor(positions).astype(np.int64)
        frac = positions - base
        distance = offsets[None, :] - frac[:, None]
        window = np.i0(beta * np.sqrt(np.clip(1.0 - (distance / half_taps) ** 2, 0.0, 1.0))) / i0_beta
        weights = cutoff * np.sinc(cutoff * distance) * window
        index = base[:, None] + offsets[None, :]
        valid = (index >= 0) & (index < source.size)
        weights = np.where(valid, weights, 0.0)
        values = source[np.clip(index, 0, source.size - 1)] * weights
        norm = weights.sum(axis=1)
        safe = np.where(np.abs(norm) > 1e-12, norm, 1.0)
        result[start:stop] = np.where(np.abs(norm) > 1e-12, values.sum(axis=1) / safe, 0.0)
    return result.astype(np.float32)


# ---------------------------------------------------------------------------
# Windows SAPI (System.Speech) synthesis — never plays / records anything
# ---------------------------------------------------------------------------


def _find_powershell() -> str | None:
    if os.name != "nt":
        return None
    return shutil.which("powershell.exe") or shutil.which("powershell")


def _decode_process_output(data: bytes) -> str:
    for encoding in ("utf-8", "mbcs", "cp936", "latin-1"):
        try:
            return data.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", errors="replace")


def _run_powershell(powershell: str, script: str, timeout: float = 120.0) -> subprocess.CompletedProcess:
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return subprocess.run(
        [powershell, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def list_sapi_voices(powershell: str) -> tuple[list[dict[str, Any]], str | None]:
    script = (
        "$ErrorActionPreference = 'Stop'\n"
        "$ProgressPreference = 'SilentlyContinue'\n"
        "Add-Type -AssemblyName System.Speech\n"
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer\n"
        "try {\n"
        "  $s.GetInstalledVoices() | ForEach-Object {\n"
        "    '{0}|{1}|{2}' -f $_.VoiceInfo.Name, $_.VoiceInfo.Culture.Name, $_.Enabled\n"
        "  }\n"
        "} catch {\n"
        "  [Console]::Error.WriteLine('SAPI_ERROR: ' + $_.Exception.Message)\n"
        "  exit 4\n"
        "} finally { $s.Dispose() }\n"
    )
    try:
        completed = _run_powershell(powershell, script, timeout=60.0)
    except Exception as exc:  # noqa: BLE001
        return [], f"无法运行 Windows PowerShell / System.Speech：{type(exc).__name__}: {exc}"
    if completed.returncode != 0:
        error = _decode_process_output(completed.stderr).strip() or _decode_process_output(completed.stdout).strip()
        return [], f"System.Speech 不可用：{error[:400] or f'退出码 {completed.returncode}'}"
    voices: list[dict[str, Any]] = []
    for line in _decode_process_output(completed.stdout).splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split("|")
        if len(parts) < 3:
            continue
        voices.append({"name": parts[0], "culture": parts[1], "enabled": parts[2].lower() in ("true", "1")})
    return voices, None


def synthesize_sapi(
    powershell: str,
    voice: str,
    text: str,
    out_path: Path,
    timeout: float = 120.0,
) -> dict[str, Any]:
    """Synthesize ``text`` to ``out_path`` with a System.Speech voice."""
    ps_voice = voice.replace("'", "''")
    ps_text = text.replace("'", "''")
    ps_out = str(out_path).replace("'", "''")
    script = (
        "$ErrorActionPreference = 'Stop'\n"
        "$ProgressPreference = 'SilentlyContinue'\n"
        "Add-Type -AssemblyName System.Speech\n"
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer\n"
        "try {\n"
        f"  $found = $s.GetInstalledVoices() | Where-Object {{ $_.VoiceInfo.Name -eq '{ps_voice}' -and $_.Enabled }}\n"
        f"  if (-not $found) {{ [Console]::Error.WriteLine('VOICE_NOT_FOUND:{ps_voice}'); exit 3 }}\n"
        f"  $s.SelectVoice('{ps_voice}')\n"
        f"  $s.SetOutputToWaveFile('{ps_out}')\n"
        f"  $s.Speak('{ps_text}')\n"
        "  $s.SetOutputToNull()\n"
        "} catch {\n"
        "  [Console]::Error.WriteLine('SAPI_ERROR: ' + $_.Exception.Message)\n"
        "  exit 4\n"
        "} finally { $s.Dispose() }\n"
    )
    started = time.perf_counter()
    try:
        completed = _run_powershell(powershell, script, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"ok": False, "seconds": time.perf_counter() - started, "error": "SAPI 合成超时"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "seconds": time.perf_counter() - started, "error": f"{type(exc).__name__}: {exc}"}
    seconds = time.perf_counter() - started
    error_text = _decode_process_output(completed.stderr).strip()
    if completed.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0:
        return {"ok": True, "seconds": seconds, "error": None}
    if "VOICE_NOT_FOUND" in error_text:
        return {"ok": False, "seconds": seconds, "error": f"本机未安装或未启用语音：{voice}"}
    if "current security setting" in error_text or "当前安全设置" in error_text:
        return {
            "ok": False,
            "seconds": seconds,
            "error": (
                "System.Speech 无法选择语音（当前安全设置/完整性级别不允许，通常是低完整性进程 Low Integrity）。"
                "请从普通（Medium Integrity）终端或使用普通权限的 Python 运行本脚本；"
                f"原始错误：{error_text[:240]}"
            ),
        }
    detail = error_text or _decode_process_output(completed.stdout).strip()
    if not detail:
        detail = f"退出码 {completed.returncode}"
    return {"ok": False, "seconds": seconds, "error": detail[:500]}


# ---------------------------------------------------------------------------
# Read-only model discovery (mirrors backend/app/audio.py search order)
# ---------------------------------------------------------------------------


def _read_app_data_dirs(original_data_dir_env: str | None) -> list[Path]:
    """Candidate app data directories in the backend's writability order.

    Nothing is created or probed for writability here: existing directories
    are simply checked for model files, so the benchmark never writes to the
    user's Reskydive profile.
    """
    dirs: list[Path] = []
    if original_data_dir_env:
        dirs.append(Path(original_data_dir_env).expanduser())
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        dirs.append(Path(base) / "Reskydive")
        dirs.append(BACKEND_DIR.parent / "backend" / ".data")
    else:
        dirs.append(Path.home() / ".local" / "share" / "reskydive")
        dirs.append(BACKEND_DIR / ".data")
    temp_base = os.environ.get("TEMP") or os.environ.get("TMP") or tempfile.gettempdir()
    dirs.append(Path(temp_base) / "reskydive-data")
    unique: list[Path] = []
    seen: set[str] = set()
    for directory in dirs:
        key = os.path.normcase(os.path.abspath(str(directory)))
        if key in seen:
            continue
        seen.add(key)
        unique.append(directory)
    return unique


def _bundled_resources_dirs() -> list[Path]:
    dirs: list[Path] = []
    env_res = os.environ.get("RESKYDIVE_RESOURCES_DIR", "").strip()
    if env_res:
        dirs.append(Path(env_res).expanduser())
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        dirs.append(Path(meipass) / "resources")
    dirs.append(BACKEND_DIR / "resources")
    dirs.append(Path.cwd() / "resources")
    dirs.append(Path.cwd())
    unique: list[Path] = []
    seen: set[str] = set()
    for directory in dirs:
        key = os.path.normcase(os.path.abspath(str(directory)))
        if key in seen:
            continue
        seen.add(key)
        unique.append(directory)
    return unique


def _has_files(directory: Path, names: tuple[str, ...]) -> bool:
    try:
        return all((directory / name).is_file() for name in names)
    except OSError:
        return False


def _pick_existing(candidates: list[tuple[Path, str]], predicate) -> tuple[Path | None, str | None]:
    seen: set[str] = set()
    for path, source in candidates:
        if not path:
            continue
        key = os.path.normcase(os.path.abspath(str(path)))
        if key in seen:
            continue
        seen.add(key)
        try:
            if predicate(path):
                return path, source
        except OSError:
            continue
    return None, None


def resolve_sensevoice_dir(
    files: tuple[str, ...],
    explicit: Path | None,
    app_data_dirs: list[Path],
    allow_local_fallback: bool,
) -> dict[str, Any]:
    candidates: list[tuple[Path, str]] = []
    if explicit is not None:
        candidates.append((explicit.expanduser(), "参数 --sensevoice-dir"))
    else:
        for env_name in ("RESKYDIVE_SENSEVOICE_DIR", "RESKYDIVE_MODEL_DIR"):
            raw = os.environ.get(env_name, "").strip()
            if raw:
                base = Path(raw).expanduser()
                candidates.extend(
                    [
                        (base, f"环境变量 {env_name}"),
                        (base / "sensevoice", f"环境变量 {env_name}"),
                        (base / "SenseVoiceSmall", f"环境变量 {env_name}"),
                    ]
                )
        for data_dir in app_data_dirs:
            candidates.extend(
                [
                    (data_dir / "models" / "sensevoice", f"数据目录 {data_dir}"),
                    (data_dir / "models" / "SenseVoiceSmall", f"数据目录 {data_dir}"),
                    (data_dir / "sensevoice", f"数据目录 {data_dir}"),
                ]
            )
        for resources in _bundled_resources_dirs():
            candidates.extend(
                [
                    (resources / "models" / "sensevoice", f"内置资源 {resources}"),
                    (resources / "models" / "SenseVoiceSmall", f"内置资源 {resources}"),
                ]
            )
        cwd = Path.cwd()
        candidates.extend(
            [
                (cwd / "models" / "sensevoice", "当前目录"),
                (cwd / "sensevoice", "当前目录"),
                (cwd / "models" / "SenseVoiceSmall", "当前目录"),
                (BACKEND_DIR / "models" / "sensevoice", "backend/models"),
            ]
        )
    found, source = _pick_existing(candidates, lambda p: _has_files(p, files))
    if found is None and explicit is None and allow_local_fallback:
        fallback = LOCAL_MACHINE_SENSEVOICE_DIR
        if _has_files(fallback, files):
            found, source = fallback, "本机参考路径（回退）"
            return {
                "path": str(found),
                "source": source,
                "fallback": True,
                "exists": True,
                "complete": True,
                "missing": [],
                "candidates_checked": [str(p) for p, _ in candidates] + [str(fallback)],
            }
    checked = [str(p) for p, _ in candidates] + ([str(LOCAL_MACHINE_SENSEVOICE_DIR)] if explicit is None and allow_local_fallback else [])
    if found is None:
        missing = [name for name in files if not (candidates[0][0] / name).is_file()] if candidates else list(files)
        target = candidates[0][0] if candidates else (explicit or LOCAL_MACHINE_SENSEVOICE_DIR)
        return {
            "path": str(target),
            "source": "未找到",
            "fallback": False,
            "exists": target.is_dir(),
            "complete": False,
            "missing": missing,
            "candidates_checked": checked,
        }
    return {
        "path": str(found),
        "source": source,
        "fallback": False,
        "exists": True,
        "complete": True,
        "missing": [],
        "candidates_checked": checked,
    }


def resolve_vad_path(
    explicit: Path | None,
    app_data_dirs: list[Path],
) -> dict[str, Any]:
    candidates: list[tuple[Path, str]] = []
    if explicit is not None:
        target = explicit.expanduser()
        if target.is_dir() or target.suffix.lower() != ".onnx":
            # A directory (or a bare name) may hold silero_vad.onnx.
            candidates.append((target / VAD_FILE_NAME, "参数 --vad"))
        candidates.append((target, "参数 --vad"))
    else:
        for env_name in ("RESKYDIVE_VAD_PATH", "RESKYDIVE_SILERO_PATH"):
            raw = os.environ.get(env_name, "").strip()
            if raw:
                base = Path(raw).expanduser()
                candidates.append((base if base.suffix.lower() == ".onnx" else base / VAD_FILE_NAME, f"环境变量 {env_name}"))
                if base.is_dir():
                    candidates.append((base / VAD_FILE_NAME, f"环境变量 {env_name}"))
                candidates.append((base / "models" / VAD_FILE_NAME, f"环境变量 {env_name}"))
        for resources in _bundled_resources_dirs():
            candidates.extend(
                [
                    (resources / "models" / VAD_FILE_NAME, f"内置资源 {resources}"),
                    (resources / "resources" / "models" / VAD_FILE_NAME, f"内置资源 {resources}"),
                    (resources / VAD_FILE_NAME, f"内置资源 {resources}"),
                ]
            )
        cwd = Path.cwd()
        for root, label in ((cwd, "当前目录"), *((d, f"数据目录 {d}") for d in app_data_dirs)):
            candidates.extend(
                [
                    (root / "models" / VAD_FILE_NAME, label),
                    (root / "resources" / "models" / VAD_FILE_NAME, label),
                    (root / VAD_FILE_NAME, label),
                ]
            )
    found, source = _pick_existing(candidates, lambda p: p.is_file())
    return {
        "path": str(found) if found is not None else str(candidates[0][0] if candidates else BACKEND_DIR / "resources" / "models" / VAD_FILE_NAME),
        "source": source or "未找到",
        "found": found is not None,
        "candidates_checked": [str(p) for p, _ in candidates],
    }


# ---------------------------------------------------------------------------
# Measurements
# ---------------------------------------------------------------------------


def segment_utterances(audio_mod: Any, pcm16: bytes, flags: list[bool]) -> dict[str, Any]:
    window_bytes = int(audio_mod.VAD_WINDOW_SAMPLES) * 2
    segmenter = audio_mod.VadSegmenter()
    counts = {"begin": 0, "frame": 0, "partial": 0, "end": 0}
    utterances: list[dict[str, Any]] = []
    current = bytearray()
    for index, is_speech in enumerate(flags):
        start = index * window_bytes
        window = pcm16[start : start + window_bytes]
        if len(window) < window_bytes:
            break
        for action in segmenter.push(window, bool(is_speech)):
            if action.kind in counts:
                counts[action.kind] += 1
            if action.kind == "begin":
                current = bytearray(action.audio)
            elif action.kind == "frame":
                current.extend(action.audio)
            elif action.kind == "end":
                utterances.append(
                    {
                        "utt_id": int(action.utt_id),
                        "closed": True,
                        "pcm16": bytes(action.audio),
                    }
                )
                current = bytearray()
    unterminated = bool(segmenter.active)
    if unterminated and current:
        utterances.append(
            {
                "utt_id": int(segmenter.current_utterance_id or 0),
                "closed": False,
                "pcm16": bytes(current),
            }
        )
    return {
        "window_bytes": window_bytes,
        "windows_fed": min(len(flags), len(pcm16) // window_bytes if window_bytes else 0),
        "counts": counts,
        "utterances": utterances,
        "unterminated_tail": unterminated,
    }


def measure_recognizer(
    audio_mod: Any,
    model_dir: Path,
    language: str,
    num_threads: int,
) -> tuple[Any, float]:
    normalized = "" if language in ("", "auto", None) else language
    recognizer = audio_mod.LocalRecognizer(model_dir, language=normalized, num_threads=num_threads)
    started = time.perf_counter()
    recognizer.load()
    return recognizer, time.perf_counter() - started


def run_clip_recognition(recognizer: Any, pcm16: bytes, repeats: int) -> tuple[list[float], list[str]]:
    seconds: list[float] = []
    texts: list[str] = []
    for _ in range(repeats):
        started = time.perf_counter()
        text = recognizer.final(pcm16)
        seconds.append(time.perf_counter() - started)
        texts.append(str(text))
    return seconds, texts


def _build_sapi_sample(spec: dict[str, Any], voice: str, lang: str, text: str) -> dict[str, Any]:
    return {
        "id": spec.get("id") or _slug(Path(spec["wav"]).stem),
        "kind": "sapi",
        "label": spec.get("label") or "",
        "voice": voice,
        "language": lang,
        "text": text,
        "expected_text": text,
    }


def build_samples(args: argparse.Namespace) -> list[dict[str, Any]]:
    samples: list[dict[str, Any]] = []
    if args.synthetic_sapi:
        for spec in SAPI_SAMPLES:
            voice = args.zh_voice if spec["id"] == "zh" else args.en_voice
            samples.append(_build_sapi_sample(spec, voice, spec["lang"], spec["text"]))
    for index, raw_path in enumerate(args.wav, start=1):
        path = Path(raw_path).expanduser()
        samples.append(
            {
                "id": f"wav-{index}-{_slug(path.stem)}",
                "kind": "wav",
                "label": "",
                "voice": None,
                "language": args.wav_lang,
                "text": None,
                "expected_text": None,
                "wav": str(path),
            }
        )
    return samples


def _sample_section(result: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    sample_id = result["id"]
    label = result.get("label") or ""
    language = result.get("language") or "auto"
    title = f"## 样本 {sample_id}"
    if label:
        title += f"（{label}"
        if result.get("voice"):
            title += f"，{result['voice']}"
        title += f"，language={language}）"
    lines.append(title)
    lines.append("")
    if result.get("text"):
        lines.append(f"- 合成原文：{result['text']}")
    if result.get("voice"):
        synthesis = result.get("synthesis") or {}
        if synthesis.get("ok"):
            lines.append(f"- SAPI 合成：成功（子进程耗时 {_fmt(synthesis['seconds'])} s，仅写 WAV，未播放/未录音）")
        else:
            lines.append(f"- SAPI 合成：失败（{synthesis.get('error') or '未知错误'}）")
    if result.get("error") and not result.get("ok"):
        lines.append(f"- 阻断原因：{result['error']}")
        lines.append("")
        return lines
    source_wav = result.get("source_wav")
    if source_wav:
        lines.append(
            f"- 源 WAV：{source_wav['sample_rate']} Hz，{source_wav['channels']} 声道，"
            f"{source_wav['bits']}-bit，{_fmt(source_wav['duration_s'])} s"
        )
    audio_info = result.get("audio") or {}
    lines.append(
        f"- 16 kHz PCM：{_fmt(audio_info.get('duration_s', 0.0))} s，"
        f"{audio_info.get('samples', 0)} samples（重采样：{audio_info.get('resampler', '')}）"
    )
    lines.append("")
    lines.append("| 指标 | 结果 |")
    lines.append("| --- | --- |")
    vad = result.get("vad") or {}
    if vad.get("ok"):
        lines.append(f"| Silero VAD 加载 | {_fmt(vad['load_s'])} s |")
        lines.append(
            f"| VAD 分帧推理（{len(vad['runs_s'])} 次） | {_format_series(vad['runs_s'])} s"
            f"；中位 {_fmt(vad['median_s'])} s（RTF {_fmt(vad['median_rtf'], 4)}） |"
        )
        lines.append(
            f"| VAD 语音窗口 | {vad['speech_windows']} / {vad['windows']}（{vad['speech_ratio'] * 100:.1f}%）"
            f"，窗口 {vad['window_ms']:.0f} ms |"
        )
    elif vad.get("error"):
        lines.append(f"| Silero VAD | 失败：{vad['error']} |")
    segmenter = result.get("segmenter") or {}
    if segmenter and not segmenter.get("error"):
        counts = segmenter.get("counts") or {}
        utterances = segmenter.get("utterances") or []
        closed = sum(1 for u in utterances if u.get("closed"))
        pending = len(utterances) - closed
        lines.append(
            f"| VadSegmenter | begin={counts.get('begin', 0)}，frame={counts.get('frame', 0)}，"
            f"partial={counts.get('partial', 0)}，end={counts.get('end', 0)}；"
            f"语音段 {len(utterances)}（闭合 {closed}，结尾未闭合 {pending}） |"
        )
        for utterance in utterances:
            status = "已闭合" if utterance.get("closed") else "结尾未闭合，按已有音频识别"
            text = (utterance.get("text") or "").replace("\n", " ")
            lines.append(
                f"| 语音段 #{utterance.get('utt_id')}（{status}） | "
                f"{_fmt(utterance.get('duration_s', 0.0))} s，识别 {_fmt(utterance.get('seconds', 0.0))} s"
                f"（RTF {_fmt(utterance.get('rtf', 0.0))}）：「{_md_cell(text)}」 |"
            )
    elif segmenter.get("error"):
        lines.append(f"| VadSegmenter | 失败：{segmenter['error']} |")
    asr = result.get("asr") or {}
    if asr.get("ok"):
        if asr.get("load_cached"):
            load_text = f"复用此前已加载的识别器（language={asr.get('language') or 'auto'}）"
        else:
            load_text = f"{_fmt(asr['load_s'])} s（language={asr.get('language') or 'auto'}）"
        lines.append(f"| SenseVoice 加载 | {load_text} |")
        lines.append(
            f"| 整段识别（{len(asr['runs_s'])} 次） | {_format_series(asr['runs_s'])} s"
            f"；中位 {_fmt(asr['median_s'])} s（RTF {_fmt(asr['median_rtf'])}，约 {_fmt(asr['speedup'], 1)}× 实时） |"
        )
        lines.append(f"| 识别文本（各次） | {'；'.join('「' + _md_cell(t) + '」' for t in asr['texts'])} |")
        lines.append(f"| 多次识别一致 | {'是' if asr['consistent'] else '否'} |")
        if result.get("expected_text") is not None:
            lines.append(
                f"| 与原文一致（忽略标点/空白/大小写） | {'是' if asr.get('matches_expected') else '否'}"
                f"（原文：「{_md_cell(result['expected_text'])}」） |"
            )
    elif asr.get("error"):
        lines.append(f"| SenseVoice 识别 | 失败：{asr['error']} |")
    lines.append("")
    return lines


def _environment_section(env: dict[str, Any], version: str | None) -> list[str]:
    packages = env.get("packages") or {}
    package_text = " / ".join(
        f"{name} {packages.get(name) or '未安装'}" for name in ("numpy", "onnxruntime", "sherpa-onnx")
    )
    lines = [
        "## 环境",
        "",
        "| 项目 | 值 |",
        "| --- | --- |",
        f"| 时间 | {env.get('timestamp')} |",
        f"| Reskydive 版本 | {version or '未知'} |",
        f"| 操作系统 | {_md_cell(env.get('os'))} |",
        f"| CPU | {_md_cell(env.get('cpu'))} |",
        f"| 逻辑核心 | {env.get('logical_cpus')} |",
        f"| 内存 | {env.get('ram_gb')} GB |" if env.get("ram_gb") is not None else "| 内存 | 未知 |",
        f"| Python | {env.get('python')}（{env.get('python_implementation')}） |",
        f"| 依赖 | {package_text} |",
        "",
    ]
    return lines


def _models_section(models: dict[str, Any]) -> list[str]:
    lines = ["## 模型", "", "| 模型 | 路径 | 来源 | 大小 |", "| --- | --- | --- | --- |"]
    vad = models.get("vad") or {}
    vad_size = vad.get("bytes")
    lines.append(
        f"| Silero VAD | `{vad.get('path')}` | {vad.get('source')} | "
        f"{(str(round(vad_size / 1024)) + ' KiB') if isinstance(vad_size, (int, float)) else '未知'} |"
    )
    sense = models.get("sensevoice") or {}
    orientation = "，".join(f"{name} {size / (1024 * 1024):.1f} MiB" for name, size in (sense.get("files") or {}).items())
    lines.append(
        f"| SenseVoice-Small int8 | `{sense.get('path')}` | {sense.get('source')} | {orientation or '未知'} |"
    )
    lines.append("")
    return lines


def _sapi_section(sapi: dict[str, Any]) -> list[str]:
    if not sapi.get("checked"):
        return []
    lines = ["## Windows SAPI（System.Speech）检查", ""]
    if sapi.get("available"):
        lines.append(f"- 可用：是（{sapi.get('powershell')}）")
        voices = sapi.get("voices") or []
        lines.append("- 已安装语音：" + "；".join(
            f"{v['name']}（{v['culture']}，{'启用' if v.get('enabled') else '禁用'}）" for v in voices
        ) if voices else "- 已安装语音：未列出")
    else:
        lines.append(f"- 可用：否（{sapi.get('error') or '未找到 Windows PowerShell'}）")
    lines.append("")
    return lines


def format_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# Reskydive 本地语音基准实测",
        "",
        f"- 生成时间：{report['environment']['timestamp']}",
        f"- 状态：{report['status']}",
        f"- Reskydive 版本：{report.get('reskydive_version') or '未知'}",
        "- 说明：合成语音仅用于基准；未使用麦克风、未播放、未调用云 API、未写入用户数据目录。",
        "",
    ]
    notes = report.get("notes") or []
    if notes:
        lines.append("## 提示")
        lines.append("")
        lines.extend(f"- {note}" for note in notes)
        lines.append("")
    blockers = report.get("blockers") or []
    if blockers:
        lines.append("## 阻断")
        lines.append("")
        lines.extend(f"- {item}" for item in blockers)
        lines.append("")
    lines.extend(_environment_section(report["environment"], report.get("reskydive_version")))
    lines.extend(_models_section(report.get("models") or {}))
    lines.extend(_sapi_section(report.get("sapi") or {}))
    for sample in report.get("samples") or []:
        lines.extend(_sample_section(sample))
    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Reskydive 可复现本地语音基准：SAPI 合成 -> 16 kHz -> 真实 Silero VAD / "
            "VadSegmenter / SenseVoice 识别（只读临时目录，不写用户数据目录）。"
        )
    )
    parser.add_argument("--sensevoice-dir", help="SenseVoice 模型目录（含 model.int8.onnx、tokens.txt）；默认按环境变量/数据目录/内置资源查找")
    parser.add_argument("--vad", help="silero_vad.onnx 路径或其所在目录；默认按环境变量/内置资源/数据目录查找")
    parser.add_argument("--synthetic-sapi", action="store_true", help="用 Windows SAPI（System.Speech）合成中文/英文测试语音到临时 WAV（不播放不录音）")
    parser.add_argument("--wav", action="append", default=[], metavar="PATH", help="额外测试已有 WAV 文件（可重复；与 --synthetic-sapi 可同时使用）")
    parser.add_argument("--wav-lang", default="auto", choices=("auto", "zh", "en", "ja", "ko", "yue"), help="--wav 音频使用的识别语言（默认 auto）")
    parser.add_argument("--zh-voice", default=DEFAULT_ZH_VOICE, help=f"中文 SAPI 语音名（默认 {DEFAULT_ZH_VOICE}）")
    parser.add_argument("--en-voice", default=DEFAULT_EN_VOICE, help=f"英文 SAPI 语音名（默认 {DEFAULT_EN_VOICE}）")
    parser.add_argument("--repeats", type=int, default=3, help="VAD / 整段识别重复次数（默认 3）")
    parser.add_argument("--threads", type=int, default=2, help="SenseVoice num_threads（默认 2，与 LocalRecognizer 默认一致）")
    parser.add_argument("--keep-wav", action="store_true", help="保留临时目录（WAV 与日志），结束时打印路径")
    parser.add_argument("--json", action="store_true", help="stdout 输出 JSON 而不是 Markdown 表格")
    parser.add_argument("--json-out", metavar="PATH", help="把完整结果写入 JSON 文件")
    parser.add_argument("--no-local-fallback", action="store_true", help="禁止回退到本机参考路径 D:/MiniSkydive-Windows/models/sensevoice")
    args = parser.parse_args(argv)
    if not args.synthetic_sapi and not args.wav:
        parser.error("至少指定 --synthetic-sapi 或一个 --wav 文件（可以同时使用）")
    if args.repeats < 1 or args.repeats > 20:
        parser.error("--repeats 必须在 1..20 之间")
    if args.threads < 1 or args.threads > 32:
        parser.error("--threads 必须在 1..32 之间")
    return args


def _file_size(path: Path) -> int | None:
    try:
        return path.stat().st_size if path.is_file() else None
    except OSError:
        return None


def _force_utf8_stdio() -> None:
    """Make redirected Markdown/JSON output UTF-8 on Windows code pages."""
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure):
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass


def main(argv: list[str] | None = None) -> int:
    _force_utf8_stdio()
    args = parse_args(argv)
    keep_wav = bool(args.keep_wav)
    temp_dir = Path(tempfile.mkdtemp(prefix="reskydive-voice-bench-"))
    original_data_dir_env = os.environ.get("RESKYDIVE_DATA_DIR")
    app_data_dirs = _read_app_data_dirs(original_data_dir_env)

    # Keep every backend probe inside the temporary directory, before importing.
    os.environ["RESKYDIVE_DATA_DIR"] = str(temp_dir / "app-data")
    if str(BACKEND_DIR) not in sys.path:
        sys.path.insert(0, str(BACKEND_DIR))

    notes: list[str] = []
    blockers: list[str] = []
    report: dict[str, Any] = {
        "schema": "reskydive.voice_bench.v1",
        "status": "blocked",
        "reskydive_version": None,
        "environment": _environment_info(),
        "models": {},
        "sapi": {"checked": bool(args.synthetic_sapi), "available": False, "powershell": None, "voices": [], "error": None},
        "samples": [],
        "notes": notes,
        "blockers": blockers,
        "temp_dir": str(temp_dir),
        "temp_dir_kept": keep_wav,
    }
    exit_code = 0
    try:
        try:
            import app as app_package
            from app import audio as audio_mod
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"无法导入 backend/app/audio.py：{type(exc).__name__}: {exc}") from exc
        report["reskydive_version"] = str(getattr(app_package, "VERSION", "") or "") or None
        sensevoice_files = tuple(str(name) for name in audio_mod.SENSEVOICE_FILES)

        sensevoice = resolve_sensevoice_dir(
            sensevoice_files,
            Path(args.sensevoice_dir) if args.sensevoice_dir else None,
            app_data_dirs,
            allow_local_fallback=not args.no_local_fallback,
        )
        vad = resolve_vad_path(Path(args.vad) if args.vad else None, app_data_dirs)
        vad_file = Path(vad["path"])
        vad_bytes = _file_size(vad_file) if vad["found"] else None
        sensevoice_dir = Path(sensevoice["path"])
        sense_files: dict[str, int] = {}
        if sensevoice["complete"]:
            for name in sensevoice_files:
                size = _file_size(sensevoice_dir / name)
                if size is not None:
                    sense_files[name] = size
        report["models"] = {
            "vad": {**vad, "bytes": vad_bytes},
            "sensevoice": {**sensevoice, "files": sense_files},
        }
        if vad["found"]:
            print(f"[voice_bench] Silero VAD: {vad_file}（来源：{vad['source']}）", file=sys.stderr)
        if sensevoice["complete"]:
            print(f"[voice_bench] SenseVoice: {sensevoice_dir}（来源：{sensevoice['source']}）", file=sys.stderr)
            if sensevoice.get("fallback"):
                notice = (
                    "未在环境变量/数据目录/内置资源中找到 SenseVoice 模型，已回退到本机参考路径 "
                    f"{sensevoice_dir}（仅本机开发基准使用；可用 --sensevoice-dir 或 RESKYDIVE_SENSEVOICE_DIR 指定其他位置）"
                )
                notes.append(notice)
                print(f"[voice_bench] 提示：{notice}", file=sys.stderr)
        if not vad["found"]:
            blockers.append(f"未找到 Silero VAD 模型 silero_vad.onnx（已查找：{args.vad or '默认位置'}）；可用 --vad 或 RESKYDIVE_VAD_PATH 指定")
        if not sensevoice["complete"]:
            blockers.append(
                f"未找到完整的 SenseVoice 模型目录（需要 {', '.join(sensevoice_files)}）："
                f"{sensevoice_dir}；可用 --sensevoice-dir 或 RESKYDIVE_SENSEVOICE_DIR 指定。"
                "首次安装如需下载模型需要网络，本脚本不会下载。"
            )

        # SAPI voice discovery (only when SAPI samples are requested).
        powershell: str | None = None
        if args.synthetic_sapi:
            powershell = _find_powershell()
            if powershell is None:
                report["sapi"]["error"] = "未找到 Windows PowerShell（System.Speech 不可用）"
                blockers.append("SAPI 不可用：未找到 Windows PowerShell / System.Speech；可用 --wav 测试已有 WAV 文件")
            else:
                voices, voice_error = list_sapi_voices(powershell)
                report["sapi"].update(
                    {
                        "powershell": powershell,
                        "voices": voices,
                        "available": voice_error is None,
                        "error": voice_error,
                    }
                )
                if voice_error is not None:
                    blockers.append(f"SAPI 不可用：{voice_error}")

        samples = build_samples(args)
        vad_ready = bool(vad["found"])
        sense_ready = bool(sensevoice["complete"])
        audio_samples: list[dict[str, Any]] = []
        vad_instance_loaded = False
        vad_load_seconds: float | None = None
        vad_load_error: str | None = None
        vad_object = None
        recognizers: dict[str, tuple[Any, float]] = {}
        try:
            if vad_ready and sense_ready:
                # Load the VAD once (real SileroVad.load), then reuse across samples.
                try:
                    vad_object = audio_mod.SileroVad(vad_file)
                    started = time.perf_counter()
                    vad_object.load()
                    vad_load_seconds = time.perf_counter() - started
                    vad_instance_loaded = True
                except Exception as exc:  # noqa: BLE001
                    vad_load_error = f"{type(exc).__name__}: {exc}"
                    blockers.append(f"Silero VAD 加载失败：{vad_load_error}")
                    vad_object = None

            for spec in samples:
                sample_id = str(spec["id"])
                result: dict[str, Any] = {
                    "id": sample_id,
                    "kind": spec["kind"],
                    "label": spec.get("label") or "",
                    "voice": spec.get("voice"),
                    "language": spec.get("language") or "auto",
                    "text": spec.get("text"),
                    "expected_text": spec.get("expected_text"),
                    "ok": False,
                    "error": None,
                    "synthesis": None,
                    "source_wav": None,
                    "audio": None,
                    "vad": None,
                    "segmenter": None,
                    "asr": None,
                }
                report["samples"].append(result)

                # 1. Obtain the source WAV (temporary only).
                try:
                    if spec["kind"] == "sapi":
                        if powershell is None:
                            raise RuntimeError("SAPI 不可用：未找到 Windows PowerShell")
                        voice = str(spec["voice"])
                        sapi_available = report["sapi"].get("available")
                        if not sapi_available:
                            raise RuntimeError(f"SAPI 不可用：{report['sapi'].get('error') or '未检测到可用语音'}")
                        wave_path = temp_dir / f"{sample_id}-sapi-{_slug(voice)}.wav"
                        synthesis = synthesize_sapi(powershell, voice, str(spec["text"]), wave_path)
                        result["synthesis"] = synthesis
                        if not synthesis["ok"]:
                            raise RuntimeError(f"SAPI 合成失败：{synthesis['error']}")
                    else:
                        wave_path = Path(spec["wav"]).expanduser()
                        if not wave_path.is_file():
                            raise RuntimeError(f"WAV 文件不存在：{wave_path}")
                        if wave_path.suffix.lower() not in WAV_EXTENSIONS:
                            raise RuntimeError(f"不支持的音频扩展名：{wave_path.suffix}")
                    wav_samples, wav_rate, wav_info = read_wav(wave_path)
                    result["source_wav"] = wav_info
                    resampled = resample_audio(wav_samples, wav_rate, int(audio_mod.SAMPLE_RATE))
                    if resampled.size == 0:
                        raise RuntimeError("重采样后的音频为空")
                    wav16_path = temp_dir / f"{sample_id}-16k.wav"
                    wav16_path.write_bytes(audio_mod.samples_to_wav(resampled, int(audio_mod.SAMPLE_RATE)))
                    pcm16 = audio_mod.float_samples_to_pcm16(resampled)
                    rms, _level = audio_mod.rms_level(resampled)
                    duration = pcm16 and (len(pcm16) / 2.0 / float(audio_mod.SAMPLE_RATE)) or 0.0
                    result["audio"] = {
                        "sample_rate": int(audio_mod.SAMPLE_RATE),
                        "samples": int(resampled.size),
                        "duration_s": float(duration),
                        "rms": float(rms),
                        "peak": float(np.max(np.abs(resampled))) if resampled.size else 0.0,
                        "pcm16_bytes": len(pcm16),
                        "wav_path": str(wav16_path),
                        "source_wav_path": str(wave_path),
                        "resampler": "kaiser-sinc" if wav_rate != int(audio_mod.SAMPLE_RATE) else "none",
                    }
                    audio_samples.append(result)
                except Exception as exc:  # noqa: BLE001
                    result["error"] = f"{type(exc).__name__}: {exc}" if not str(exc).startswith(("SAPI", "WAV", "不支持", "重采样")) else str(exc)
                    blockers.append(f"样本 {sample_id} 输入失败：{result['error']}")
                    continue

                # 2. VAD + segmenter + recognizer (models required).
                if not (vad_ready and sense_ready):
                    result["error"] = "模型缺失，未运行 VAD/识别"
                    continue
                if vad_object is None or not vad_instance_loaded:
                    result["vad"] = {"ok": False, "error": vad_load_error or "Silero VAD 未加载"}
                    result["error"] = "Silero VAD 加载失败"
                    blockers.append(f"样本 {sample_id}：{result['error']}")
                    continue

                # VAD: repeat on fresh state and keep the first run's flags.
                try:
                    vad_runs: list[float] = []
                    flags: list[bool] = []
                    for _ in range(args.repeats):
                        vad_object.reset()
                        started = time.perf_counter()
                        current_flags = list(vad_object.process(pcm16))
                        vad_runs.append(time.perf_counter() - started)
                        if not flags:
                            flags = current_flags
                    speech_windows = sum(1 for flag in flags if flag)
                    vad_median = _median(vad_runs)
                    result["vad"] = {
                        "ok": True,
                        "load_s": vad_load_seconds,
                        "runs_s": vad_runs,
                        "median_s": vad_median,
                        "median_rtf": vad_median / duration if duration else 0.0,
                        "windows": len(flags),
                        "speech_windows": speech_windows,
                        "speech_ratio": speech_windows / len(flags) if flags else 0.0,
                        "window_ms": 1000.0 * int(audio_mod.VAD_WINDOW_SAMPLES) / float(audio_mod.SAMPLE_RATE),
                        "threshold": 0.5,
                    }
                except Exception as exc:  # noqa: BLE001
                    result["vad"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                    result["error"] = "VAD 推理失败"
                    blockers.append(f"样本 {sample_id}：VAD 推理失败：{result['vad']['error']}")
                    continue

                # VadSegmenter: real utterance boundaries from the VAD decisions.
                try:
                    segmented = segment_utterances(audio_mod, pcm16, flags)
                except Exception as exc:  # noqa: BLE001
                    result["segmenter"] = {"error": f"{type(exc).__name__}: {exc}"}
                    result["error"] = "VadSegmenter 失败"
                    blockers.append(f"样本 {sample_id}：VadSegmenter 失败：{result['segmenter']['error']}")
                    continue
                result["segmenter"] = {
                    "counts": segmented["counts"],
                    "windows_fed": segmented["windows_fed"],
                    "unterminated_tail": segmented["unterminated_tail"],
                    "utterances": [],
                }
                utterances = segmented["utterances"]

                # End-to-end audio duration for each utterance (used for RTF).
                # 3. SenseVoice recognizer (one per language, kept for the sample).
                try:
                    language = str(result["language"])
                    key = "" if language in ("auto", "") else language
                    recognizer_entry = recognizers.get(key)
                    asr_load_seconds: float | None = None
                    asr_load_cached = False
                    if recognizer_entry is None:
                        recognizer, asr_load_seconds = measure_recognizer(
                            audio_mod, sensevoice_dir, language, int(args.threads)
                        )
                        recognizers[key] = (recognizer, asr_load_seconds)
                    else:
                        recognizer, _cached_load = recognizer_entry
                        asr_load_cached = True
                    result["asr"] = {
                        "ok": False,
                        "language": language,
                        "language_effective": language if key else "auto",
                        "load_s": asr_load_seconds,
                        "load_cached": asr_load_cached,
                        "threads": int(args.threads),
                        "runs_s": [],
                        "texts": [],
                    }
                except Exception as exc:  # noqa: BLE001
                    result["asr"] = {
                        "ok": False,
                        "language": result["language"],
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                    result["error"] = "SenseVoice 加载失败"
                    blockers.append(f"样本 {sample_id}：SenseVoice 加载失败：{result['asr']['error']}")
                    continue

                try:
                    asr_seconds, asr_texts = run_clip_recognition(recognizer, pcm16, int(args.repeats))
                    asr_median = _median(asr_seconds)
                    normalized_texts = {_normalize_text(text) for text in asr_texts}
                    matches_expected = None
                    if result.get("expected_text") is not None:
                        matches_expected = bool(asr_texts) and _normalize_text(asr_texts[0]) == _normalize_text(str(result["expected_text"]))
                    result["asr"].update(
                        {
                            "ok": True,
                            "runs_s": asr_seconds,
                            "median_s": asr_median,
                            "median_rtf": asr_median / duration if duration else 0.0,
                            "speedup": (duration / asr_median) if asr_median > 0 else 0.0,
                            "texts": asr_texts,
                            "consistent": len(normalized_texts) == 1,
                            "matches_expected": matches_expected,
                        }
                    )
                    # Per-utterance recognition from the real VAD segmenter output.
                    utterance_results: list[dict[str, Any]] = []
                    for utterance in utterances:
                        utter_pcm = utterance["pcm16"]
                        utter_duration = len(utter_pcm) / 2.0 / float(audio_mod.SAMPLE_RATE)
                        started = time.perf_counter()
                        utter_text = recognizer.final(utter_pcm)
                        utter_seconds = time.perf_counter() - started
                        utterance_results.append(
                            {
                                "utt_id": utterance["utt_id"],
                                "closed": bool(utterance["closed"]),
                                "duration_s": utter_duration,
                                "seconds": utter_seconds,
                                "rtf": utter_seconds / utter_duration if utter_duration else 0.0,
                                "text": str(utter_text),
                            }
                        )
                    result["segmenter"]["utterances"] = utterance_results
                    result["ok"] = True
                except Exception as exc:  # noqa: BLE001
                    error_text = f"{type(exc).__name__}: {exc}"
                    result["asr"] = {**result["asr"], "ok": False, "error": error_text}
                    result["error"] = "SenseVoice 识别失败"
                    blockers.append(f"样本 {sample_id}：SenseVoice 识别失败：{error_text}")
        finally:
            if vad_object is not None:
                try:
                    vad_object.close()
                except Exception:  # noqa: BLE001
                    pass
            for recognizer, _load in recognizers.values():
                try:
                    recognizer.close()
                except Exception:  # noqa: BLE001
                    pass

        if not samples:
            blockers.append("没有任何测试样本")
        elif all(sample.get("ok") for sample in report["samples"]):
            report["status"] = "ok"
            exit_code = 0
        elif any(sample.get("ok") for sample in report["samples"]):
            report["status"] = "partial"
            exit_code = 2
        else:
            report["status"] = "blocked"
            exit_code = 2
        if not (vad_ready and sense_ready) and report["status"] == "ok":
            report["status"] = "blocked"
            exit_code = 2
    except Exception as exc:  # noqa: BLE001
        blockers.append(f"基准运行异常：{type(exc).__name__}: {exc}")
        report["status"] = "error"
        exit_code = 2
    finally:
        report["finished_at"] = _iso_now()
        if keep_wav:
            print(f"[voice_bench] 临时目录已保留：{temp_dir}", file=sys.stderr)
        else:
            shutil.rmtree(temp_dir, ignore_errors=True)
            report["temp_dir"] = None

    if args.json_out:
        out_path = Path(args.json_out).expanduser()
        if out_path.parent and not out_path.parent.exists():
            out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"[voice_bench] JSON 已写入：{out_path}", file=sys.stderr)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_markdown(report), end="")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())

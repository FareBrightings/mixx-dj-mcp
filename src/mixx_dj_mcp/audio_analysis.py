"""Versioned local analysis cache and bounded background job execution."""

import asyncio
import hashlib
import importlib.util
import json
import logging
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from .db import init_db, store_analysis

CACHE_VERSION = 2
MAX_PENDING = 8
_jobs: dict[str, asyncio.Task] = {}
_failures: dict[str, str] = {}
_worker = asyncio.Lock()


def cache_dir() -> Path:
    return Path(os.environ.get("MIXX_ANALYSIS_CACHE", Path.home() / ".mixx-dj-mcp" / "analysis"))


def fingerprint(path: str) -> tuple[Path, str]:
    source = Path(path).expanduser().resolve(strict=True)
    if not source.is_file():
        raise ValueError("Select an audio file")
    stat = source.stat()
    identity = (
        CACHE_VERSION,
        str(source),
        stat.st_size,
        stat.st_mtime_ns,
        stat.st_ctime_ns,
        os.getenv("MIXX_ANALYSIS_BACKEND", "auto"),
        os.getenv("MIXX_ESSENTIA_WSL_PYTHON", ""),
        importlib.util.find_spec("essentia") is not None,
    )
    return source, hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def read_cached(key: str) -> dict | None:
    try:
        return json.loads((cache_dir() / f"{key}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def cached_analysis(path: str) -> dict | None:
    if not path:
        return None
    try:
        _, key = fingerprint(path)
        return read_cached(key)
    except (OSError, ValueError):
        return None


def _save(source: Path, key: str, result: dict) -> None:
    if fingerprint(str(source))[1] != key:
        raise ValueError("Audio file changed during analysis")
    directory = cache_dir()
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as temp:
        name = Path(temp.name)
        try:
            json.dump(result, temp, allow_nan=False)
            temp.close()
            name.replace(directory / f"{key}.json")
        finally:
            name.unlink(missing_ok=True)
    try:
        init_db()
        store_analysis(
            str(source),
            result["bpm"],
            result["key"],
            result["key_alternative"],
            result["energy"],
            result["duration_seconds"],
        )
    except Exception:
        # The legacy summary database is independent of the versioned feature cache.
        logging.getLogger(__name__).warning("Could not update legacy analysis summary", exc_info=True)


async def _run(*command: str) -> str:
    env = dict(
        os.environ,
        OPENBLAS_NUM_THREADS="1",
        OMP_NUM_THREADS="1",
        MKL_NUM_THREADS="1",
        NUMBA_NUM_THREADS="1",
        BLIS_NUM_THREADS="1",
    )
    startup = (
        {"creationflags": subprocess.BELOW_NORMAL_PRIORITY_CLASS | subprocess.CREATE_NO_WINDOW}
        if sys.platform == "win32"
        else {}
    )
    process = await asyncio.create_subprocess_exec(
        *command, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, **startup
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), 600)
    except (TimeoutError, asyncio.CancelledError):
        if process.returncode is None:
            process.kill()
        await process.wait()
        raise
    if process.returncode:
        detail = stderr.decode(errors="replace").strip().splitlines()
        raise RuntimeError(detail[-1] if detail else "Worker failed")
    return stdout.decode()


async def _extract(source: Path, backend: str) -> dict:
    wsl_python = os.getenv("MIXX_ESSENTIA_WSL_PYTHON")
    if backend == "essentia" and sys.platform == "win32" and wsl_python:
        worker = Path(__file__).with_name("audio_analysis_worker.py")
        script = (await _run("wsl.exe", "--exec", "wslpath", "-a", str(worker))).strip()
        audio = (await _run("wsl.exe", "--exec", "wslpath", "-a", str(source))).strip()
        command = (
            "wsl.exe",
            "--exec",
            "timeout",
            "590",
            "env",
            "OPENBLAS_NUM_THREADS=1",
            "OMP_NUM_THREADS=1",
            "MKL_NUM_THREADS=1",
            wsl_python,
            script,
            backend,
            audio,
        )
    elif getattr(sys, "frozen", False):
        command = (sys.executable, "--analysis-worker", backend, str(source))
    else:
        command = (sys.executable, "-m", "mixx_dj_mcp.audio_analysis_worker", backend, str(source))
    return json.loads(await _run(*command))


async def _execute(source: Path, key: str) -> dict:
    async with _worker:
        backend = os.getenv("MIXX_ANALYSIS_BACKEND", "auto")
        if backend not in {"auto", "essentia", "librosa"}:
            raise ValueError("MIXX_ANALYSIS_BACKEND must be auto, essentia, or librosa")
        if backend == "auto":
            try:
                result = await _extract(source, "essentia")
            except (RuntimeError, OSError, ValueError, TimeoutError) as exc:
                result = await _extract(source, "librosa")
                result["fallback_reason"] = str(exc)
        else:
            result = await _extract(source, backend)
        result["file"] = str(source)
        await asyncio.to_thread(_save, source, key, result)
        return result


def _completed(key: str, task: asyncio.Task) -> None:
    if _jobs.get(key) is task:
        _jobs.pop(key)
    if not task.cancelled() and (error := task.exception()) is not None:
        if len(_failures) >= 32:
            _failures.pop(next(iter(_failures)))
        _failures[key] = str(error)


async def request_analysis(path: str, *, status: bool = False, wait: bool = True) -> dict:
    source, key = await asyncio.to_thread(fingerprint, path)
    cached = await asyncio.to_thread(read_cached, key)
    if cached is not None:
        return {"status": "complete", **cached}
    job = _jobs.get(key)
    if job is None:
        if status:
            return {"status": "failed", "error": _failures[key]} if key in _failures else {"status": "missing"}
        if len(_jobs) >= MAX_PENDING:
            raise ValueError("Analysis queue is full. Retry after existing jobs finish.")
        _failures.pop(key, None)
        job = _jobs[key] = asyncio.create_task(_execute(source, key))
        job.add_done_callback(lambda done: _completed(key, done))
    if status or not wait:
        return {"status": "pending", "file": str(source)}
    return {"status": "complete", **await asyncio.shield(job)}


def analysis_status() -> dict:
    return {"analyzed_tracks": sum(1 for _ in cache_dir().glob("*.json")), "pending_tracks": len(_jobs)}

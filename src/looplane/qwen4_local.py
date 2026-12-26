"""Lazy, loopback-only llama.cpp service for Qwen4 GGUF on Apple Silicon."""

from __future__ import annotations

import asyncio
import atexit
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

MODEL_ID = "qwen4-35b-a3b"
BASE_URL = "http://127.0.0.1:11442/v1"
_DEFAULT = "Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002.gguf"
_process: subprocess.Popen[bytes] | None = None


def model_path() -> Path:
    configured = os.environ.get("LOOPLANE_QWEN4_MODEL")
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".looplane" / "models" / "qwen4" / _DEFAULT


def installed() -> bool:
    path = model_path()
    if not shutil.which("llama-server") or not path.is_absolute() or path.suffix != ".gguf":
        return False
    match = re.fullmatch(r"(.+)-(\d{5})-of-(\d{5})\.gguf", path.name)
    if not match:
        return path.is_file()
    prefix, index, count = match.groups()
    return (
        index == "00001"
        and 0 < int(count) <= 128
        and all(
            path.with_name(f"{prefix}-{i:05}-of-{count}.gguf").is_file()
            for i in range(1, int(count) + 1)
        )
    )


def _stop() -> None:
    global _process
    proc, _process = _process, None
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def _launch() -> subprocess.Popen[bytes]:
    binary = shutil.which("llama-server")
    if not binary or not installed():
        raise RuntimeError(
            "Install llama-server and set LOOPLANE_QWEN4_MODEL to the absolute path "
            "of the first Qwen4 GGUF shard. All shards must be present."
        )
    args = [
        binary,
        "--host",
        "127.0.0.1",
        "--port",
        "11442",
        "--alias",
        MODEL_ID,
        "--model",
        str(model_path()),
        "--ctx-size",
        "16384",
        "--parallel",
        "1",
        "--device",
        "MTL0",
        # Page in Qwen4's large embedding table on demand on unified-memory Macs.
        "--load-mode",
        "mmap",
        "--lazy-mode",
        "on",
        "--cache-ram",
        "512",
        "--jinja",
        "--no-webui",
        "--sleep-idle-seconds",
        "120",
    ]
    directory = Path.home() / ".looplane"
    directory.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(
        directory / "qwen4-server.log", os.O_CREAT | os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW, 0o600
    )
    with os.fdopen(fd, "wb") as log:
        return subprocess.Popen(
            args,
            cwd=directory,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            env={"HOME": str(Path.home()), "PATH": "/usr/bin:/bin"},
            start_new_session=True,
        )


async def ensure_started() -> None:
    import httpx

    global _process
    async with httpx.AsyncClient(trust_env=False, timeout=3) as client:
        deadline = time.monotonic() + 180
        started = False
        while time.monotonic() < deadline:
            if _process is not None and _process.poll() is not None:
                _process = None
                if started:
                    raise RuntimeError("Qwen4 startup failed. Check ~/.looplane/qwen4-server.log")
            try:
                response = await client.get(BASE_URL + "/models")
            except httpx.ConnectError:
                if _process is None:
                    _process = _launch()
                    started = True
                    atexit.unregister(_stop)
                    atexit.register(_stop)
            except httpx.TimeoutException:
                if _process is None:
                    raise RuntimeError("Qwen4 port 11442 is not responding") from None
            else:
                if response.status_code == 200:
                    try:
                        names = [item["id"] for item in response.json()["data"]]
                    except (ValueError, KeyError, TypeError):
                        names = []
                    if MODEL_ID in names:
                        return
                if response.status_code != 503:
                    raise RuntimeError("Port 11442 does not serve the expected Qwen4 model")
            await asyncio.sleep(0.4)
        if started:
            _stop()
        raise RuntimeError("Qwen4 startup timed out. Check ~/.looplane/qwen4-server.log")

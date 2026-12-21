"""Lazy lifecycle for the local Metal Muse Glimmer installation."""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import os
import signal
import subprocess
from pathlib import Path

import httpx

MODEL_ID = "glimmer_1_5"
BASE_URL = "http://127.0.0.1:11441/v1"
_process: subprocess.Popen[bytes] | None = None
_start_lock = asyncio.Lock()


def _root() -> Path:
    return Path.home() / "muse-glimmer-test" / "meta"


def installed() -> bool:
    root = _root()
    return (root / "serve.sh").is_file() and (root / "metal-int4-text/model.pte").is_file()


def _stop() -> None:
    global _process
    child, _process = _process, None
    if child is None or child.poll() is not None:
        return
    # Only signal the private session we created, never a listener discovered by port.
    with contextlib.suppress(ProcessLookupError):
        os.killpg(child.pid, signal.SIGTERM)
    try:
        child.wait(timeout=8)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGKILL)
        child.wait()


atexit.register(_stop)


async def _ready(client: httpx.AsyncClient) -> bool:
    try:
        response = await client.get(BASE_URL + "/models")
    except httpx.TransportError:
        return False
    if response.status_code == 503:
        return False
    try:
        payload = response.json()
    except ValueError:
        payload = None
    items = payload.get("data") if isinstance(payload, dict) else None
    if (
        response.status_code == 200
        and isinstance(items, list)
        and any(isinstance(item, dict) and item.get("id") == MODEL_ID for item in items)
    ):
        return True
    raise RuntimeError("Port 11441 is in use but does not serve Muse Glimmer 1.5.")


async def ensure_started() -> str:
    """Reuse an existing server, or load the model once on first use."""
    global _process
    async with _start_lock, httpx.AsyncClient(trust_env=False, timeout=2) as client:
        if await _ready(client):
            return BASE_URL
        root = _root()
        if not installed():
            raise RuntimeError(f"Missing Muse Glimmer launcher or weights under {root}")
        if _process is None or _process.poll() is not None:
            # Do not source shell startup files, repository paths or API keys.
            _process = subprocess.Popen(
                ["/bin/bash", str(root / "serve.sh"), "--context", "16384"],
                cwd=root,
                env={"HOME": str(Path.home()), "PATH": "/usr/bin:/bin", "PORT": "11441"},
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        try:
            async with asyncio.timeout(150):
                while True:
                    if await _ready(client):
                        return BASE_URL
                    if _process.poll() is not None:
                        raise RuntimeError(f"Muse Glimmer failed to start. Check {root}/serve.sh")
                    await asyncio.sleep(0.5)
        except TimeoutError as exc:
            _stop()
            raise RuntimeError("Timed out loading Muse Glimmer on port 11441.") from exc
        except BaseException:
            _stop()
            raise

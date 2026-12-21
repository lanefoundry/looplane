"""Lazy lifecycle for the local Metal Muse Glimmer installation."""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import BinaryIO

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


def _keep_alive() -> int:
    raw = os.environ.get("LOOPLANE_MUSE_KEEP_ALIVE", "300")
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 5 or int(raw) > 86400:
        raise ValueError("LOOPLANE_MUSE_KEEP_ALIVE must be 0–86400 seconds")
    return int(raw)


def _lock_file(name: str) -> BinaryIO:
    fd = os.open(_root() / name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    return os.fdopen(fd, "rb+")


def _try_lock(file: BinaryIO, *, shared: bool = False) -> bool:
    import fcntl

    mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
    try:
        fcntl.flock(file, mode | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _spawn(argv: list[str], pass_fds: tuple[int, ...] = ()) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        argv,
        cwd=_root(),
        env={"HOME": str(Path.home()), "PATH": "/usr/bin:/bin", "PORT": "11441"},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        pass_fds=pass_fds,
    )


def _serve() -> subprocess.Popen[bytes]:
    return _spawn(["/bin/bash", str(_root() / "serve.sh"), "--context", "16384"])


def _watch(seconds: int) -> None:
    """Own exactly one server. Never recover a PID from disk or from a TCP port."""
    global _process
    _process = _serve()
    idle_since = time.monotonic()
    last_stamp = None
    while _process.poll() is None:
        # Only hold an exclusive lock while checking for idle or shutting down.
        # Even a very short call between ticks updates the lease timestamp.
        with _lock_file(".looplane-lease") as gate:
            now = time.monotonic()
            if not _try_lock(gate):
                idle_since = now
            else:
                stamp = os.fstat(gate.fileno()).st_mtime_ns
                if last_stamp != stamp:
                    idle_since, last_stamp = now, stamp
                elif now - idle_since >= seconds:
                    _stop()
                    return
        time.sleep(0.5)


def _launch(seconds: int) -> subprocess.Popen[bytes] | None:
    global _process
    if _process is not None and _process.poll() is None:
        return _process
    with _lock_file(".looplane-worker") as owner:
        if not _try_lock(owner):
            return None  # Another worker is loading. Wait for its /models response.
        if seconds:
            # Pass the locked descriptor across exec. No PID files or shell interpolation.
            worker = _spawn(
                [sys.executable, "-I", str(Path(__file__).resolve()), str(seconds)],
                (owner.fileno(),),
            )
            # Reap idle workers while the TUI stays open, without keeping it alive.
            threading.Thread(target=worker.wait, daemon=True).start()
            return worker
        _process = _serve()
        return _process


@contextlib.asynccontextmanager
async def lease() -> AsyncIterator[str]:
    """Pin a managed server through inference, including calls from other sessions."""
    seconds = _keep_alive()
    if not installed():
        # An operator-managed server may exist without a local installation.
        async with httpx.AsyncClient(trust_env=False, timeout=2) as client:
            if not await _ready(client):
                raise RuntimeError(f"Missing Muse Glimmer launcher or weights under {_root()}")
        yield BASE_URL
        return
    with _lock_file(".looplane-lease") as gate:
        async with asyncio.timeout(20):
            while not _try_lock(gate, shared=True):
                await asyncio.sleep(0.1)
        try:
            async with _start_lock, httpx.AsyncClient(trust_env=False, timeout=2) as client:
                if not await _ready(client):
                    child = _launch(seconds)
                    try:
                        async with asyncio.timeout(150):
                            while not await _ready(client):
                                if child is not None and child.poll() is not None:
                                    raise RuntimeError(
                                        f"Muse Glimmer failed to start. Check {_root()}/serve.sh"
                                    )
                                await asyncio.sleep(0.5)
                    except TimeoutError as exc:
                        _stop()
                        raise RuntimeError("Timed out loading Muse Glimmer on port 11441.") from exc
                    except BaseException:
                        _stop()
                        raise
            yield BASE_URL
        finally:
            os.utime(gate.fileno())


async def ensure_started() -> str:
    """For callers doing inference use lease() to keep the service pinned."""
    async with lease() as endpoint:
        return endpoint


if __name__ == "__main__":
    _watch(int(sys.argv[1]))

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
from collections.abc import AsyncIterator, Awaitable, Callable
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


def _lock_file(name: str, *, directory: Path | None = None) -> BinaryIO:
    fd = os.open((directory or _root()) / name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    return os.fdopen(fd, "rb+")


def _try_lock(file: BinaryIO, *, shared: bool = False) -> bool:
    import fcntl

    mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
    try:
        fcntl.flock(file, mode | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


@contextlib.asynccontextmanager
async def inference_slot(
    on_queue: Callable[[bool], Awaitable[None]] | None = None,
) -> AsyncIterator[None]:
    """Serialize local requests, including those from other Looplane processes.

    Share the same lock across projects and profiles even when an operator runs
    the endpoint without local weights. Never unlink the inode: close releases
    the kernel lock on cancellation, errors, and process exit.
    """
    directory = Path.home() / ".looplane"
    directory.mkdir(mode=0o700, exist_ok=True)
    with _lock_file("muse-11441.lock", directory=directory) as slot:
        if not _try_lock(slot):
            if on_queue is not None:
                await on_queue(True)
            while not _try_lock(slot):
                await asyncio.sleep(0.05)
            if on_queue is not None:
                await on_queue(False)
        yield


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


def _memory_pressure() -> int:
    """Read macOS memory pressure (normal=1, warning=2, critical=4)."""
    if sys.platform == "darwin":
        try:
            result = subprocess.run(
                ["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"],
                capture_output=True,
                timeout=1,
                check=True,
            )
            return int(result.stdout)
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    return 1


def _idle_limit(seconds: int, pressure: int) -> int:
    return min(seconds, {2: 60, 4: 15}.get(pressure, seconds))


def _serve() -> subprocess.Popen[bytes]:
    # On Metal each prefix snapshot owns KV memory. This capacity is fixed at launch.
    argv = ["/bin/bash", str(_root() / "serve.sh"), "--context", "16384"]
    entries = {2: "4", 4: "2"}.get(_memory_pressure())
    if entries:
        argv.extend(["--prefix-cache-entries", entries])
    return _spawn(argv)


def _watch(seconds: int) -> None:
    """Own exactly one server. Never recover a PID from disk or from a TCP port."""
    global _process
    _process = _serve()
    idle_since = time.monotonic()
    last_stamp = None
    limit = seconds
    next_probe = idle_since + 15
    while _process.poll() is None:
        # Never wait for sysctl while holding the lease lock. Re-check the
        # timestamp and exclusive lock below before acting on a pressure change.
        if seconds > 15 and time.monotonic() >= next_probe:
            limit = _idle_limit(seconds, _memory_pressure())
            next_probe = time.monotonic() + 10
        # Only hold an exclusive lock while checking for idle or shutting down.
        # Even a very short call between ticks updates the lease timestamp.
        with _lock_file(".looplane-lease") as gate:
            now = time.monotonic()
            if not _try_lock(gate):
                idle_since = now
                next_probe = now + 15
            else:
                stamp = os.fstat(gate.fileno()).st_mtime_ns
                if last_stamp != stamp:
                    idle_since, last_stamp = now, stamp
                    next_probe = now + 15
                elif now - idle_since >= limit:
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

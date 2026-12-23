"""Exercise inference scheduling without starting a model or opening a port."""

import asyncio
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock, call

import pytest

from looplane import muse_local as muse


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))


async def test_uncontended_slot_and_errors():
    notify = AsyncMock()
    with pytest.raises(ValueError):
        async with muse.inference_slot(notify):
            raise ValueError
    async with asyncio.timeout(2), muse.inference_slot(notify):
        notify.assert_not_awaited()


async def test_cancel_holder_and_waiter():
    entered = asyncio.Event()
    queued = asyncio.Event()
    notifications = []

    async def notify(waiting):
        notifications.append(waiting)
        queued.set()

    async def hold():
        async with muse.inference_slot(notify):
            entered.set()
            await asyncio.Event().wait()

    async with asyncio.timeout(3):
        holder = asyncio.create_task(hold())
        try:
            await entered.wait()
            waiter = asyncio.create_task(hold())
            await queued.wait()
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            assert notifications == [True]
        finally:
            holder.cancel()
            with pytest.raises(asyncio.CancelledError):
                await holder
        async with muse.inference_slot(notify):
            assert notifications == [True]


async def test_cross_process_queue_and_owner_crash(tmp_path):
    # Different state profiles still use one per-user inference port.
    worker = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        """import asyncio
from looplane.muse_local import inference_slot

async def hold():
    async with inference_slot():
        print('ready', flush=True)
        await asyncio.sleep(20)

asyncio.run(hold())
""",
        env={
            **os.environ,
            "XDG_STATE_HOME": str(tmp_path / "other"),
            "PYTHONPATH": str(Path(muse.__file__).resolve().parents[1]),
        },
        stdout=asyncio.subprocess.PIPE,
    )
    queued = asyncio.Event()
    notify = AsyncMock(side_effect=lambda waiting: queued.set() if waiting else None)

    async def request():
        async with muse.inference_slot(notify):
            return True

    try:
        async with asyncio.timeout(10):
            assert await worker.stdout.readline() == b"ready\n"
            task = asyncio.create_task(request())
            try:
                await queued.wait()
                await asyncio.sleep(0.12)
                assert not task.done()
                notify.assert_awaited_once_with(True)
                worker.kill()
                await worker.wait()
                assert await task
                assert notify.await_args_list == [call(True), call(False)]
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
    finally:
        if worker.returncode is None:
            worker.kill()
            await worker.wait()

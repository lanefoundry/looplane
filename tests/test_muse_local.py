"""Lifecycle checks with no real listener or model process."""

from unittest.mock import Mock

import httpx
import pytest

from looplane import muse_local as muse


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("BASH_ENV", "/unexpected")
    monkeypatch.setenv("LOOPLANE_MUSE_KEEP_ALIVE", "0")
    monkeypatch.setattr(muse, "_process", None)
    monkeypatch.setattr(muse, "_memory_pressure", lambda: 1)
    launcher = Mock()
    launcher.return_value.poll.return_value = None
    monkeypatch.setattr(muse.subprocess, "Popen", launcher)
    return launcher


def _mock_list(monkeypatch, *replies):
    responses = iter(replies)
    original = httpx.AsyncClient

    def handle(request):
        assert str(request.url) == muse.BASE_URL + "/models"
        assert "authorization" not in request.headers
        return httpx.Response(200, json={"data": [{"id": next(responses)}]})

    def client(**kwargs):
        assert kwargs["trust_env"] is False
        return original(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(muse.httpx, "AsyncClient", client)


async def test_reuse_only_matching_service(monkeypatch, local):
    _mock_list(monkeypatch, muse.MODEL_ID, "other")
    assert await muse.ensure_started() == muse.BASE_URL
    muse._stop()
    with pytest.raises(RuntimeError, match="11441"):
        await muse.ensure_started()
    local.assert_not_called()


async def test_launch_from_known_directory_and_clean_up(monkeypatch, local):
    root = muse._root()
    (root / "metal-int4-text").mkdir(parents=True)
    (root / "serve.sh").touch()
    assert not muse.installed()
    (root / "metal-int4-text/model.pte").touch()
    assert muse.installed()
    responses = iter([False, True, True])

    async def ready(client):
        return next(responses)

    monkeypatch.setattr(muse, "_ready", ready)
    kill = Mock()
    monkeypatch.setattr(muse.os, "killpg", kill)
    assert await muse.ensure_started() == await muse.ensure_started() == muse.BASE_URL
    local.assert_called_once()
    call = local.call_args
    assert call.args[0] == ["/bin/bash", str(root / "serve.sh"), "--context", "16384"]
    assert call.kwargs["cwd"] == root
    assert call.kwargs["env"]["PORT"] == "11441"
    assert "BASH_ENV" not in call.kwargs["env"]
    assert call.kwargs["start_new_session"]
    muse._stop()
    muse._stop()
    kill.assert_called_once_with(local.return_value.pid, muse.signal.SIGTERM)
    local.return_value.wait.assert_called_once()


async def test_missing_install(monkeypatch, local):
    async def offline(client):
        return False

    monkeypatch.setattr(muse, "_ready", offline)
    with pytest.raises(RuntimeError, match="Missing"):
        await muse.ensure_started()
    local.assert_not_called()


@pytest.mark.parametrize("value", ["-1", "1.2", "forever", "86401", "0.0"])
def test_invalid_keep_alive(monkeypatch, value):
    monkeypatch.setenv("LOOPLANE_MUSE_KEEP_ALIVE", value)
    with pytest.raises(ValueError, match="KEEP_ALIVE"):
        muse._keep_alive()


async def test_lease_pins_existing_server_even_on_cancellation(monkeypatch, local):
    root = muse._root()
    root.mkdir(parents=True)
    monkeypatch.setattr(muse, "installed", lambda: True)
    monkeypatch.setenv("LOOPLANE_MUSE_KEEP_ALIVE", "10")
    _mock_list(monkeypatch, muse.MODEL_ID)
    with muse._lock_file(".looplane-lease") as check:
        with pytest.raises(RuntimeError, match="cancel"):
            async with muse.lease() as endpoint:
                assert endpoint == muse.BASE_URL
                assert not muse._try_lock(check)
                raise RuntimeError("cancel")
        assert muse._try_lock(check)
    local.assert_not_called()


def test_worker_renews_during_inference_and_exits_on_idle(tmp_path, monkeypatch):
    # Use a real worker with a fake shell child, never a model or listening socket.
    import time

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(muse, "_process", None)
    root = muse._root()
    root.mkdir(parents=True)
    (root / "serve.sh").write_text("echo ready > started; exec /bin/sleep 20\n")
    with muse._lock_file(".looplane-lease") as request:
        assert muse._try_lock(request, shared=True)
        worker = muse._launch(1)
        assert worker is not None
        for _ in range(100):
            if (root / "started").exists():
                break
            time.sleep(0.05)
        assert (root / "started").exists()
        assert muse._launch(1) is None
        time.sleep(1.3)
        assert worker.poll() is None
    time.sleep(0.6)
    # A second session starts before expiry and holds the lease past the original TTL.
    with muse._lock_file(".looplane-lease") as followup:
        assert muse._try_lock(followup, shared=True)
        time.sleep(1.3)
        assert worker.poll() is None
    assert worker.wait(timeout=5) == 0
    assert muse._process is None


def test_default_idle_timeout(monkeypatch):
    monkeypatch.delenv("LOOPLANE_MUSE_KEEP_ALIVE", raising=False)
    assert muse._keep_alive() == 300


@pytest.mark.parametrize(("pressure", "entries", "limit"), [(2, "4", 60), (4, "2", 15)])
def test_pressure_limits_managed_cache_and_idle(monkeypatch, local, pressure, entries, limit):
    monkeypatch.setattr(muse, "_memory_pressure", lambda: pressure)
    muse._serve()
    assert local.call_args.args[0][-2:] == ["--prefix-cache-entries", entries]
    assert muse._idle_limit(300, pressure) == limit
    assert muse._idle_limit(5, pressure) == 5


def test_pressure_probe_falls_back_on_failure(monkeypatch):
    monkeypatch.setattr(muse.sys, "platform", "darwin")
    probe = Mock(side_effect=[Mock(stdout=b"2\n"), Mock(stdout=b"unknown"), OSError()])
    monkeypatch.setattr(muse.subprocess, "run", probe)
    assert muse._memory_pressure() == 2
    assert muse._memory_pressure() == 1
    assert muse._memory_pressure() == 1


def test_critical_pressure_respects_lease_and_idle_grace(monkeypatch, local):
    root = muse._root()
    root.mkdir(parents=True)
    clock = Mock()
    now = 0.0
    clock.monotonic.side_effect = lambda: now
    monkeypatch.setattr(muse, "time", clock)
    monkeypatch.setattr(muse, "_memory_pressure", lambda: 4)
    stop = Mock()
    monkeypatch.setattr(muse, "_stop", stop)
    with muse._lock_file(".looplane-lease") as gate:
        assert muse._try_lock(gate, shared=True)

        def tick(seconds):
            nonlocal now
            now += seconds
            if now == 30:
                gate.close()
            assert now < 46

        clock.sleep.side_effect = tick
        muse._watch(300)
    stop.assert_called_once()
    assert now == 45

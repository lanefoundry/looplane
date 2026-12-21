"""Lifecycle checks with no real listener or model process."""

from unittest.mock import Mock

import httpx
import pytest

from looplane import muse_local as muse


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("BASH_ENV", "/unexpected")
    monkeypatch.setattr(muse, "_process", None)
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

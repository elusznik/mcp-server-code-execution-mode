"""Floo runtime selection and protocol tests, with a fake floo-sandbox SDK."""

import json
import sys
import types

import pytest

from mcp_server_code_execution_mode import (
    FlooSandbox,
    MCPBridge,
    SandboxError,
    _memory_mib,
    detect_runtime,
)


class _Aio:
    """Wrap a sync callable so both ``f()`` and ``await f.aio()`` work."""

    def __init__(self, fn):
        self._fn = fn

    def __call__(self, *args, **kwargs):
        return self._fn(*args, **kwargs)

    async def aio(self, *args, **kwargs):
        return self._fn(*args, **kwargs)


class _Stdin:
    def __init__(self, process):
        self._process = process
        self.drain = _Aio(lambda: None)

    def write(self, data):
        self._process.sent.append(json.loads(data))


class _FakeProcess:
    def __init__(self):
        self.sent = []
        self.stdin = _Stdin(self)
        self.poll = _Aio(lambda: None)
        self._lines = [
            json.dumps({"type": "stdout", "data": "hello\n"}) + "\n",
            json.dumps({"type": "execution_done"}) + "\n",
        ]

    @property
    def stdout(self):
        async def gen():
            for line in self._lines:
                yield line

        return gen()

    @property
    def stderr(self):
        async def gen():
            if False:
                yield ""

        return gen()


class _FakeFilesystem:
    def __init__(self):
        self.files = {}
        self.make_directory = _Aio(lambda path: None)
        self.write_text = _Aio(lambda data, path: self.files.__setitem__(path, data))
        self.read_text = _Aio(lambda path: self.files[path])
        self.list_files = _Aio(lambda path: [])


class _FakeSandbox:
    created = None

    def __init__(self):
        self.filesystem = _FakeFilesystem()
        self.process = _FakeProcess()
        self.exec = _Aio(lambda *a, **k: self.process)
        self.terminate = _Aio(lambda: None)


def _install_fake_sdk(monkeypatch):
    module = types.ModuleType("floo_sandbox")
    module.App = types.SimpleNamespace(
        lookup=_Aio(lambda name, create_if_missing=False: object())
    )
    module.Image = types.SimpleNamespace(from_registry=lambda tag: ("image", tag))

    def create(**kwargs):
        _FakeSandbox.created = kwargs
        return _FakeSandbox()

    module.Sandbox = types.SimpleNamespace(create=_Aio(create))
    monkeypatch.setitem(sys.modules, "floo_sandbox", module)


def test_detect_runtime_floo():
    assert detect_runtime("floo") == "floo"


def test_memory_mib():
    assert _memory_mib("512m") == 512
    assert _memory_mib("1g") == 1024
    assert _memory_mib("bogus") is None


def test_bridge_selects_floo(monkeypatch):
    monkeypatch.setenv("MCP_BRIDGE_RUNTIME", "floo")
    assert isinstance(MCPBridge().sandbox, FlooSandbox)


@pytest.mark.asyncio
async def test_floo_execute_requires_key(monkeypatch, tmp_path):
    monkeypatch.delenv("FLOO_KEY", raising=False)
    monkeypatch.delenv("FLOO_API_KEY", raising=False)
    with pytest.raises(SandboxError, match="FLOO_KEY"):
        await FlooSandbox().execute("print(1)", host_dir=tmp_path)


@pytest.mark.asyncio
async def test_floo_execute_round_trip(monkeypatch, tmp_path):
    monkeypatch.setenv("FLOO_KEY", "test-key")
    monkeypatch.delenv("FLOO_API_KEY", raising=False)
    _install_fake_sdk(monkeypatch)
    sandbox = FlooSandbox(runtime_idle_timeout=0)
    result = await sandbox.execute("print('hello')", host_dir=tmp_path)
    assert result.success
    assert result.stdout == "hello\n"
    # Network is blocked, matching the local backend's --network none.
    assert _FakeSandbox.created["block_network"] is True
    assert sandbox._floo_process.sent == [{"type": "execute", "code": "print('hello')"}]
    # FLOO_KEY is mapped to the SDK's FLOO_API_KEY.
    import os

    assert os.environ["FLOO_API_KEY"] == "test-key"

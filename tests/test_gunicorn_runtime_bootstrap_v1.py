import importlib.util
import os
import signal
import sys
import threading
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]


def _load_config():
    spec = importlib.util.spec_from_file_location(
        "central_gunicorn_config_test", ROOT / "gunicorn.conf.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_wsgi_entry_disables_inline_autostart_before_importing_main():
    source = (ROOT / "central_wsgi.py").read_text(encoding="utf-8")
    assert source.index('os.environ["CENTRAL_AUTO_START_RUNTIME"] = "false"') < source.index(
        "import main as central_main"
    )
    assert "app = central_main.app" in source


def test_wsgi_entry_sets_gate_and_exports_app_without_loading_runtime(monkeypatch):
    fake_app = object()
    fake_main = ModuleType("main")
    fake_main.app = fake_app
    monkeypatch.setitem(sys.modules, "main", fake_main)
    monkeypatch.delenv("CENTRAL_AUTO_START_RUNTIME", raising=False)

    spec = importlib.util.spec_from_file_location(
        "central_wsgi_entry_test", ROOT / "central_wsgi.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert os.environ["CENTRAL_AUTO_START_RUNTIME"] == "false"
    assert module.app is fake_app


def test_gunicorn_uses_one_bounded_worker_and_render_port():
    config = _load_config()
    assert config.bind == "0.0.0.0:10000"
    assert config.workers == 1
    assert config.worker_class == "gthread"
    assert config.threads == 16
    assert config.preload_app is False
    assert 0 < config.graceful_timeout < 30
    assert config._DRAIN_WINDOW_SECONDS < 30
    assert config.accesslog is None


def test_startup_hook_rejects_multiple_workers_or_preload():
    config = _load_config()
    for workers, preload in ((2, False), (1, True)):
        server = SimpleNamespace(
            cfg=SimpleNamespace(workers=workers, preload_app=preload)
        )
        try:
            config.on_starting(server)
        except RuntimeError as exc:
            assert str(exc) == "CENTRAL_GUNICORN_SINGLE_WORKER_REQUIRED"
        else:
            raise AssertionError("unsafe Gunicorn process topology accepted")


def test_startup_hook_starts_runtime_in_background_and_disables_no_more_gates(monkeypatch):
    config = _load_config()
    started = threading.Event()

    class FakeDrain:
        def begin_draining(self):
            pass

        def wait_for_shutdown_work(self, timeout):
            return True

    central_main = SimpleNamespace(
        start_central_runtime_once=started.set,
        RUNTIME_DRAIN=FakeDrain(),
    )
    central_wsgi = ModuleType("central_wsgi")
    central_wsgi.central_main = central_main
    monkeypatch.setitem(sys.modules, "central_wsgi", central_wsgi)
    monkeypatch.setenv("CENTRAL_AUTO_START_RUNTIME", "false")

    originals = {}

    def fake_getsignal(sig):
        def original(signum, frame):
            originals.setdefault("called", []).append(signum)

        return original

    installed = {}
    monkeypatch.setattr(config, "signal", SimpleNamespace(
        SIGTERM=signal.SIGTERM,
        SIGINT=signal.SIGINT,
        getsignal=fake_getsignal,
        signal=lambda sig, handler: installed.__setitem__(sig, handler),
    ))

    config.post_worker_init(SimpleNamespace())
    assert started.wait(2)
    installed[signal.SIGTERM](signal.SIGTERM, None)
    assert originals.get("called") == [signal.SIGTERM]
    assert central_main.RUNTIME_DRAIN.wait_for_shutdown_work(0.1)


def test_shutdown_signal_requests_one_drain_monitor(monkeypatch):
    config = _load_config()

    class FakeDrain:
        def __init__(self):
            self.begin_calls = 0

        def begin_draining(self):
            self.begin_calls += 1

        def wait_for_shutdown_work(self, timeout):
            return True

    state = FakeDrain()
    monkeypatch.setattr(config, "_CENTRAL_MAIN", SimpleNamespace(RUNTIME_DRAIN=state))
    monkeypatch.setattr(config, "_RUNTIME_START_THREAD", None)
    monkeypatch.setattr(config, "_SHUTDOWN_REQUESTED_AT", None)
    monkeypatch.setattr(config, "_DRAIN_MONITOR_THREAD", None)
    monkeypatch.setattr(config, "_DRAIN_COMPLETE", threading.Event())

    config._request_drain(config._CENTRAL_MAIN)
    monitor = config._DRAIN_MONITOR_THREAD
    config._request_drain(config._CENTRAL_MAIN)
    monitor.join(1)

    assert not monitor.is_alive()
    assert state.begin_calls == 1
    assert config._DRAIN_COMPLETE.is_set()


def test_worker_exit_wait_is_capped_by_remaining_shared_deadline(monkeypatch):
    config = _load_config()
    now = [126.95]
    requested_at = 100.0
    waits = []

    class FakeEvent:
        def is_set(self):
            return False

        def wait(self, timeout):
            waits.append(timeout)
            now[0] += timeout
            return False

    monkeypatch.setattr(config, "_CENTRAL_MAIN", object())
    monkeypatch.setattr(config, "_SHUTDOWN_REQUESTED_AT", requested_at)
    monkeypatch.setattr(config, "_DRAIN_COMPLETE", FakeEvent())
    monkeypatch.setattr(config, "_DRAIN_WINDOW_SECONDS", 27.0)
    monkeypatch.setattr(
        config, "time", SimpleNamespace(monotonic=lambda: now[0])
    )

    config.worker_exit(None, None)

    deadline = requested_at + config._DRAIN_WINDOW_SECONDS
    assert waits
    assert max(waits) <= 0.1
    assert now[0] == deadline


def test_startup_gate_mismatch_fails_closed(monkeypatch):
    config = _load_config()
    central_wsgi = ModuleType("central_wsgi")
    central_wsgi.central_main = SimpleNamespace(
        start_central_runtime_once=lambda: None,
        RUNTIME_DRAIN=SimpleNamespace(),
    )
    monkeypatch.setitem(sys.modules, "central_wsgi", central_wsgi)
    monkeypatch.setenv("CENTRAL_AUTO_START_RUNTIME", "true")
    try:
        config.post_worker_init(SimpleNamespace())
    except RuntimeError as exc:
        assert str(exc) == "CENTRAL_GUNICORN_RUNTIME_AUTOSTART_NOT_DISABLED"
    else:
        raise AssertionError("unexpectedly accepted duplicate runtime startup")


def test_live_scale_out_is_refused_without_blocking_reload_or_shutdown():
    config = _load_config()

    class Arbiter:
        cfg = config
        count = None

        @property
        def num_workers(self):
            return self.count

        @num_workers.setter
        def num_workers(self, value):
            old, self.count = self.count, value
            config.nworkers_changed(self, value, old)

    arbiter = Arbiter()
    arbiter.num_workers = 1
    arbiter.num_workers += 1
    assert arbiter.num_workers == 1
    arbiter.num_workers = 1
    assert arbiter.num_workers == 1
    arbiter.num_workers = 0
    assert arbiter.num_workers == 0


def test_render_cannot_start_without_post_fork_owner(monkeypatch):
    config = _load_config()
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.setenv("RENDER_SERVICE_ID", "offline")
    for worker in (SimpleNamespace(), SimpleNamespace(central_runtime_owner=SimpleNamespace(closed=True))):
        with pytest.raises(RuntimeError, match="CENTRAL_WORKER_OWNER_REQUIRED"):
            config.post_worker_init(worker)


def test_shutdown_during_wsgi_load_never_starts_runtime(monkeypatch):
    config = _load_config()
    started = threading.Event()
    drained = threading.Event()
    main = SimpleNamespace(
        start_central_runtime_once=started.set,
        RUNTIME_DRAIN=SimpleNamespace(begin_draining=drained.set, wait_for_shutdown_work=lambda _: True),
    )
    monkeypatch.setitem(sys.modules, "central_wsgi", SimpleNamespace(central_main=main))
    monkeypatch.setenv("CENTRAL_AUTO_START_RUNTIME", "false")
    monkeypatch.setattr(config, "signal", SimpleNamespace())
    worker = SimpleNamespace(alive=False, central_runtime_owner=SimpleNamespace(closed=False))
    config.post_worker_init(worker)
    assert config._RUNTIME_START_THREAD is None
    assert drained.wait(1) and config._DRAIN_COMPLETE.wait(1)
    config._start_central_runtime(main)
    assert not started.is_set()


@pytest.fixture
def fork_signals(monkeypatch):
    # Never install service handlers in the test process.
    monkeypatch.setattr(signal, "signal", lambda number, handler: None)


@pytest.mark.skipif(sys.platform == "win32", reason="Gunicorn requires fcntl")
def test_render_invalid_mount_prevents_wsgi_load(monkeypatch, fork_signals):
    import paper_state_storage as storage

    config = _load_config()
    worker = SimpleNamespace()
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setattr(storage, "paper_data_mount_verified", lambda *a, **kw: False)
    with pytest.raises(OSError, match="PAPER_DATA_MOUNT_NOT_VERIFIED"):
        config.post_fork(SimpleNamespace(cfg=config), worker)
    assert not hasattr(worker, "central_runtime_owner")


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux flock semantics")
def test_render_worker_handoff_rejects_timeout_then_acquires_after_exit(monkeypatch, tmp_path, fork_signals):
    import paper_state_storage as storage

    config = _load_config()
    server = SimpleNamespace(cfg=config)
    first, second = SimpleNamespace(), SimpleNamespace()
    target = tmp_path / ".central-gunicorn-worker.lock"
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setattr(config, "Path", lambda path: tmp_path / Path(path).name)
    original = storage.open_paper_binary
    handles = []

    def isolated(path, mode):
        assert path == target
        handle = original(path, mode, data_root=tmp_path, require_mount=False)
        handles.append(handle)
        return handle

    monkeypatch.setattr(storage, "open_paper_binary", isolated)
    clock = [0.0]
    monkeypatch.setattr(config, "time", SimpleNamespace(
        monotonic=lambda: clock[0], sleep=lambda n: clock.__setitem__(0, clock[0] + n)
    ))
    try:
        config.post_fork(server, first)
        config.worker_exit(server, first)
        assert not first.central_runtime_owner.closed
        with pytest.raises(RuntimeError, match="CENTRAL_WORKER_HANDOFF_TIMEOUT"):
            config.post_fork(server, second)
        assert handles[-1].closed and not hasattr(second, "central_runtime_owner")
        assert clock[0] == config.graceful_timeout
        monkeypatch.setattr(config.time, "sleep", lambda n: first.central_runtime_owner.close())
        config.post_fork(server, second)
        assert not second.central_runtime_owner.closed
        assert target.read_bytes() == b""
    finally:
        for handle in handles:
            handle.close()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux flock semantics")
@pytest.mark.parametrize("invalid", ("symlink", "hardlink", "nonempty"))
def test_render_worker_refuses_lock_alias_or_existing_data(monkeypatch, tmp_path, invalid, fork_signals):
    import paper_state_storage as storage

    config = _load_config()
    target = tmp_path / ".central-gunicorn-worker.lock"
    other = tmp_path / "existing"
    other.touch()
    if invalid == "symlink":
        target.symlink_to(other)
    elif invalid == "hardlink":
        target.hardlink_to(other)
    else:
        target.write_bytes(b"preserve")
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setattr(config, "Path", lambda path: tmp_path / Path(path).name)
    original = storage.open_paper_binary
    monkeypatch.setattr(storage, "open_paper_binary", lambda p, m: original(
        p, m, data_root=tmp_path, require_mount=False))
    worker = SimpleNamespace()
    with pytest.raises((RuntimeError, OSError)):
        config.post_fork(SimpleNamespace(cfg=config), worker)
    assert not hasattr(worker, "central_runtime_owner")
    assert target.read_bytes() == (b"preserve" if invalid == "nonempty" else b"")
    assert other.read_bytes() == b""

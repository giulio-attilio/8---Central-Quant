"""Bounded, single-worker Gunicorn configuration for Render's web service.

Render sends SIGTERM and, for services with a persistent disk, enforces its
default 30-second shutdown delay. Runtime drain and active HTTP request grace
therefore share one bounded window instead of being performed sequentially.
"""

import os
from pathlib import Path
import signal
import threading
import time


bind = f"0.0.0.0:{int(os.environ.get('PORT', '10000'))}"
workers = 1
worker_class = "gthread"
threads = 16
preload_app = False
timeout = 120
graceful_timeout = 29
keepalive = 2
# Avoid logging full request targets, which may contain sensitive query values.
accesslog = None
errorlog = "-"

_DRAIN_WINDOW_SECONDS = 27.0
_SHUTDOWN_REQUESTED_AT = None
_CENTRAL_MAIN = None
_RUNTIME_START_THREAD = None
_DRAIN_MONITOR_THREAD = None
_DRAIN_COMPLETE = threading.Event()


def _start_central_runtime(central_main):
    # The shutdown handler can run after Thread.start() but before this
    # target is first scheduled. Do not register new bot loops in that case.
    if _SHUTDOWN_REQUESTED_AT is not None:
        return
    try:
        central_main.start_central_runtime_once()
    except Exception as exc:
        # Do not log exception text: it may contain paths or operational data.
        print(
            "CENTRAL_RUNTIME_STARTUP_FAILED "
            f"error_type={type(exc).__name__}",
            flush=True,
        )


def _wait_for_runtime_drain(central_main, startup_thread, deadline):
    state = central_main.RUNTIME_DRAIN
    state.begin_draining()
    while time.monotonic() < deadline:
        if startup_thread is not None and startup_thread.is_alive():
            time.sleep(0.05)
            continue
        remaining = max(0.0, deadline - time.monotonic())
        if state.wait_for_shutdown_work(min(0.25, remaining)):
            _DRAIN_COMPLETE.set()
            print("CENTRAL_RUNTIME_DRAIN_COMPLETE", flush=True)
            return
    _DRAIN_COMPLETE.set()
    print("CENTRAL_RUNTIME_DRAIN_TIMEOUT", flush=True)


def _request_drain(central_main):
    global _SHUTDOWN_REQUESTED_AT, _DRAIN_MONITOR_THREAD
    if _SHUTDOWN_REQUESTED_AT is not None:
        return

    # The signal handler only assigns this timestamp and delegates to
    # Gunicorn's original handler. A monitor thread performs lock-taking work.
    _SHUTDOWN_REQUESTED_AT = time.monotonic()
    deadline = _SHUTDOWN_REQUESTED_AT + _DRAIN_WINDOW_SECONDS
    _DRAIN_MONITOR_THREAD = threading.Thread(
        target=_wait_for_runtime_drain,
        args=(central_main, _RUNTIME_START_THREAD, deadline),
        name="central-runtime-drain",
        daemon=True,
    )
    _DRAIN_MONITOR_THREAD.start()


def on_starting(server):
    """Reject worker/process settings that would duplicate bot runtimes."""
    config = server.cfg
    if config.workers != 1 or config.preload_app:
        raise RuntimeError("CENTRAL_GUNICORN_SINGLE_WORKER_REQUIRED")


def nworkers_changed(server, new_value, old_value):
    """Ignore live scale-out (e.g. TTIN); never start a second standby."""
    if old_value == 1 and new_value > 1 and server.cfg.workers == 1:
        # Gunicorn's setter calls this hook before manage_workers(). Restoring
        # 1 re-enters the hook once; shutdown (target zero) is left untouched.
        server.num_workers = 1
        print("CENTRAL_GUNICORN_SCALE_OUT_REJECTED", flush=True)


def _render_worker():
    return (os.environ.get("RENDER", "").strip().lower() == "true"
            or bool(os.environ.get("RENDER_SERVICE_ID")))


def _cancel_before_boot(signum, frame):
    # No WSGI code or bot work yet. Gunicorn treats SystemExit(0) as clean.
    raise SystemExit(0)


def post_fork(server, worker):
    """Serialize Render workers before WSGI imports, including during HUP."""
    if not _render_worker():
        return
    on_starting(server)
    # post_fork precedes Worker.init_signals(). The inherited master handlers
    # queue signals in this child, where no arbiter will process them.
    # Gunicorn installs its own worker handlers before loading the WSGI app.
    for name in ("SIGTERM", "SIGINT", "SIGQUIT"):
        number = getattr(signal, name, None)
        if number is not None:
            signal.signal(number, _cancel_before_boot)
    # workers=1 is a steady-state target: Gunicorn can start the successor
    # before the old process has completed its drain. Open only in the child
    # so neither the master nor a sibling inherits the same flock description.
    import fcntl
    from paper_state_storage import open_paper_binary

    path = Path("/data/.central-gunicorn-worker.lock")
    handle = open_paper_binary(path, "a+b")
    try:
        deadline = time.monotonic() + graceful_timeout
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError("CENTRAL_WORKER_HANDOFF_TIMEOUT") from None
                time.sleep(min(0.1, remaining))
        held = os.fstat(handle.fileno())
        if (held.st_nlink != 1 or held.st_size != 0
                or not os.path.samestat(held, path.lstat())):
            raise RuntimeError("CENTRAL_WORKER_LOCK_INVALID")
        # Do not unlink or release in worker_exit: admitted daemon work may
        # outlive its drain deadline. Keep the descriptor until process exit.
        worker.central_runtime_owner = handle
    except BaseException:
        handle.close()
        raise


def post_worker_init(worker):
    """Start bot runtime off-thread after the WSGI app has loaded."""
    global _CENTRAL_MAIN, _RUNTIME_START_THREAD
    owner = getattr(worker, "central_runtime_owner", None)
    if _render_worker() and (owner is None or owner.closed):
        raise RuntimeError("CENTRAL_WORKER_OWNER_REQUIRED")
    import central_wsgi

    _CENTRAL_MAIN = central_wsgi.central_main
    if os.environ.get("CENTRAL_AUTO_START_RUNTIME", "").strip().lower() != "false":
        raise RuntimeError("CENTRAL_GUNICORN_RUNTIME_AUTOSTART_NOT_DISABLED")

    for signal_name in ("SIGTERM", "SIGINT"):
        signal_number = getattr(signal, signal_name, None)
        if signal_number is None:
            continue
        original_handler = signal.getsignal(signal_number)
        if not callable(original_handler):
            raise RuntimeError("CENTRAL_GUNICORN_SIGNAL_HANDLER_UNAVAILABLE")

        def _handle_shutdown(signum, frame, _original=original_handler):
            _request_drain(_CENTRAL_MAIN)
            _original(signum, frame)

        signal.signal(signal_number, _handle_shutdown)

    # Gunicorn's own SIGTERM handler can already have stopped this worker
    # during a slow WSGI import, before our drain handler was installed.
    if getattr(worker, "alive", True) is False or _SHUTDOWN_REQUESTED_AT is not None:
        _request_drain(_CENTRAL_MAIN)
        return

    _RUNTIME_START_THREAD = threading.Thread(
        target=_start_central_runtime,
        args=(_CENTRAL_MAIN,),
        name="central-runtime-startup",
        daemon=True,
    )
    _RUNTIME_START_THREAD.start()


def worker_exit(server, worker):
    """Wait only for the remaining portion of the shared Render drain window."""
    global _SHUTDOWN_REQUESTED_AT
    central_main = _CENTRAL_MAIN
    if central_main is None:
        return
    if _SHUTDOWN_REQUESTED_AT is None:
        _request_drain(central_main)

    deadline = _SHUTDOWN_REQUESTED_AT + _DRAIN_WINDOW_SECONDS
    while not _DRAIN_COMPLETE.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        _DRAIN_COMPLETE.wait(min(0.1, remaining))

"""Disposable Unix-only Redis for the actual epoch Lua scripts. No host service.

Only via check_falcon_release_tree_offline.py --run redis-lua, redis-mounted or redis-lost.
Use Ubuntu amd64 redis-tools 8.0.5-1ubuntu0.1 and liblzf1 3.6-4build1
extracted below KIT/runtime. No installation, daemon, TCP, or Redis config.
"""
import base64
from contextlib import contextmanager
import json
import os
from pathlib import Path
import runpy
import socket
import subprocess
import sys
import time
from unittest.mock import patch

HERE = Path(__file__).resolve()
SOCK = "/tmp/cq-epoch.sock"


def require_lab():
    if (not __debug__ or not sys.flags.isolated or not sys.flags.dont_write_bytecode
            or HERE.parent.parent != Path("/tmp/cq-rehearsal-mount/release")):
        raise SystemExit("isolated release lab required")
    cold = runpy.run_path(str(HERE.with_name("run_falcon_epoch_cold_start_offline.py")))
    cold["require_disposable_mount"](Path("/data"))
    mounts = [row.split()[4] for row in Path("/proc/self/mountinfo").read_text().splitlines()]
    assert mounts.count("/tmp") == 1 and SOCK not in mounts
    for path in ("/kit/redis-server", "/kit/liblzf.so.1"):
        assert mounts.count(path) == 1 and os.statvfs(path).f_flag & os.ST_RDONLY
    return cold


def read_resp(stream):
    line = stream.readline(1024)
    assert line.endswith(b"\r\n"), "missing Redis response"
    prefix, value = line[:1], line[1:-2]
    if prefix == b"-":
        raise ValueError(value.split(b" ", 1)[0].decode("ascii"))
    if prefix == b"+":
        return value.decode("utf-8")
    if prefix == b":":
        return int(value)
    count = int(value)
    if count == -1:
        return None
    assert 0 <= count <= 4 * 1024**2
    if prefix == b"*":
        return [read_resp(stream) for _ in range(count)]
    assert prefix == b"$"
    data = stream.read(count)
    assert len(data) == count and stream.read(2) == b"\r\n"
    return data.decode("utf-8")


def frame(args):
    data = [f"*{len(args)}\r\n".encode()]
    for arg in args:
        raw = str(arg).encode()
        data.extend((f"${len(raw)}\r\n".encode(), raw, b"\r\n"))
    return b"".join(data)


def command(*args):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(4)
        connection.connect(SOCK)
        connection.sendall(frame(args))
        with connection.makefile("rb") as stream:
            return read_resp(stream)


@contextmanager
def server():
    assert not os.path.lexists(SOCK)
    proc = subprocess.Popen(
        ["/kit/redis-server", "--port", "0", "--unixsocket", SOCK, "--unixsocketperm", "700",
         "--daemonize", "no", "--dir", "/tmp", "--save", "", "--appendonly", "no",
         "--loglevel", "warning", "--maxmemory", "64mb", "--maxmemory-policy", "noeviction"],
        cwd="/tmp", env={"LD_LIBRARY_PATH": "/kit"}, stdin=subprocess.DEVNULL,
    )
    try:
        for _ in range(200):
            assert proc.poll() is None, "disposable Redis did not start"
            if Path(SOCK).is_socket():
                break
            time.sleep(.025)
        assert command("PING") == "PONG" and command("DBSIZE") == 0
        assert command("CONFIG", "GET", "port") == ["port", "0"]
        info = command("INFO", "server").splitlines()
        assert f"process_id:{proc.pid}" in info and "redis_version:8.0.5" in info
        print("REDIS_LOCAL version=8.0.5 tcp=off initial_keys=0", flush=True)
        yield
        assert proc.poll() is None
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)
                raise
        print("REDIS_EXIT", proc.returncode, flush=True)
    assert proc.returncode == 0


def encode(value):
    if isinstance(value, list):
        return [encode(item) for item in value]
    if isinstance(value, str):
        return base64.b64encode(value.encode()).decode("ascii")
    return value


def bridge(request, call):
    import httpx

    assert request.url.host == "example.invalid" and request.headers["Upstash-Encoding"] == "base64"
    args = json.loads(request.content)
    assert args[0] in ("SCAN", "EVAL_RO", "EVAL")
    return httpx.Response(200, json={"result": encode(call(*args))})


def reader(call):
    import httpx
    from upstash_redis import Redis
    from redis_bandwidth import install_redis_get_timeout

    client = Redis(url="https://example.invalid", token="synthetic", rest_retries=0, allow_telemetry=False)
    client._http._client.close()
    client._http._client = httpx.Client(transport=httpx.MockTransport(lambda req: bridge(req, call)))
    install_redis_get_timeout(client, timeout_seconds=4)
    return client


@contextmanager
def worker_connection():
    """Connect before the worker's offline guards. Expose only a fixed local channel."""
    require_lab()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(4)
        connection.connect(SOCK)
        with connection.makefile("rb") as stream:
            def call(*args):
                assert args[0] in ("SCAN", "EVAL_RO", "EVAL")
                connection.sendall(frame(args))
                return read_resp(stream)

            yield call


def scripts():
    import concurrent.futures
    import threading
    from falcon_paper_epoch_activation import _audit_empty_epoch_redis_namespace, EpochActivationError
    from redis_bandwidth import read_falcon_epoch_projection, submit_falcon_epoch_recovery_once

    epoch = "redis-lab-v1"
    prefix = "falcon:paper_epochs:" + epoch + ":"
    keys = [prefix + part for part in ("signals", "events")]
    signal = '[{"ação":"abertura"}]'
    event = '[{"resultado":"simulação"}]'
    empty = ["", "", signal, event, "0", "0"]

    def audit():
        with patch("falcon_paper_epoch_activation._redis_client_from_env", side_effect=lambda: reader(command)):
            return _audit_empty_epoch_redis_namespace(epoch)

    def cas(client, args):
        return submit_falcon_epoch_recovery_once(client, epoch_id=epoch, keys=keys, args=args)

    def sample(client):
        return read_falcon_epoch_projection(client, epoch, caller=__name__)

    assert audit()["status"] == "EMPTY"
    barrier = threading.Barrier(2, timeout=10)

    def race(index):
        client = reader(command)
        try:
            assert sample(client) == ("", "")
            barrier.wait()
            return cas(client, ["", "", signal + " " * index, event + " " * index, "0", "0"])
        finally:
            client.close()

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        result = list(pool.map(race, (0, 1)))
    assert sorted(result) == [0, 1]
    winner = result.index(1)
    pair = (signal + " " * winner, event + " " * winner)
    try:
        audit()
    except EpochActivationError as exc:
        assert str(exc) == "FALCON_PAPER_EPOCH_REDIS_NAMESPACE_NOT_EMPTY"
    else:
        raise AssertionError("occupied namespace certified empty")

    client = reader(command)
    try:
        assert sample(client) == pair and cas(client, empty) == 0
        for i in range(2):
            stale = list(pair)
            stale[i] += " "
            assert cas(client, [*stale, signal, event, "1", "1"]) == 0
            assert sample(client) == pair
        # The denial branch only changes events.
        updated = '[{"ação":"recusada"}]'
        assert cas(client, [*pair, "", updated, "1", "1"]) == 1
        pair = pair[0], updated
        assert sample(client) == pair
        for key in keys:
            assert command("PEXPIRE", key, 60000) == 1
            assert cas(client, [*pair, signal, event, "1", "1"]) == 0
            try:
                sample(client)
            except ValueError:
                pass
            else:
                raise AssertionError("accepted expiring keys")
            assert command("PTTL", key) > 0 and command("PERSIST", key) == 1
            assert sample(client) == pair
        print("LUA pair_verified=1 stale=2 ttl=2 single_winner=1 denied_append=1 occupied_rejected=1")
    finally:
        client.close()

    for index in range(2):
        other = "wrongtype-" + str(index)
        bad = [key.replace(epoch, other) for key in keys]
        assert command("LPUSH", bad[index], "bad") == 1
        for op in ("read", "write"):
            client = reader(command)
            try:
                if op == "read":
                    read_falcon_epoch_projection(client, other, caller=__name__)
                else:
                    submit_falcon_epoch_recovery_once(client, epoch_id=other, keys=bad, args=empty)
            except ValueError as exc:
                assert "WRONGTYPE" in str(exc)
            else:
                raise AssertionError("accepted wrong key type")
            finally:
                client.close()
        assert command("LRANGE", bad[index], 0, -1) == ["bad"]
        assert command("EXISTS", bad[1 - index]) == 0
    print("LUA wrongtype_rejected=4 partial_writes=0")


def main():
    cold = require_lab()
    assert not list(Path("/data").iterdir())
    assert sys.argv[1:] in ([], ["--mounted"], ["--lost"])
    mounted = bool(sys.argv[1:])
    sentinels = ["falcon:signals", "falcon:events", "falcon:paper_epochs:foreign:signals",
                 "falcon:paper_epochs:foreign:events"]
    with server():
        for key in sentinels:
            assert command("SET", key, key, "NX") == "OK"
        if mounted:
            mode = "--redis-lost" if sys.argv[1:] == ["--lost"] else "--redis-mounted"
            subprocess.run([sys.executable, "-I", "-B", cold["__file__"], mode],
                           check=True, timeout=420)
            prefix = "falcon:paper_epochs:" + cold["EPOCH"] + ":"
            keys = [prefix + part for part in ("signals", "events")]
            assert command("DBSIZE") == len(sentinels) + 2
            saved = json.loads(Path("/data/synthetic-redis.json").read_bytes())
            for key in keys:
                assert command("GET", key) == saved[key] and command("PTTL", key) == -1
            assert len(json.loads(saved[keys[0]])) == 1
            assert [e["event_type"] for e in json.loads(saved[keys[1]])].count("SIGNAL") == 1
            # Two event-only denials and one accepted projection, even with a lost ACK.
            count, = [row for row in command("INFO", "commandstats").splitlines()
                      if row.startswith("cmdstat_eval:")]
            assert count.startswith("cmdstat_eval:calls=3,"), count
            receipt = Path("/data/paper_epochs") / cold["EPOCH"] / "paper_opening_receipt.json"
            assert json.loads(receipt.read_bytes())["status"] == "VERIFIED"
            print("LUA_RUNTIME signal=1 event_signal=1 persistent=2 matched=2 eval=3 receipt=VERIFIED")
        else:
            sys.path.insert(0, str(HERE.parents[1]))
            scripts()
        assert command("MGET", *sentinels) == sentinels
        print("UNTOUCHED legacy=2 foreign=2")


if __name__ == "__main__":
    main()

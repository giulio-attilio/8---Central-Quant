"""Compare offline Falcon test inputs to a local Git commit. No application imports.

Run from the repository root with python -I -B. Capture --lab only in the
read-only, prefiltered Linux rehearsal mount. Then --commit FULL_SHA --expect
LAB_SHA256 checks the selected path/blob set (not a deployment/readiness check).
For commit comparisons also require --expect-tree FULL_TREE_OID, taken from
the reviewed preview. This binds every file, including the checker itself.
--project-autocrlf is a preview for a clean index with core.autocrlf=true.
With that option --expect compares the projected digest, not the Windows bytes.
On Windows add --wsl-venv /home/USER/.../venv --run CASE to --commit,
--worktree (exact local bytes, no line ending conversion), or --project-autocrlf
with --expect. Runs one listed case on Ubuntu in a fresh
read-only tmpfs, not the checkout. No application code runs before verification.
It is not evidence of a commit. It never stages, writes objects or calls filters.
The lab excludes the verifier itself, docs, infrastructure and state. The
full-tree preview takes all unselected paths unchanged from HEAD, except
the verifier. It never reads the contents of those other unselected blobs.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

CHECKER = "tests/check_falcon_release_tree_offline.py"
RUNNERS = {"tests/run_gunicorn_handoff_offline.py", "tests/run_falcon_epoch_crash_offline.py",
           "tests/run_falcon_epoch_redis_offline.py"}
AUDIT = "tools/falcon_epoch_activation_evidence.py"
DATA = {"requirements.txt", "runtime.txt", "watchlist.json"} | {
    f"watchlists/{name}.json" for name in ("cobra", "donkey", "falcon", "meme", "predator", "trendpro", "turtle")
}
REQUIRED = DATA | RUNNERS | {
    AUDIT,
    "central_wsgi.py", "gunicorn.conf.py", "main.py", "bots/falcon.py",
    "outcome_evaluator.py", "paper_executor_integrated.py", "paper_lifecycle.py",
    "tests/run_falcon_epoch_cold_start_offline.py", "tests/run_falcon_pilot_minimal_offline.py",
}


def selected(path):
    if path == CHECKER:
        return False
    if path in DATA:
        return True
    if not path.lower().endswith(".py"):
        return False
    if not re.fullmatch(r"(?:(?:bots|tests|tests/helpers|tools)/)?[a-zA-Z0-9_][a-zA-Z0-9_.-]*\.py", path):
        raise ValueError("unexpected source path")
    if re.search(r"credential|password|secret|token|api_key|private_key", path, re.I):
        raise ValueError("sensitive name")
    return True


def git(*args, stdin=None):
    env = {k: os.environ[k] for k in ("PATH", "SystemRoot") if k in os.environ}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_NO_LAZY_FETCH="1",
               GIT_NO_REPLACE_OBJECTS="1", GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0",
               GIT_ALLOW_PROTOCOL="")
    return subprocess.check_output(["git", "--no-pager", *args], env=env, input=stdin,
                                   stderr=subprocess.DEVNULL, timeout=30)


def tree(sha, *, complete=False):
    if not re.fullmatch(r"[0-9a-f]{40}", sha) or git("cat-file", "-t", sha).strip() != b"commit":
        raise ValueError("full local commit required")
    result = {}
    for row in git("ls-tree", "-r", "-z", "--full-tree", sha).split(b"\0"):
        if not row:
            continue
        meta, raw = row.split(b"\t", 1)
        path = raw.decode()
        if complete or selected(path):
            mode, kind, oid = meta.decode().split()
            if (path in result or (mode, kind) != ("100644", "blob")
                    or not re.fullmatch(r"[0-9a-f]{40}", oid)):
                raise ValueError("unexpected mode")
            result[path] = oid
    return result


def release_tree_oid(entries):
    """Git SHA-1 tree for this project's regular, non-executable files. No writes."""
    root = {}
    seen = {}
    for path, oid in entries.items():
        node = root
        parts = path.split("/")
        for index, name in enumerate(parts):
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", name) or name.lower() in (".", "..", ".git"):
                raise ValueError("unsupported release path")
            folded = (id(node), name.lower())
            if seen.setdefault(folded, name) != name:
                raise ValueError("release path collision")
            if index == len(parts) - 1:
                if name in node or not re.fullmatch(r"[0-9a-f]{40}", oid):
                    raise ValueError("invalid release file")
                node[name] = bytes.fromhex(oid)
            else:
                node = node.setdefault(name, {})
                if not isinstance(node, dict):
                    raise ValueError("file shadows directory")

    def encode(folder):
        records = []
        for name, child in folder.items():
            directory = isinstance(child, dict)
            key = name.encode("ascii")
            value = encode(child) if directory else child
            records.append((key + (b"/" if directory else b""),
                            (b"40000 " if directory else b"100644 ") + key + b"\0" + value))
        payload = b"".join(record for _, record in sorted(records))
        return hashlib.sha1(b"tree %d\0" % len(payload) + payload).digest()

    return encode(root).hex()


def checked_tree_oid(sha, entries):
    # Refuse any layout (including explicit empty trees) not represented here.
    oid = git("rev-parse", "--verify", sha + "^{tree}").decode("ascii").strip()
    if oid != release_tree_oid(entries):
        raise ValueError("unverified base tree")
    return oid


def blob(data):
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def stable_read(info, before, after, final, length):
    # Windows may expose different ctime semantics via lstat and fstat.
    # Compare each clock to itself and still verify identity across both APIs.
    return (
        all(os.path.samestat(info, s) and s.st_size == length
            and s.st_mtime_ns == info.st_mtime_ns and s.st_nlink == info.st_nlink
            and s.st_mode == info.st_mode for s in (info, before, after, final))
        and info.st_ctime_ns == final.st_ctime_ns
        and before.st_ctime_ns == after.st_ctime_ns
        and (os.name == "nt" or info.st_ctime_ns == before.st_ctime_ns)
    )


def snapshot(paths, *, lab=False, text_only=False, contents=None):
    raw, lf = {}, {}
    for path in paths:
        file = Path(path)
        for part in (*reversed(file.parents), file):
            info = part.lstat()
            if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise ValueError("reparse point")
            if not (stat.S_ISREG if part == file else stat.S_ISDIR)(info.st_mode):
                raise ValueError("unsafe source")
        if lab and not os.statvfs(file).f_flag & os.ST_RDONLY:
            raise ValueError("writable lab input")
        # The read-only Linux export shares regular files across sandbox runs.
        if info.st_size > 16 * 1024 * 1024 or (not lab and info.st_nlink != 1):
            raise ValueError("unexpected size or link count")
        with file.open("rb") as source:
            before = os.fstat(source.fileno())
            if not os.path.samestat(info, before):
                raise ValueError("replaced source")
            data = source.read(info.st_size + 1)
            after = os.fstat(source.fileno())
        if not stable_read(info, before, after, file.lstat(), len(data)):
            raise ValueError("unstable source")
        if text_only:
            decoded = data.decode("utf-8")
            if any(ord(c) < 32 and c not in "\n\t\r\f\b\x1b" for c in decoded):
                raise ValueError("non-text input")
            remainder = decoded.replace("\r\n", "")
            if "\r" in remainder or ("\r\n" in decoded and "\n" in remainder):
                raise ValueError("mixed line endings")
        raw[path] = blob(data)
        lf[path] = blob(data.replace(b"\r\n", b"\n"))
        if contents is not None:
            contents[path] = data
    return raw, lf


def digest(entries):
    if len(entries) != len({name.casefold() for name in entries}):
        raise ValueError("case collision")
    rows = "".join(f"{path}\0{entries[path]}\n" for path in sorted(entries))
    return hashlib.sha256(rows.encode("ascii")).hexdigest()


def project_autocrlf(base, raw, lf):
    """Preview reviewed inputs, keeping indexed CRLF intact."""
    if git("diff", "--cached", "--no-ext-diff", "--no-textconv", "--name-only", "-z", "HEAD"):
        raise ValueError("staged changes")
    paths = b"".join(p.encode("ascii") + b"\0" for p in sorted(raw))
    attrs = ("filter", "ident", "text", "eol", "crlf", "working-tree-encoding")
    values = git("check-attr", "-z", "--stdin", *attrs, stdin=paths).split(b"\0")
    if (len(values) != 3 * len(raw) * len(attrs) + 1
            or any(value != b"unspecified" for value in values[2::3])):
        raise ValueError("unreviewed conversion rules")
    # Only compare in-memory hashes. Never ask Git to read source paths
    # through a configured clean filter. No renormalization of indexed CRLF.
    indexed = {}
    names = sorted(base)
    for start in range(0, len(names), 80):
        rows = git("ls-files", "-z", "--stage", "--eol", "--cached", "--", *names[start:start + 80])
        for row in rows.split(b"\0"):
            if row:
                stage, flags, name = row.split(b"\t", 2)
                path = name.decode("ascii")
                if (path in indexed or path not in base
                        or stage.split() != [b"100644", base[path].encode("ascii"), b"0"]):
                    raise ValueError("unexpected index entry")
                indexed[path] = flags.split()[:2]
    if set(indexed) != set(base):
        raise ValueError("index mismatch")
    projected = {}
    for path, oid in raw.items():
        eol, work = indexed.get(path, (b"i/none", None))
        if eol not in (b"i/lf", b"i/none", b"i/crlf"):
            raise ValueError("nonstandard indexed text")
        # autocrlf=true preserves existing CRLF blobs on ordinary edits.
        # Require both Git and the validated snapshot to still report CRLF;
        # a deliberate EOL conversion needs separate review.
        if eol == b"i/crlf" and (work != b"w/crlf" or oid == lf[path]):
            raise ValueError("indexed CRLF conversion")
        projected[path] = oid if eol == b"i/crlf" else lf[path]
    return projected


def laboratory():
    root = Path.cwd()
    if str(root) != "/tmp/cq-rehearsal-mount/release" or not os.statvfs(root).f_flag & os.ST_RDONLY:
        raise ValueError("not in read-only rehearsal")
    paths = set()
    for folder, dirs, files in os.walk(".", onerror=fail):
        if any((Path(folder) / d).is_symlink() or d.startswith(".") for d in dirs):
            raise ValueError("unexpected directory")
        for name in files:
            path = (Path(folder) / name).as_posix()
            if path == CHECKER:
                continue
            if not selected(path):
                raise ValueError("unexpected lab input")
            paths.add(path)
    return snapshot(paths, lab=True)


LAUNCH = {
    "redis-lua": ("run_falcon_epoch_redis_offline.py",),
    "redis-mounted": ("run_falcon_epoch_redis_offline.py", "--mounted"),
    "redis-lost": ("run_falcon_epoch_redis_offline.py", "--lost"),
    "direct": ("run_falcon_epoch_cold_start_offline.py",),
    "mounted": ("run_falcon_epoch_cold_start_offline.py", "--mounted"),
    "disabled-scanner": ("run_falcon_epoch_cold_start_offline.py", "--disabled-scanner"),
    "handoff": ("run_gunicorn_handoff_offline.py", "--epoch-handoff"),
    "stop": ("run_gunicorn_handoff_offline.py", "--epoch-stop"),
    "stop-interrupted": ("run_gunicorn_handoff_offline.py", "--stop-interrupted"),
    "cancel-before-cycle": ("run_gunicorn_handoff_offline.py", "--epoch-cancel"),
    "cancel-import": ("run_gunicorn_handoff_offline.py", "--cancel-import"),
    "cancel-routers": ("run_gunicorn_handoff_offline.py", "--cancel-routers"),
    "stop-waiting": ("run_gunicorn_handoff_offline.py", "--stop-waiting"),
    "stop-loading": ("run_gunicorn_handoff_offline.py", "--stop-loading"),
    "bootstrap": ("run_gunicorn_bootstrap_offline.py",),
    "http-auth": ("run_falcon_pilot_minimal_offline.py", "--personal-http-auth"),
    "local-risk": ("run_falcon_pilot_minimal_offline.py", "--main-inprocess-risk-dispatch"),
    "registry-writers": ("run_falcon_pilot_minimal_offline.py", "--registry-writers"),
    "persistence-locks": ("run_falcon_pilot_minimal_offline.py", "--persistence-locks"),
    "dormant-startup": ("run_falcon_pilot_minimal_offline.py", "--c3-dormant-startup"),
    "source-anchor": ("run_falcon_pilot_minimal_offline.py", "--c3-source-anchor"),
    "execution-safety": ("run_falcon_pilot_minimal_offline.py", "--personal-execution-safety"),
    "lifecycle": ("run_falcon_pilot_minimal_offline.py", "--personal-lifecycle-completeness"),
    "pilot-ae": ("test_falcon_pilot_minimal_ae_offline.py",),
    "notifications": ("run_falcon_pilot_minimal_offline.py", "--telegram-notification-policy"),
    "snapshot": ("run_falcon_pilot_minimal_offline.py", "--position-snapshot-reuse"),
    "registry-sync": ("run_falcon_pilot_minimal_offline.py", "--registry-sync"),
    "observation": ("run_falcon_pilot_minimal_offline.py", "--falcon-lifecycle-projection"),
    "static-runtime": ("run_falcon_pilot_minimal_offline.py", "--static-runtime"),
    "timeline-tail": ("run_falcon_pilot_minimal_offline.py", "--decision-timeline-tail-reader"),
    "mode-defaults": ("run_falcon_pilot_minimal_offline.py", "--trading-mode-defaults"),
    "identity": ("run_falcon_pilot_minimal_offline.py", "--falcon-signal-identity"),
    "epoch": ("run_falcon_pilot_minimal_offline.py", "--falcon-paper-epoch"),
    "activation": ("run_falcon_pilot_minimal_offline.py", "--falcon-paper-epoch-activation"),
    "integration": ("run_falcon_pilot_minimal_offline.py", "--falcon-paper-epoch-integration"),
    "guard": ("run_falcon_pilot_minimal_offline.py", "--paper-integrated-disk-guard"),
    "sdk": ("run_falcon_pilot_minimal_offline.py", "--upstash-sdk-contract"),
    "redis-timeout": ("run_falcon_pilot_minimal_offline.py", "--personal-position-read-fail-closed"),
    "events-redis": ("run_falcon_pilot_minimal_offline.py", "--falcon-events-redis"),
    "management": ("run_falcon_pilot_minimal_offline.py", "--falcon-management-safety"),
    "outbox": ("run_falcon_pilot_minimal_offline.py", "--falcon-epoch-lifecycle-outbox"),
    "race": ("run_falcon_epoch_cold_start_offline.py", "--race"),
    "ack-events": ("run_falcon_epoch_cold_start_offline.py", "--ack-loss-events"),
    "ack-signals": ("run_falcon_epoch_cold_start_offline.py", "--ack-loss-signals"),
    "lost": ("run_falcon_epoch_cold_start_offline.py", "--lost-projection"),
    "pair-timeout": ("run_falcon_epoch_cold_start_offline.py", "--timeout-events"),
    "pair-denied": ("run_falcon_epoch_cold_start_offline.py", "--fail-signals"),
    **{case: ("run_falcon_epoch_crash_offline.py", case) for case in (
        "normal-race", "confirm-race", "confirm-loss", "confirm-timeout", "confirm-local",
        "confirm-crash", "confirm-prefix",
        "capture-staged", "capture-saved",
        "prepared", "prepared-controls", "manifest", "manifest-controls", "manifest-boot",
        "manifest-boot-control", "scan-control", "scan-position", "scan-signals", "scan-redis-race",
        "scan-position-unconfirmed", "scan-reply-lost", "scan-reply-mutated",
        "scan-redis-missing", "scan-redis-timeout", "scan-redis-late-loss", "scan-redis-denied",
        "scan-redis-crash", "scan-redis-save-failed",
        "solo-evaluated", "scan-events", "scan-seen", "solo-closed", "opening-proof", "opening-http",
        "jsonl-denial-half", "jsonl-denial-over", "jsonl-denial-staged", "jsonl-denial-replaced",
        "jsonl-lifecycle-staged", "jsonl-lifecycle-replaced", "jsonl-outcome-staged", "jsonl-outcome-replaced",
        "overlap-locked", "framing-http", "quotes", "receipt-only", "first-receipt",
        "readers", "missing-readers", "mixed-readers", "slow-lifecycle",
        "receipt-unconfirmed",
        "integrity", "proof", "probe-evaluated", "probe-outcome-log", "probe-stats",
        "solo-stats", "solo-outcome-log", "idle-evaluated", "idle-outcome-log",
        "scan-entry", "scan-integrity", "position", "seen", "entry", "marker-gap", "opening-gap", "receipt-gap",
        "trailing", "trail-saved", "trail-first", "trail-last", "solo-lifecycle",
    )},
}


REVIEW_TESTS = {
    # Together with "management", cover --personal-execution-safety in
    # bounded processes. Keep the original combined case available too.
    "safety-entry": (
        "test_falcon_real_pilot_preflight_fail_closed_v1.py",
        "test_falcon_initial_stop_failure_containment_v1.py",
        "test_broker_managed_entry_cancel_v1.py",
        "test_broker_entry_fill_stop_sizing_v1.py",
    ),
    "safety-order": (
        "test_account_client_order_writer_contract_v1.py",
        "test_bingx_ccxt_stop_readback_contract_v1.py",
        "test_real_close_reconciliation_v11.py",
        "test_broker_finite_numeric_inputs_v1.py",
    ),
    "safety-risk": (
        "test_falcon_positions_read_fail_closed_v1.py",
        "test_live_central_risk_gate_fail_closed_v1.py",
        "test_live_position_reconciliation_risk_gate_v1.py",
        "test_disaster_stop_fallback_route_auth_v1.py",
        "test_auto_real_execution_bridge_route_auth_v1.py",
    ),
    "risk-contracts": ("test_executive_policy_snapshot_reuse_v1.py",
                       "test_falcon_single_live_execution_path_v1.py", "test_static_risk_gate_v1.py"),
    "startup-audit": ("test_startup_disk_forensics.py", "test_timeline_single_writer.py"),
}


def commit_bytes(entries):
    """Read only the selected blobs, without smudge, filters, or checkout."""
    objects = b"".join(oid.encode("ascii") + b"\n" for oid in entries.values())
    data = git("cat-file", "--batch", stdin=objects)
    offset = 0
    result = {}
    for path, oid in entries.items():
        end = data.index(b"\n", offset)
        name, kind, size = data[offset:end].split()
        if kind != b"blob" or name.decode() != oid or not 0 <= int(size) <= 16 * 1024 * 1024:
            raise ValueError("invalid git blob")
        offset = end + 1 + int(size)
        result[path] = data[end + 1:offset]
        if data[offset:offset + 1] != b"\n" or blob(result[path]) != oid:
            raise ValueError("unverified git blob")
        offset += 1
    if offset != len(data):
        raise ValueError("unexpected git objects")
    return result


def run_wsl(venv, case, expected, target, contents, kit):
    """No source paths exposed to the isolated worker. Binary pipe, no staging directory."""
    if os.name != "nt" or not sys.flags.no_site or not __debug__:
        raise ValueError("requires Windows -I -B -S")
    packet = bytearray()
    for name in sorted(target):
        payload = contents[name]
        if blob(payload) != target[name]:
            payload = payload.replace(b"\r\n", b"\n")
        if blob(payload) != target[name]:
            raise ValueError("projection mismatch")
        packet.extend(f"{name} {len(payload)}\n".encode("ascii"))
        packet.extend(payload)
    env = {k: os.environ[k] for k in ("PATH", "SystemRoot")}
    wsl = os.path.join(env["SystemRoot"], "System32", "wsl.exe")
    cmd = [wsl, "-d", "Ubuntu", "--exec", "/usr/bin/env", "-i", "PATH=/usr/bin:/bin",
           "LANG=C.UTF-8", "/usr/bin/python3", "-I", "-B", "-S", CHECKER,
           "--receive", venv, "--run", case, "--expect", expected]
    if kit:
        cmd.extend(["--redis-kit", kit])
    return subprocess.run(cmd, input=packet, env=env, timeout=620).returncode


# Extracted Ubuntu amd64 files, not a host service or a client configuration.
# Pass immutable copies of only these two exact binaries to the isolated lab.
REDIS_KIT = (
    ("bin/redis-check-rdb", "redis-server", "0f3f5d696b7dabd9af484c2d8844dbb0c9bc7722ddf794f63b911a9795509293"),
    ("lib/x86_64-linux-gnu/liblzf.so.1.5", "liblzf.so.1", "9cc7fb28a96b1025e3713e5e3b30cd8493b7c142cf4a0452d11bff40ef1890e0"),
)


def attach_redis_kit(kit, base, args, descriptors):
    root = Path(kit)
    if (root.parent != Path("/home", base.parts[2], ".cache")
            or not re.fullmatch(r"cq-paper-redis\.[A-Za-z0-9]{8}", root.name)
            or root.resolve(strict=True) != root):
        raise ValueError("unexpected kit directory")
    for rel, name, expected in REDIS_KIT:
        file = root / "runtime/usr" / rel
        if file.resolve(strict=True) != file or not file.is_file():
            raise ValueError("invalid kit file")
        with file.open("rb") as handle:
            data = handle.read(4 * 1024**2)
        if hashlib.sha256(data).hexdigest() != expected:
            raise ValueError("unexpected kit digest")
        fd = os.memfd_create("cq-redis")
        descriptors.append(fd)
        if os.write(fd, data) != len(data):
            raise ValueError("short write")
        os.lseek(fd, 0, os.SEEK_SET)
        args.extend(["--perms", "0555", "--ro-bind-data", str(fd), "/kit/" + name])


def receive(venv, case, expected, kit):
    """Run only on Linux, outside bwrap. Do not import application modules."""
    if (sys.platform != "linux" or not sys.flags.no_site or not __debug__
            or not re.fullmatch(r"/home/[A-Za-z0-9_-]+/[A-Za-z0-9_./-]+/venv", venv)
            or any(part in (".", "..", "") for part in venv.split("/")[1:])):
        raise ValueError("invalid environment")
    base = Path(venv)
    if base.resolve(strict=True) != base:
        raise ValueError("unexpected venv link")
    python = base / "bin/python"
    real = python.resolve(strict=True)
    installation = real.parent.parent
    # Re-create uv's version alias without mounting a home directory or uv cache.
    alias = installation.parent / "cpython-3.11-linux-x86_64-gnu"
    if (installation.name != "cpython-3.11.9-linux-x86_64-gnu"
            or installation.parent != Path("/home", base.parts[2], ".local/share/uv/python")
            or real != installation / "bin/python3.11" or alias.resolve(strict=True) != installation):
        raise ValueError("unexpected interpreter")
    lab = "/tmp/cq-rehearsal-mount/release"
    args = ["/usr/bin/bwrap", "--unshare-all", "--die-with-parent", "--new-session",
            "--ro-bind", "/usr", "/usr", "--symlink", "usr/lib", "/lib",
            "--symlink", "usr/lib64", "/lib64", "--symlink", "usr/bin", "/bin",
            "--ro-bind", "/etc/ld.so.cache", "/etc/ld.so.cache",
            "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/data",
            "--ro-bind", venv, venv, "--ro-bind", str(installation), str(installation),
            "--symlink", installation.name, str(alias), "--tmpfs", lab,
            "--ro-bind", str(Path(__file__).resolve()), "/tmp/cq-check.py"]
    incoming = sys.stdin.buffer
    inventory = {}
    total = 0
    descriptors = []
    try:
        while header := incoming.readline(512):
            if not header.endswith(b"\n"):
                raise ValueError("invalid frame")
            name, size = header.decode("ascii").strip().split(" ")
            total += int(size)
            if (not selected(name) or name in inventory or not size.isdigit() or int(size) > 16 * 1024**2
                    or total > 128 * 1024**2 or len(inventory) >= 2048):
                raise ValueError("unreviewed input")
            packet = incoming.read(int(size))
            if len(packet) != int(size):
                raise ValueError("truncated frame")
            inventory[name] = blob(packet)
            fd = os.memfd_create("cq-offline")
            descriptors.append(fd)
            if os.write(fd, packet) != len(packet):
                raise ValueError("short write")
            os.lseek(fd, 0, os.SEEK_SET)
            args.extend(["--file", str(fd), lab + "/" + name])
        if REQUIRED - inventory.keys() or digest(inventory) != expected:
            raise ValueError("unverified stream")
        if kit:
            attach_redis_kit(kit, base, args, descriptors)
        args.extend(["--tmpfs", lab + "/daily_history", "--remount-ro", lab,
                     "--chdir", lab, str(python), "-I", "-B", "-S", "/tmp/cq-check.py",
                     "--lab", "--expect", expected, "--run", case])
        env = dict(PATH="/usr/bin:/bin", LANG="C.UTF-8", OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1")
        return subprocess.run(args, env=env, pass_fds=descriptors, stdin=subprocess.DEVNULL,
                              timeout=600).returncode
    finally:
        for fd in descriptors:
            os.close(fd)


def start_checked_case(case):
    if not sys.flags.no_site or not __debug__:
        raise SystemExit("release-check: refused interpreter")
    if Path("/proc/1/comm").read_text().strip() != "bwrap":
        raise SystemExit("release-check: refused namespace")
    if Path("/mnt/c").exists() or Path(".env").exists() or list(Path("/data").iterdir()):
        raise SystemExit("release-check: refused nonempty or exposed data")
    if (set(os.environ) - {"PATH", "LANG", "LC_CTYPE", "OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "PWD"}
            or os.environ.get("PWD") != str(Path.cwd())):
        raise SystemExit("release-check: refused environment")
    mounts = Path("/proc/self/mountinfo").read_text().splitlines()
    for target in ("/", "/data", str(Path.cwd())):
        rows = [line for line in mounts if line.split()[4] == target]
        if len(rows) != 1 or " - tmpfs tmpfs " not in rows[0]:
            raise SystemExit("release-check: refused mount " + target)
    interfaces = Path("/proc/net/dev").read_text().splitlines()[2:]
    if [line.partition(":")[0].strip() for line in interfaces] != ["lo"]:
        raise SystemExit("release-check: refused network")
    # With -S, inspect dist-info in the venv explicitly; do not import packages
    # or execute site startup hooks merely to learn their versions.
    from importlib import metadata
    library = Path(sys.executable).parents[1] / "lib/python3.11/site-packages"
    expected = {"flask": "3.1.3", "gunicorn": "26.2.0", "requests": "2.34.2",
                "pandas": "3.0.6", "numpy": "2.4.6", "ccxt": "4.5.88", "upstash-redis": "1.9.0"}
    versions = {}
    for dist in metadata.distributions(path=[str(library)]):
        name = dist.name.lower().replace("_", "-")
        if name in expected:
            if name in versions:
                raise SystemExit("release-check: duplicate dependency")
            versions[name] = dist.version
    if sys.version_info[:3] != (3, 11, 9) or versions != expected:
        raise SystemExit("release-check: unexpected rehearsal dependencies")
    print(json.dumps({"python": "3.11.9", "dependencies": versions}, sort_keys=True), flush=True)
    print("VERIFIED_OFFLINE_CASE", case, flush=True)
    if case in REVIEW_TESTS:
        # Fresh venv interpreter, as for other cases. Reuse the pilot's
        # offline guards without running its default test selection.
        guarded = (
            "import runpy,sys; "
            "g = runpy.run_path('tests/run_falcon_pilot_minimal_offline.py'); "
            "sys.exit(g['pytest'].main(['-q','-p','no:cacheprovider',*sys.argv[1:]]))"
        )
        os.execv(sys.executable, [sys.executable, "-I", "-B", "-c", guarded,
                                  *("tests/" + name for name in REVIEW_TESTS[case])])
    runner, *options = LAUNCH[case]
    os.execv(sys.executable, [sys.executable, "-I", "-B", "tests/" + runner, *options])


def fail(error):
    raise SystemExit("release-check: refused (" + type(error).__name__ + ")")


def main():
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = cli.add_mutually_exclusive_group(required=True)
    mode.add_argument("--lab", action="store_true")
    mode.add_argument("--worktree", action="store_true", help="HEAD sources plus reviewed runners and evidence audit")
    mode.add_argument("--project-autocrlf", action="store_true",
                      help="diagnostic preview for autocrlf=true only; never a commit comparison")
    mode.add_argument("--commit")
    mode.add_argument("--receive", help=argparse.SUPPRESS)
    cli.add_argument("--redis-kit", help="WSL cache of pinned Ubuntu binaries for disposable Redis selectors")
    cli.add_argument("--wsl-venv", help="absolute path of the isolated Linux rehearsal venv")
    cli.add_argument("--run", choices=sorted(LAUNCH.keys() | REVIEW_TESTS.keys()),
                     help="execute one digest-pinned offline case")
    cli.add_argument("--expect", help="exact digest from the trusted lab (required with --commit)")
    cli.add_argument("--expect-tree", help="full reviewed Git tree OID (required with --commit)")
    args = cli.parse_args()
    options = [token.partition("=")[0] for token in sys.argv[1:] if token.startswith("--")]
    if len(options) != len(set(options)):
        cli.error("options must be specified only once")
    if not sys.flags.isolated or not sys.dont_write_bytecode:
        cli.error("use -I -B")
    if args.commit is not None and not (args.expect and args.expect_tree):
        cli.error("--commit requires --expect and --expect-tree")
    if args.expect_tree is not None and (
        not (args.commit or args.project_autocrlf) or not re.fullmatch("[0-9a-f]{40}", args.expect_tree)
    ):
        cli.error("--expect-tree requires --commit or --project-autocrlf and a full tree OID")
    if args.expect is not None and not re.fullmatch("[0-9a-f]{64}", args.expect):
        cli.error("invalid digest")
    if args.run and not args.expect:
        cli.error("--run requires --expect")
    uses_kit = args.run in ("redis-lua", "redis-mounted", "redis-lost") and not args.lab
    if uses_kit != bool(args.redis_kit):
        cli.error("--redis-kit must accompany exactly the disposable Redis selectors")
    if args.wsl_venv is not None and not (args.run and (args.commit or args.worktree or args.project_autocrlf)):
        cli.error("--wsl-venv requires a commit, exact worktree or autocrlf preview and a listed case")
    if args.receive is not None:
        if not args.run:
            cli.error("missing case")
        return receive(args.receive, args.run, args.expect, args.redis_kit)
    if args.run and not args.lab and not args.wsl_venv:
        cli.error("missing --wsl-venv")
    contents = {} if args.wsl_venv else None
    lf = preview = None
    whole = None
    if args.lab:
        raw, lf = laboratory()
    else:
        if git("rev-parse", "--show-prefix").strip():
            raise ValueError("run from repository root")
        if args.worktree or args.project_autocrlf:
            head = git("rev-parse", "HEAD").decode().strip()
            base = tree(head)
            names = set(base) | RUNNERS | {AUDIT}
            extra = git("ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", ":(icase)*.py")
            if set(extra.decode().split("\0")) - names - {"", CHECKER}:
                raise ValueError("unreviewed source")
            raw, lf = snapshot(names, text_only=args.project_autocrlf or args.run is not None, contents=contents)
            if args.project_autocrlf:
                whole = tree(head, complete=True)
                checked_tree_oid(head, whole)
                # Include the exact verifier in the release but never mount
                # it as application input or change the lab's selected hash.
                checker_raw, checker_lf = snapshot([CHECKER], text_only=True)
                tracked = {name: whole[name] for name in (*base, CHECKER) if name in whole}
                preview = project_autocrlf(tracked, raw | checker_raw, lf | checker_lf)
                whole.update(preview)
                preview.pop(CHECKER)
            if git("rev-parse", "HEAD").decode().strip() != head:
                raise ValueError("HEAD changed")
        else:
            whole = tree(args.commit, complete=True)
            checked_tree_oid(args.commit, whole)
            raw = {path: oid for path, oid in whole.items() if selected(path)}
    actual = digest(raw)
    report = {"files": len(raw), "missing_required": len(REQUIRED - raw.keys()), "exact": actual}
    if whole is not None:
        report.update(release_tree=release_tree_oid(whole), release_files=len(whole))
        if args.expect_tree is not None:
            report["release_tree_matches"] = report["release_tree"] == args.expect_tree
        if args.commit:
            report["checked_commit"] = args.commit
    if args.worktree:
        report["base_commit"] = head
    if lf is not None:
        report.update(lf_diagnostic=digest(lf), crlf_files=sum(raw[k] != lf[k] for k in raw))
    if args.expect is not None and preview is None:
        report["identical"] = actual == args.expect
    if preview is not None:
        report.update(preview_autocrlf_true=digest(preview), base_commit=head,
                      preview_changed=sum(raw[k] != preview[k] for k in raw))
        if args.expect is not None:
            report["preview_matches"] = report["preview_autocrlf_true"] == args.expect
    print(json.dumps(report, sort_keys=True), flush=True)
    if (report["missing_required"] or report.get("identical") is False
            or report.get("preview_matches") is False or report.get("release_tree_matches") is False):
        return 1
    if args.run:
        if args.lab:
            start_checked_case(args.run)
        if args.commit:
            contents = commit_bytes(raw)
        return run_wsl(args.wsl_venv, args.run, args.expect, preview if preview is not None else raw,
                       contents, args.redis_kit)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, subprocess.SubprocessError, AttributeError) as exc:
        fail(exc)

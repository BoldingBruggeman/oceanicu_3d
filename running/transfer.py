"""transfer.py -- push finished chunks from the HPC to bb-server1.

Runs on the HPC's LOGIN NODE only: compute nodes have no outbound network,
so a chunk can't push its own files. Instead chunk_runner.py leaves a
request file when a chunk finishes with exit 0 (write_request), and a
login-node cron (`oceanicu-experiments transfer --pending-requests`, every
3 hours) pushes exactly those chunks (process_requests). The same copy
routine (transfer_experiment) also serves the queued one-off
`oceanicu-experiments transfer --experiment-id ...` for runs that finished
before this existed.

Requests are only written when $OCEANICU_EXPERIMENT_ROOT_BASE/transfer_requests/
exists -- creating that folder is the switch that turns the feature on.

Destination: $OCEANICU_TRANSFER_DEST (default bb-server1:/data/OceanICU/DTU),
mirroring the path relative to OCEANICU_EXPERIMENT_ROOT_BASE, e.g.
DTU/NSe/CMIP6/GFDL-ESM4/ssp126/p01EM_avc/000_20100101_20150101/. Each push
sends the chunk folder(s) whole (restarts, NetCDF output, logs, slurm-*.out)
plus the experiment's own small files (EXPERIMENT_FILES), so the copy on
bb-server1 is always complete. rsync -rlt -u --partial, never --delete.

Before copying, the transfer size (rsync --dry-run --stats) is compared with
the destination's free space; it refuses if less than --min-free GB (default
500) would be left afterwards -- bb-server1's /data filled up completely on
2026-12-21 from manual copies.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

DEFAULT_DEST = "bb-server1:/data/OceanICU/DTU"
DEFAULT_MIN_FREE_GB = 500.0
REQUESTS_DIRNAME = "transfer_requests"
REMOTE_LOGS_DIRNAME = "_transfer_logs"
EXPERIMENT_FILES = ["generated_*.py", "generated_*.yaml", "fabm*.yaml", "gotm.yaml", "chunk_runner.log"]
DEFAULT_EXCLUDES = [".ices_daily_compression_tmp/", "__pycache__/"]
RSYNC_OK = {0, 24}  # 24: files vanished during the transfer (renamed attempts, temp files)


class TransferError(RuntimeError):
    pass


def now_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def experiment_root_base() -> Path:
    base = os.environ.get("OCEANICU_EXPERIMENT_ROOT_BASE")
    if not base:
        raise TransferError("OCEANICU_EXPERIMENT_ROOT_BASE is not set")
    return Path(base)


def destination(dest: Optional[str] = None) -> str:
    return (dest or os.environ.get("OCEANICU_TRANSFER_DEST") or DEFAULT_DEST).rstrip("/")


def split_dest(dest: str) -> tuple[Optional[str], str]:
    """'host:/path' -> ('host', '/path'); '/path' -> (None, '/path')."""
    m = re.match(r"^([^/:]+):(.*)$", dest)
    if m:
        return m.group(1), m.group(2)
    return None, dest


def requests_dir(base: Optional[Path] = None) -> Path:
    return (base or experiment_root_base()) / REQUESTS_DIRNAME


# ----------------------------------------------------------------------
# Requests (written on the compute node by chunk_runner.py)
# ----------------------------------------------------------------------

def write_request(experiment_id: str, experiment_root: Path, chunk_dir: Path, chunk_index: int,
                  base: Optional[Path] = None) -> Optional[Path]:
    """Leave a transfer request for one finished chunk. Returns the file, or
    None when the feature is off (no transfer_requests/ folder, or no
    OCEANICU_EXPERIMENT_ROOT_BASE). Never raises: a request must not fail a chunk."""
    try:
        base = base or experiment_root_base()
        rdir = requests_dir(base)
        if not rdir.is_dir():
            return None
        try:
            rel = str(Path(experiment_root).resolve().relative_to(Path(base).resolve()))
        except ValueError:
            rel = experiment_id
        stamp = now_stamp()
        name = f"{stamp}_{experiment_id.replace('/', '__')}__{chunk_dir.name}.req"
        data = {
            "experiment_id": experiment_id,
            "experiment_root": rel,
            "chunk_dir": chunk_dir.name,
            "chunk_index": chunk_index,
            "requested_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        tmp = rdir / f".{name}.tmp"
        tmp.write_text(json.dumps(data, indent=1) + "\n")
        tmp.rename(rdir / name)
        return rdir / name
    except Exception as exc:  # noqa: BLE001
        print(f"WARNING: couldn't write a transfer request for {experiment_id} {chunk_dir.name}: {exc}",
              file=sys.stderr)
        return None


def pending_requests(base: Optional[Path] = None) -> list[Path]:
    rdir = requests_dir(base)
    if not rdir.is_dir():
        return []
    return sorted(p for p in rdir.glob("*.req") if p.is_file())


# ----------------------------------------------------------------------
# Locking, sizes, free space
# ----------------------------------------------------------------------

@contextmanager
def transfer_lock(base: Optional[Path] = None, wait: bool = False):
    """One transfer at a time per HPC account (cron and queued transfers share it)."""
    rdir = requests_dir(base)
    rdir.mkdir(parents=True, exist_ok=True)
    fh = open(rdir / ".lock", "w")
    try:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            raise TransferError("another transfer is running (lock held) -- try again later")
        yield
    finally:
        fh.close()


def lock_is_free(base: Optional[Path] = None) -> bool:
    try:
        with transfer_lock(base):
            return True
    except TransferError:
        return False


def remote_free_bytes(dest: str) -> int:
    host, path = split_dest(dest)
    if host is None:
        st = os.statvfs(path)
        return st.f_bavail * st.f_frsize
    out = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=30", host,
         f"df -B1 --output=avail {shlex.quote(path)} | tail -1"],
        capture_output=True, text=True, timeout=120,
    )
    if out.returncode != 0 or not out.stdout.strip().isdigit():
        raise TransferError(f"couldn't read free space on {dest}: {(out.stderr or out.stdout).strip()}")
    return int(out.stdout.strip())


def parse_transfer_size(stats: str) -> int:
    m = re.search(r"Total transferred file size:\s*([\d,.]+)\s*bytes", stats)
    if not m:
        raise TransferError("couldn't read the transfer size from rsync --stats")
    return int(re.sub(r"[,.]", "", m.group(1)))


def fmt_gb(n: float) -> str:
    return f"{n / 1e9:,.1f} GB"


# ----------------------------------------------------------------------
# The copy itself
# ----------------------------------------------------------------------

def chunk_dirs_matching(root: Path, chunks: Iterable[str]) -> list[Path]:
    """--chunk values: an index (0, 5, 012) or a full folder name."""
    out = []
    for c in chunks:
        c = str(c).strip()
        if c.isdigit():
            hits = sorted(p for p in root.glob(f"{int(c):03d}_*") if p.is_dir() and ".attempt-" not in p.name)
        else:
            hits = [root / c] if (root / c).is_dir() else []
        if not hits:
            raise TransferError(f"no chunk folder {c!r} in {root}")
        out.extend(hits)
    return out


def experiment_files(root: Path) -> list[Path]:
    files = []
    for pattern in EXPERIMENT_FILES:
        files.extend(p for p in sorted(root.glob(pattern)) if p.is_file())
    return files


def build_rsync_cmd(base: Path, rel: str, items: list[Path], dest: str, *, dry_run: bool,
                    excludes: Iterable[str] = ()) -> list[str]:
    """One rsync call, -R (relative) from base/./rel/..., so every item lands at
    dest/rel/... with the same layout as under OCEANICU_EXPERIMENT_ROOT_BASE."""
    cmd = ["rsync", "-rlt", "-u", "--partial", "-R", "--chmod=D2775,F664",
           "-e", "ssh -o BatchMode=yes -o ConnectTimeout=30"]
    if dry_run:
        cmd += ["--dry-run", "--stats"]
    else:
        cmd += ["--stats", "-i"]
    for ex in [*DEFAULT_EXCLUDES, "*.attempt-*/", *excludes]:
        cmd += ["--exclude", ex]
    srcs = []
    for item in items:
        sub = item.relative_to(base / rel)
        src = f"{base}/./{rel}/{sub}"
        srcs.append(src + "/" if item.is_dir() else src)
    return [*cmd, *srcs, dest.rstrip("/") + "/"]


def transfer_experiment(rel: str, *, chunks: Optional[list[str]] = None, chunk_dirs: Optional[list[Path]] = None,
                        whole: bool = False, dest: Optional[str] = None, min_free_gb: float = DEFAULT_MIN_FREE_GB,
                        size_only: bool = False, excludes: Iterable[str] = (), base: Optional[Path] = None,
                        log=print) -> int:
    """Push chunk folders (plus the experiment's own files) of one experiment.
    rel: experiment folder relative to OCEANICU_EXPERIMENT_ROOT_BASE.
    whole=True sends the entire folder (minus *.attempt-*). Returns 0 on success."""
    base = base or experiment_root_base()
    dest = destination(dest)
    root = base / rel
    if not root.is_dir():
        raise TransferError(f"{root} does not exist")
    if whole:
        items = [root]
    else:
        dirs = list(chunk_dirs or []) + (chunk_dirs_matching(root, chunks) if chunks else [])
        if not dirs:
            raise TransferError(f"{rel}: no chunk folders given or found")
        items = [*experiment_files(root), *dirs]

    stats = subprocess.run(build_rsync_cmd(base, rel, items, dest, dry_run=True, excludes=excludes),
                           capture_output=True, text=True)
    if stats.returncode not in RSYNC_OK:
        raise TransferError(f"rsync --dry-run failed (rc={stats.returncode}): {stats.stderr.strip()[-500:]}")
    size = parse_transfer_size(stats.stdout)
    free = remote_free_bytes(dest)
    left = free - size
    names = ", ".join(p.name for p in items if p.is_dir()) or rel
    log(f"{rel}: {names} -> {dest}/{rel}: to send {fmt_gb(size)}, free there {fmt_gb(free)}, "
        f"left afterwards {fmt_gb(left)} (minimum {min_free_gb:g} GB)")
    if size_only:
        return 0
    if left < min_free_gb * 1e9:
        raise TransferError(f"refused: only {fmt_gb(left)} would be left on {dest} "
                            f"(minimum {min_free_gb:g} GB, --min-free)")
    if size == 0:
        log(f"{rel}: nothing new to send")
        return 0
    t0 = datetime.now()
    res = subprocess.run(build_rsync_cmd(base, rel, items, dest, dry_run=False, excludes=excludes),
                         capture_output=True, text=True)
    changed = sum(1 for line in res.stdout.splitlines() if line.startswith("<f"))
    secs = max((datetime.now() - t0).total_seconds(), 1.0)
    if res.returncode not in RSYNC_OK:
        log(f"{rel}: rsync FAILED rc={res.returncode}: {res.stderr.strip()[-1000:]}")
        return res.returncode or 1
    log(f"{rel}: sent {changed} file(s), {fmt_gb(size)} in {secs / 60:.1f} min "
        f"({size / secs / 1e6:.1f} MB/s)" + (" (some files vanished, rc=24)" if res.returncode == 24 else ""))
    return 0


def push_log(log_file: Path, dest: Optional[str] = None) -> None:
    """Copy a transfer log to <dest>/_transfer_logs/ (best effort)."""
    dest = destination(dest)
    subprocess.run(["rsync", "-t", "--chmod=F664", "-e", "ssh -o BatchMode=yes -o ConnectTimeout=30",
                    str(log_file), f"{dest}/{REMOTE_LOGS_DIRNAME}/"], capture_output=True, text=True)


class Logger:
    """Prints and appends to a log file."""

    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)

    def __call__(self, msg: str) -> None:
        line = f"{datetime.now().astimezone().isoformat(timespec='seconds')} {msg}"
        print(line, flush=True)
        with open(self.path, "a") as fh:
            fh.write(line + "\n")


def process_requests(*, dest: Optional[str] = None, min_free_gb: float = DEFAULT_MIN_FREE_GB,
                     base: Optional[Path] = None) -> int:
    """Handle every pending request, oldest first. A request that succeeds moves
    to transfer_requests/done/; a failed one stays and is retried next run.
    Returns the number of failed requests (0 = all fine or nothing to do)."""
    base = base or experiment_root_base()
    reqs = pending_requests(base)
    if not reqs:
        print(f"{datetime.now().astimezone().isoformat(timespec='seconds')} no pending transfer requests")
        return 0
    rdir = requests_dir(base)
    log = Logger(rdir / "logs" / f"{now_stamp()}_pending.log")
    failed = 0
    with transfer_lock(base):
        for req in reqs:
            try:
                data = json.loads(req.read_text())
                rc = transfer_experiment(data["experiment_root"], chunk_dirs=[base / data["experiment_root"] / data["chunk_dir"]],
                                         dest=dest, min_free_gb=min_free_gb, base=base, log=log)
            except (TransferError, KeyError, ValueError, OSError) as exc:
                log(f"{req.name}: {exc}")
                rc = 1
            if rc == 0:
                (rdir / "done").mkdir(exist_ok=True)
                req.rename(rdir / "done" / req.name)
            else:
                failed += 1
                log(f"{req.name}: left pending, retried next run")
    log(f"{len(reqs) - failed} of {len(reqs)} request(s) done")
    push_log(log.path, dest)
    return failed


# ----------------------------------------------------------------------
# Disk space report
# ----------------------------------------------------------------------

def _run(cmd: list[str], timeout: int = 300) -> str:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return (r.stdout + r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"({' '.join(cmd[:2])}: {exc})"


def disk_space_report(paths: Iterable[str] = (), du_paths: Iterable[str] = ()) -> str:
    """df for the experiment base, $HOME, $OCEANICU_DISK_SPACE_PATHS (colon-separated)
    and any given paths; the user's quota if lfs/quota exists; du -sh per du_paths."""
    targets = []
    for p in [os.environ.get("OCEANICU_EXPERIMENT_ROOT_BASE"), os.environ.get("HOME"),
              *os.environ.get("OCEANICU_DISK_SPACE_PATHS", "").split(":"), *paths]:
        if p and Path(p).exists() and p not in targets:
            targets.append(p)
    lines = [f"host {os.uname().nodename}, user {os.environ.get('USER', '?')}"]
    if targets:
        lines.append(_run(["df", "-h", *targets]))
    user = os.environ.get("USER", "")
    if shutil.which("lfs") and targets:
        lines.append(_run(["lfs", "quota", "-h", "-u", user, targets[0]]))
    elif shutil.which("quota"):
        lines.append(_run(["quota", "-s"]))
    for p in du_paths:
        lines.append(_run(["du", "-sh", p], timeout=1800))
    return "\n".join(line for line in lines if line)

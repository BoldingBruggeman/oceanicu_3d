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
from typing import Any, Iterable, Optional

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


REPLACED_DIRNAME = "_replaced"


def build_rsync_cmd(base: Path, rel: str, items: list[Path], dest: str, *, dry_run: bool,
                    excludes: Iterable[str] = (), backup_stamp: Optional[str] = None) -> list[str]:
    """One rsync call, -R (relative) from base/./rel/..., so every item lands at
    dest/rel/... with the same layout as under OCEANICU_EXPERIMENT_ROOT_BASE.
    A file that gets replaced at dest is moved to dest/_replaced/<stamp>/rel/...
    (never silently overwritten)."""
    cmd = ["rsync", "-rlt", "-u", "--partial", "-R", "--chmod=D2775,F664",
           "-e", "ssh -o BatchMode=yes -o ConnectTimeout=30",
           "--backup", f"--backup-dir={REPLACED_DIRNAME}/{backup_stamp or now_stamp()}"]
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
                        overwrite: bool = False, log=print) -> int:
    """Push chunk folders (plus the experiment's own files) of one experiment.
    rel: experiment folder relative to OCEANICU_EXPERIMENT_ROOT_BASE.
    whole=True sends the entire folder (minus *.attempt-*). Returns 0 on success.
    A chunk folder that already holds files at dest this transfer didn't put there
    (not in the ledger, not identical) is refused unless overwrite; with overwrite
    the files it replaces go to dest/_replaced/<stamp>/."""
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

    foreign = foreign_files(base, rel, items, remote_listing(dest, rel))
    if foreign:
        for chunk, paths in sorted(foreign.items(), key=lambda kv: kv[0] or ""):
            where = chunk or "experiment files"
            log(f"{rel}: {where}: {len(paths)} file(s) at {dest} not put there by this transfer, e.g. "
                f"{paths[0]}" + (" -- replaced ones go to " + REPLACED_DIRNAME + "/" if overwrite or chunk is None else ""))
        bad_chunks = sorted(c for c in foreign if c is not None)
        if bad_chunks and not overwrite:
            if whole:
                raise TransferError(f"refused: {', '.join(bad_chunks)} already at {dest}/{rel} with other "
                                    f"files (an earlier copy or version); check, then --overwrite")
            items = [i for i in items if not (i.is_dir() and i.name in bad_chunks)]
            log(f"{rel}: skipping {', '.join(bad_chunks)} (already at {dest} with other files; "
                f"check, then transfer --overwrite)")
            if not any(i.is_dir() for i in items):
                raise TransferError(f"refused: every chunk folder already at {dest}/{rel} with other files; "
                                    f"check, then --overwrite")

    stamp = now_stamp()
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
    partial = bool(foreign) and not overwrite and any(c is not None for c in foreign)
    if size == 0:
        log(f"{rel}: nothing new to send")
        record_synced(base, rel, items, dest, log=log)
        return 2 if partial else 0
    t0 = datetime.now()
    res = subprocess.run(build_rsync_cmd(base, rel, items, dest, dry_run=False, excludes=excludes,
                                         backup_stamp=stamp),
                         capture_output=True, text=True)
    changed = sum(1 for line in res.stdout.splitlines() if line[:2] in ("<f", ">f"))
    secs = max((datetime.now() - t0).total_seconds(), 1.0)
    if res.returncode not in RSYNC_OK:
        log(f"{rel}: rsync FAILED rc={res.returncode}: {res.stderr.strip()[-1000:]}")
        return res.returncode or 1
    log(f"{rel}: sent {changed} file(s), {fmt_gb(size)} in {secs / 60:.1f} min "
        f"({size / secs / 1e6:.1f} MB/s)" + (" (some files vanished, rc=24)" if res.returncode == 24 else ""))
    record_synced(base, rel, items, dest, log=log)
    return 2 if partial else 0  # 2: sent what it could, refused chunks wait for a decision


# ----------------------------------------------------------------------
# Ledger of synced files, and removal on demand
# ----------------------------------------------------------------------
# transfer_requests/synced/<rel with / -> __>.tsv, one row per file (path relative
# to OCEANICU_EXPERIMENT_ROOT_BASE): size, mtime, synced_at, dest. A row is only
# written when the file exists at the destination with the same size right after
# a successful transfer. Removal (remove_synced) re-checks both sides.

LEDGER_FIELDS = ["path", "size", "mtime", "synced_at", "dest"]
REMOVED_MARKER = "REMOVED_AFTER_SYNC.txt"


def _skip(rel_path: str) -> bool:
    parts = rel_path.split("/")
    return any(p in (".ices_daily_compression_tmp", "__pycache__") or ".attempt-" in p for p in parts)


def local_files(base: Path, items: Iterable[Path]) -> dict[str, os.stat_result]:
    """Files of items (files or folders), keyed by path relative to base."""
    out: dict[str, os.stat_result] = {}
    for item in items:
        if item.is_file():
            out[str(item.relative_to(base))] = item.stat()
            continue
        for dirpath, dirnames, filenames in os.walk(item):
            dirnames[:] = [d for d in dirnames if not _skip(d)]
            for fn in filenames:
                p = Path(dirpath) / fn
                rel = str(p.relative_to(base))
                if not _skip(rel) and p.is_file() and not p.is_symlink():
                    out[rel] = p.stat()
    return out


def remote_listing(dest: str, rel: str) -> dict[str, tuple[int, int]]:
    """{path relative to base: (size, mtime)} of every file under <dest>/<rel>."""
    host, path = split_dest(destination(dest))
    target = f"{path.rstrip('/')}/{rel}"
    out: dict[str, tuple[int, int]] = {}
    if host is None:
        if Path(target).is_dir():
            for p in Path(target).rglob("*"):
                if p.is_file():
                    st = p.stat()
                    out[f"{rel}/{p.relative_to(target)}"] = (st.st_size, int(st.st_mtime))
        return out
    res = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=30", host,
         f"cd {shlex.quote(target)} 2>/dev/null && find . -type f -printf '%s\\t%T@\\t%P\\n' || true"],
        capture_output=True, text=True, timeout=1800,
    )
    if res.returncode != 0:
        raise TransferError(f"couldn't list {host}:{target}: {res.stderr.strip()}")
    for line in res.stdout.splitlines():
        parts = line.split("\t", 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[2]:
            out[f"{rel}/{parts[2]}"] = (int(parts[0]), int(float(parts[1])))
    return out


def remote_sizes(dest: str, rel: str) -> dict[str, int]:
    """{path relative to base: size} of every file under <dest>/<rel>."""
    return {k: v[0] for k, v in remote_listing(dest, rel).items()}


def foreign_files(base: Path, rel: str, items: list[Path], remote: dict[str, tuple[int, int]],
                  excludes: Iterable[str] = ()) -> dict[Optional[str], list[str]]:
    """Files at the destination, inside what items would write to, that this
    transfer didn't put there: not in the ledger with that size, and not an
    identical copy (same size and mtime) of the local file. Keyed by chunk folder
    (None for experiment-level files)."""
    rows = read_ledger(rel, base)
    out: dict[Optional[str], list[str]] = {}
    targets = [str(i.relative_to(base)) for i in items]
    for path, (size, mtime) in remote.items():
        if _skip(path) or not any(path == t or path.startswith(t + "/") for t in targets):
            continue
        row = rows.get(path)
        if row is not None and row["size"] == size:
            continue
        local = base / path
        if local.is_file():
            st = local.stat()
            if st.st_size == size and int(st.st_mtime) == mtime:
                continue
        out.setdefault(_chunk_of(path, rel), []).append(path)
    return out


def ledger_path(rel: str, base: Optional[Path] = None) -> Path:
    return requests_dir(base) / "synced" / (rel.strip("/").replace("/", "__") + ".tsv")


def read_ledger(rel: str, base: Optional[Path] = None) -> dict[str, dict]:
    p = ledger_path(rel, base)
    rows: dict[str, dict] = {}
    if not p.exists():
        return rows
    for line in p.read_text().splitlines()[1:]:
        vals = line.split("\t")
        if len(vals) == len(LEDGER_FIELDS):
            row: dict[str, Any] = dict(zip(LEDGER_FIELDS, vals))
            row["size"], row["mtime"] = int(row["size"]), int(row["mtime"])
            rows[row["path"]] = row
    return rows


def write_ledger(rel: str, rows: dict[str, dict], base: Optional[Path] = None) -> Path:
    p = ledger_path(rel, base)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.tmp")
    lines = ["\t".join(LEDGER_FIELDS)]
    lines += ["\t".join(str(rows[k][f]) for f in LEDGER_FIELDS) for k in sorted(rows)]
    tmp.write_text("\n".join(lines) + "\n")
    tmp.rename(p)
    return p


def record_synced(base: Path, rel: str, items: list[Path], dest: str, log=print) -> int:
    """After a successful transfer: add every file of items that is at dest with
    the same size to the ledger. Returns the number of files recorded."""
    dest = destination(dest)
    local = local_files(base, items)
    remote = remote_sizes(dest, rel)
    rows = read_ledger(rel, base)
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    n = 0
    for path, st in local.items():
        if remote.get(path) == st.st_size:
            rows[path] = {"path": path, "size": st.st_size, "mtime": int(st.st_mtime),
                          "synced_at": stamp, "dest": dest}
            n += 1
    missing = len(local) - n
    p = write_ledger(rel, rows, base)
    push_ledger(p, dest)
    log(f"{rel}: {n} file(s) recorded as synced" + (f", {missing} not (yet) identical at {dest}" if missing else ""))
    return n


def push_ledger(ledger: Path, dest: Optional[str] = None) -> None:
    """Copy a ledger to <dest>/_transfer_logs/synced/ (best effort; -R creates synced/)."""
    dest = destination(dest)
    subprocess.run(["rsync", "-tR", "--chmod=D2775,F664", "-e", "ssh -o BatchMode=yes -o ConnectTimeout=30",
                    f"{ledger.parent.parent}/./{ledger.parent.name}/{ledger.name}", f"{dest}/{REMOTE_LOGS_DIRNAME}/"],
                   capture_output=True, text=True)


def _chunk_of(path: str, rel: str) -> Optional[str]:
    sub = path[len(rel) + 1:] if path.startswith(rel + "/") else path
    return sub.split("/")[0] if "/" in sub else None


def synced_summary(rel: str, base: Optional[Path] = None) -> list[tuple]:
    """Per chunk folder (or '(experiment files)'): (name, files synced, bytes synced,
    files still here unchanged, bytes still here unchanged)."""
    base = base or experiment_root_base()
    acc: dict[str, list[int]] = {}
    for path, row in read_ledger(rel, base).items():
        key = _chunk_of(path, rel) or "(experiment files)"
        a = acc.setdefault(key, [0, 0, 0, 0])
        a[0] += 1
        a[1] += row["size"]
        p = base / path
        if p.is_file():
            st = p.stat()
            if st.st_size == row["size"] and int(st.st_mtime) == row["mtime"]:
                a[2] += 1
                a[3] += row["size"]
    return [(k, *v) for k, v in sorted(acc.items())]


def remove_synced(rel: str, *, done_chunks: list[str], running_chunks: list[str], keep_restart_of: Optional[str],
                  dest: Optional[str] = None, yes: bool = False, base: Optional[Path] = None,
                  only_chunks: Optional[list[str]] = None, log=print) -> tuple[int, int]:
    """Delete, here, files that are in the ledger, unchanged since the sync, still
    at dest with the same size (checked now), and inside a done chunk folder.
    Never: experiment-level files, running chunks, restart_*.nc of keep_restart_of.
    Without yes, only reports. Returns (files, bytes) removed or removable."""
    base = base or experiment_root_base()
    dest = destination(dest)
    rows = read_ledger(rel, base)
    if not rows:
        raise TransferError(f"{rel}: nothing in the ledger ({ledger_path(rel, base)}) -- transfer it first")
    allowed = set(done_chunks) - set(running_chunks)
    if only_chunks is not None:
        allowed &= set(only_chunks)
    remote = remote_sizes(dest, rel)
    todo: list[tuple[Path, int]] = []
    kept: dict[str, int] = {}
    for path, row in rows.items():
        chunk = _chunk_of(path, rel)
        p = base / path
        reason = None
        if chunk is None:
            reason = "experiment file"
        elif chunk not in allowed:
            reason = "chunk not done, running or not selected"
        elif chunk == keep_restart_of and Path(path).name.startswith("restart_"):
            reason = "restart of the newest done chunk"
        elif not p.is_file():
            continue  # already gone
        elif p.stat().st_size != row["size"] or int(p.stat().st_mtime) != row["mtime"]:
            reason = "changed since the sync"
        elif remote.get(path) != row["size"]:
            reason = f"not (identical) at {dest} any more"
        if reason:
            if p.is_file():
                kept[reason] = kept.get(reason, 0) + 1
            continue
        todo.append((p, row["size"]))
    nbytes = sum(s for _, s in todo)
    for reason, n in sorted(kept.items()):
        log(f"{rel}: keeping {n} file(s): {reason}")
    if not yes:
        log(f"{rel}: would remove {len(todo)} file(s), {fmt_gb(nbytes)} (add --yes to remove)")
        return len(todo), nbytes
    touched = set()
    for p, _ in todo:
        p.unlink()
        touched.add(p.parent)
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    chunks_done = sorted({c for p, _ in todo if (c := _chunk_of(str(p.relative_to(base)), rel))})
    for chunk in chunks_done:
        d = base / rel / chunk
        for sub in sorted((x for x in d.rglob("*") if x.is_dir()), key=lambda x: -len(x.parts)):
            try:
                sub.rmdir()
            except OSError:
                pass
        with open(d / REMOVED_MARKER, "a") as fh:
            fh.write(f"{stamp}: files synced to {dest}/{rel}/{chunk} were removed here "
                     f"(oceanicu-experiments transfer --remove-synced)\n")
    log(f"{rel}: removed {len(todo)} file(s), {fmt_gb(nbytes)} from {len(chunks_done)} chunk folder(s)")
    return len(todo), nbytes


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

#!/usr/bin/env python
"""experiment_tracking.py -- SQLite-backed tracking for chunked production experiments.

Two tables:

  experiments   One row per simulation (e.g. NSe/CMIP6/CNRM-ESM2-1/ssp126/run01).
                Added/removed by hand (via oceanicu_experiments.py) -- this
                is "the table" a human edits to say what should be run.

  chunks        One row per executed chunk, appended automatically by
                chunk_runner.py as it runs -- this is the ledger of what HAS
                been run. "What's next" is never stored: it's max(stop) for
                an experiment_id, computed on demand (see next_chunk_start).

Soft-kill / pause is checked in two independent ways, either one is
sufficient to pause: a `control` column on the experiment's own row (the
normal, auditable way -- see oceanicu_experiments.py pause/resume), and
filesystem sentinel files (PAUSE in the experiment's own root, or PAUSE_ALL
next to the registry DB file itself -- see pause_all_sentinel_path) that
work even if the DB is unreachable during a real HPC-overload emergency --
`touch` is always available, no tooling required.

An experiment's status only ever becomes "complete" (not just "complete_with_
warnings") when every chunk exited 0, none hit a NaN, and the last chunk's
stop reaches the experiment's own stop_date -- see recompute_experiment_status.

Reading the registry from another machine
------------------------------------------
The registry lives in ONE place, the machine that runs the chunks; other
machines change it only through the command queue (oceanicu_experiments.py
--queue, applied there by get_commands_and_update_registry.py). To READ it
from elsewhere, point at a copy with an `ssh://` DB path:
    OCEANICU_EXPERIMENT_DB=ssh://relay-host/abs/path/to/submission_registry.sqlite
connect() then fetches a consistent snapshot of that file (sqlite's backup
API on the remote host, one ssh call, once per process) and opens it
read-only: list, show and --dry-run work, any write is refused.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator, Optional, Union

EXPERIMENT_CONTROLS = ("run", "pause_requested", "paused")
EXPERIMENT_STATUSES = ("not_started", "in_progress", "paused", "complete", "complete_with_warnings", "failed")
CHUNK_STATUSES = ("running", "done", "failed")

# Exit codes recorded when chunk_runner did not get the process's own exit
# status (distinct per cause; see EXIT_CODE_LABELS).
EXIT_CODE_KILLED = -1  # oceanicu_experiments.py cmd_kill: human-requested scancel
EXIT_CODE_ORPHANED = -2  # chunk_runner.py / reap_orphaned_chunks.py: SLURM job vanished without finish_chunk()
EXIT_CODE_STALLED = -3  # former health_check.py (removed); kept to label old rows
EXIT_CODE_RUNNER_ERROR = -4  # chunk_runner.py: its own exception after start_chunk() (e.g. srun missing, disk full)

# A chunk stopped from outside (scancel, maintenance, node failure), not by a failure of
# its own: the next chunk_runner.py start continues it from its newest complete restart
# snapshot, as `rerun --from-snapshot` would, without a rerun first.
INTERRUPTED_EXIT_CODES = (EXIT_CODE_KILLED, EXIT_CODE_ORPHANED)

EXIT_CODE_LABELS = {
    0: "ok",
    EXIT_CODE_KILLED: "killed",
    EXIT_CODE_ORPHANED: "orphaned",
    EXIT_CODE_STALLED: "stalled",
    EXIT_CODE_RUNNER_ERROR: "runner_error",
}


def describe_exit_code(exit_code: Optional[int]) -> str:
    """exit_code, annotated with its EXIT_CODE_LABELS meaning where one is
    known (e.g. '-2 (orphaned)'); a real process exit code with no
    special meaning (0 aside) is returned as-is, unannotated."""
    if exit_code is None:
        return ""
    label = EXIT_CODE_LABELS.get(exit_code)
    return f"{exit_code} ({label})" if label and exit_code != 0 else str(exit_code)

# list_experiments' --sort keys -> ORDER BY (an allow-list, never raw SQL).
# "upcoming": only the experiments a finishing job chain would pick up next, in pick-up
# order (see _UPCOMING_WHERE / next_experiment_to_start).
LIST_SORT_KEYS = ("updated_at", "upcoming", "priority", "status", "experiment_id")
_SORT_ORDER_BY = {
    "priority": "priority DESC, experiment_id",
    "status": "status, experiment_id",
    "updated_at": "updated_at DESC, experiment_id",
    "experiment_id": "experiment_id",
    "upcoming": "priority DESC, experiment_id",
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS experiments (
    experiment_id           TEXT PRIMARY KEY,
    experiment_root         TEXT NOT NULL,
    script           TEXT NOT NULL,
    config           TEXT NOT NULL,
    data_roots_file  TEXT,
    initial_date     TEXT NOT NULL,
    stop_date        TEXT NOT NULL,
    chunk_kind       TEXT NOT NULL DEFAULT 'annual',
    chunk_multiplier INTEGER NOT NULL DEFAULT 1,
    np               INTEGER NOT NULL DEFAULT 1,
    launcher         TEXT NOT NULL DEFAULT 'srun',
    fabm             TEXT,
    status           TEXT NOT NULL DEFAULT 'not_started',
    control          TEXT NOT NULL DEFAULT 'run',
    priority         INTEGER NOT NULL DEFAULT 0,
    -- Per-experiment pacing: seconds to wait before each resubmission (or
    -- before starting it as the next queued experiment); set-chunk-delay.
    chunk_delay_seconds INTEGER NOT NULL DEFAULT 0,
    -- One-shot: the snapshot time the next chunk loads from its restart file
    -- (rerun --restart-time); cleared by start_chunk. NULL = last snapshot.
    next_load_restart_time TEXT,
    -- One-shot: `rerun --from-snapshot` -- the next chunk_runner.py start keeps the
    -- interrupted last chunk up to its newest complete restart snapshot and continues
    -- from there (or redoes it whole if it has none); cleared when acted on.
    resume_from_snapshot INTEGER NOT NULL DEFAULT 0,
    notes            TEXT,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chunks (
    experiment_id        TEXT NOT NULL,
    chunk_index   INTEGER NOT NULL,
    start         TEXT NOT NULL,
    stop          TEXT NOT NULL,
    chunk_dir     TEXT NOT NULL,
    load_restart  TEXT,
    -- The snapshot time this chunk loaded (NULL = the file's last snapshot).
    load_restart_time TEXT,
    save_restart  TEXT NOT NULL,
    slurm_job_id  TEXT,
    submit_time   TEXT,
    start_time    TEXT,
    end_time      TEXT,
    exit_code     INTEGER,
    nan_detected  INTEGER NOT NULL DEFAULT 0,
    status        TEXT NOT NULL DEFAULT 'running',
    -- Hashes of script/config when the chunk started, so a script fixed
    -- between attempts shows up (script_changed/config_changed history events).
    script_sha256 TEXT,
    config_sha256 TEXT,
    -- Host that ran this chunk's submission.
    submitted_host TEXT,
    -- last_health_check: written by the former health_check.py (removed); unused.
    last_health_check TEXT,
    PRIMARY KEY (experiment_id, chunk_index),
    FOREIGN KEY (experiment_id) REFERENCES experiments(experiment_id)
);

CREATE INDEX IF NOT EXISTS idx_chunks_experiment ON chunks(experiment_id);

-- Append-only audit log of everything done to an experiment. Not
-- foreign-keyed, so it outlives remove_experiment (and spans a re-add).
-- Columns added later (e.g. `user`) come from _migrate_schema.
CREATE TABLE IF NOT EXISTS history (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    experiment_id    TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    event     TEXT NOT NULL,
    detail    TEXT,
    user      TEXT
);

CREATE INDEX IF NOT EXISTS idx_history_run ON history(experiment_id);
"""


def _migrate_schema(conn: sqlite3.Connection) -> None:
    """Additive, idempotent column migrations (CREATE TABLE IF NOT EXISTS
    can't add columns); cheap enough for every connect().

    Tolerates a read-only registry (bb-server1's pushed mirror, mode 444): a
    failed ALTER TABLE there stops the migrations quietly, so reads like
    `show`/`list` keep working. Any other DB error re-raises.
    """
    try:
        history_cols = {row["name"] for row in conn.execute("PRAGMA table_info(history)")}
        if "user" not in history_cols:
            conn.execute("ALTER TABLE history ADD COLUMN user TEXT")
            conn.commit()

        chunk_cols = {row["name"] for row in conn.execute("PRAGMA table_info(chunks)")}
        if "script_sha256" not in chunk_cols:
            conn.execute("ALTER TABLE chunks ADD COLUMN script_sha256 TEXT")
            conn.commit()
        if "config_sha256" not in chunk_cols:
            conn.execute("ALTER TABLE chunks ADD COLUMN config_sha256 TEXT")
            conn.commit()
        if "submitted_host" not in chunk_cols:
            conn.execute("ALTER TABLE chunks ADD COLUMN submitted_host TEXT")
            conn.commit()
        if "last_health_check" not in chunk_cols:
            conn.execute("ALTER TABLE chunks ADD COLUMN last_health_check TEXT")
            conn.commit()
        if "load_restart_time" not in chunk_cols:
            conn.execute("ALTER TABLE chunks ADD COLUMN load_restart_time TEXT")
            conn.commit()

        run_cols = {row["name"] for row in conn.execute("PRAGMA table_info(experiments)")}
        if "chunk_delay_seconds" not in run_cols:
            conn.execute("ALTER TABLE experiments ADD COLUMN chunk_delay_seconds INTEGER NOT NULL DEFAULT 0")
            conn.commit()
        if "next_load_restart_time" not in run_cols:
            conn.execute("ALTER TABLE experiments ADD COLUMN next_load_restart_time TEXT")
            conn.commit()
        if "resume_from_snapshot" not in run_cols:
            conn.execute("ALTER TABLE experiments ADD COLUMN resume_from_snapshot INTEGER NOT NULL DEFAULT 0")
            conn.commit()
    except sqlite3.OperationalError as exc:
        if "readonly" not in str(exc).lower() and "read-only" not in str(exc).lower():
            raise


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _current_user() -> str:
    """Best-effort identity of whoever is actually running this command,
    for the history log. Captured at the call site (oceanicu_experiments.py's
    CLI entry points, chunk_runner.py) and passed on as an explicit `user`
    argument; for a queued command that is the queue entry's own user, not
    the account that applies the queue. os.environ checks first (USER/LOGNAME cover the
    common cases cheaply); getpass.getuser() as a last resort (it itself
    checks the same env vars first, then falls back to the pwd database)."""
    for var in ("USER", "LOGNAME"):
        val = os.environ.get(var)
        if val:
            return val
    import getpass
    try:
        return getpass.getuser()
    except Exception:
        return "unknown"


def _log_history(
    conn: sqlite3.Connection, experiment_id: str, event: str, detail: Optional[str] = None,
    user: Optional[str] = None,
) -> None:
    """Append one audit-log row; the caller commits.

    *user* is whatever the calling function was itself
    given (see _current_user's own docstring for why this is passed in
    rather than computed here) -- None for the rare internal call that
    doesn't have one to offer, which just stores NULL."""
    conn.execute(
        "INSERT INTO history (experiment_id, timestamp, event, detail, user) VALUES (?, ?, ?, ?, ?)",
        (experiment_id, _now(), event, detail, user),
    )


# ---------------------------------------------------------------------------
# ssh:// paths: a read-only snapshot of a registry on another machine
# ---------------------------------------------------------------------------

class RemoteSpec:
    """Parsed ssh://[user@]host/abs/path/to/db.sqlite."""

    def __init__(self, host: str, db_path: str):
        self.host = host
        self.db_path = db_path

    def __repr__(self) -> str:
        return f"ssh://{self.host}{self.db_path}"


def _parse_db_spec(spec: Union[str, Path, "RemoteSpec"]) -> Union[Path, "RemoteSpec"]:
    if isinstance(spec, RemoteSpec):
        return spec
    s = str(spec)
    if not s.startswith("ssh://"):
        return Path(s)
    rest = s[len("ssh://"):]
    if "/" not in rest:
        raise RuntimeError(f"malformed ssh:// DB path (expected ssh://host/abs/path): {s!r}")
    host, db_path = rest.split("/", 1)
    return RemoteSpec(host, "/" + db_path)


# Run with python3 on the remote host (script on stdin): a consistent copy of the
# registry (backup API, so pending WAL content is included) written to stdout.
_SNAPSHOT_SCRIPT = """\
import os, sqlite3, sys, tempfile
src = {db_path!r}
if not os.path.exists(src):
    sys.exit(3)
fd, tmp = tempfile.mkstemp(suffix=".sqlite"); os.close(fd)
try:
    s = sqlite3.connect("file:" + src + "?mode=ro", uri=True); d = sqlite3.connect(tmp)
    s.backup(d); d.close(); s.close()
    with open(tmp, "rb") as f:
        sys.stdout.buffer.write(f.read())
finally:
    os.remove(tmp)
"""


def fetch_snapshot(spec: RemoteSpec, dest: Path) -> bool:
    """Copy the registry at *spec* to the local file *dest*. False if it does not
    exist there; RuntimeError if the host cannot be reached."""
    try:
        result = subprocess.run(["ssh", spec.host, "python3"],
                                input=_SNAPSHOT_SCRIPT.format(db_path=spec.db_path).encode(),
                                capture_output=True, timeout=120)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"fetching {spec!r} timed out") from exc
    if result.returncode == 3:
        return False
    if result.returncode != 0 or not result.stdout:
        raise RuntimeError(f"fetching {spec!r} failed: "
                           f"{result.stderr.decode(errors='replace').strip() or 'no output'}")
    dest.write_bytes(result.stdout)
    return True


_snapshots: dict[str, Path] = {}


def _snapshot_path(spec: RemoteSpec) -> Path:
    """The local snapshot of *spec*, fetched on first use in this process, in a
    private temporary folder (so the sentinel files next to it -- PAUSE_ALL,
    DELAY_ALL -- never exist) that is removed at exit."""
    key = repr(spec)
    if key not in _snapshots:
        import atexit
        import shutil
        import tempfile
        folder = Path(tempfile.mkdtemp(prefix="oceanicu_registry_snapshot_"))
        atexit.register(shutil.rmtree, folder, True)
        path = folder / "submission_registry.sqlite"
        if not fetch_snapshot(spec, path):
            raise RuntimeError(f"no registry at {spec!r}")
        _snapshots[key] = path
    return _snapshots[key]


def resolve_db_path_arg(
    db_arg: Optional[str],
    *,
    env_var: str = "OCEANICU_EXPERIMENT_DB",
    required: bool = True,
    allow_remote: bool = True,
) -> Optional[str]:
    """The shared --db/env-var convention of every running/*.py entrypoint:
    *db_arg* wins over *env_var*. Returns the raw string (ssh:// URL of a
    read-only snapshot, or local path); connect() parses it.

    required=True raises RuntimeError with the standard message if neither is
    set; required=False returns None (e.g. the dry-run path). allow_remote=
    False refuses an ssh:// value (get_commands_and_update_registry.py runs
    where the registry is).
    """
    resolved = db_arg or os.environ.get(env_var)
    if not resolved:
        if required:
            raise RuntimeError(f"No database path given: pass --db, or set {env_var}.")
        return None
    if not allow_remote and resolved.startswith("ssh://"):
        raise RuntimeError(
            f"--db/{env_var} must be a local path here (got {resolved!r} -- "
            f"ssh:// is not supported by this entrypoint)."
        )
    return resolved


def list_history(conn: sqlite3.Connection, experiment_id: str) -> list[sqlite3.Row]:
    """Full audit trail for one experiment, oldest first -- registration, every
    chunk start/finish, the experiment itself reaching a terminal status, and
    every pause/resume/rerun/priority/stop-date/chunk-size change. Shown
    by oceanicu_experiments.py show."""
    return conn.execute(
        "SELECT * FROM history WHERE experiment_id = ? ORDER BY id", (experiment_id,)
    ).fetchall()


@contextmanager
def connect(
    db_path: Optional[Union[str, Path, "RemoteSpec"]] = None,
) -> Iterator[sqlite3.Connection]:
    """Open the registry (WAL mode, for concurrent writers from different
    SLURM jobs), creating the schema on first use.

    *db_path* or $OCEANICU_EXPERIMENT_DB is required -- no default: SQLite
    would silently create an empty registry at a wrong guess. Use e.g.
    OCEANICU_EXPERIMENT_DB=/tmp/test.sqlite for testing.

    An `ssh://host/abs/path` value (or a RemoteSpec) opens a read-only local
    snapshot of that registry (see the module docstring); writes raise
    RuntimeError.
    """
    resolved = db_path if db_path is not None else resolve_db_path_arg(None)
    spec = _parse_db_spec(resolved)
    if isinstance(spec, RemoteSpec):
        with _connect_snapshot(spec) as conn:
            yield conn
        return
    path = spec
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(_SCHEMA)
        conn.commit()
        _migrate_schema(conn)
        _ensure_group_writable(path)
        yield conn
    finally:
        _maybe_backup_after_write(conn, path)
        conn.close()


@contextmanager
def _connect_snapshot(spec: RemoteSpec) -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(str(_snapshot_path(spec)), timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(_SCHEMA)          # an older registry: bring the copy up to date
        conn.commit()
        _migrate_schema(conn)
        conn.execute("PRAGMA query_only=ON")
        try:
            yield conn
        except sqlite3.OperationalError as exc:
            if "readonly" in str(exc):
                raise RuntimeError(f"{spec!r} is a read-only snapshot; change the registry "
                                   f"through the command queue (--queue)") from exc
            raise
    finally:
        conn.close()


def _ensure_group_writable(db_path: Path) -> None:
    """Add group-write to the DB file and its -wal/-shm sidecars: SQLite
    creates them with the creating process's umask (often 022), which would
    lock the other user of a shared registry out. Only adds bits; group
    ownership comes from the directory's setgid bit (EXPERIMENT_TRACKING.md).
    Best-effort: a PermissionError is ignored (chmod by hand then).
    """
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(db_path) + suffix)
        if not candidate.exists():
            continue
        try:
            candidate.chmod(candidate.stat().st_mode | 0o664)
        except PermissionError:
            pass


# ---------------------------------------------------------------------------
# Accidental-deletion protection: an append-only git history of the DB
# itself, in a small local repo next to it. `rm submission_registry.sqlite` (or a
# botched edit) is otherwise unrecoverable -- the DB doesn't live in a repo
# of its own, and SQLite has no snapshot/undo concept beyond "the current
# database" (checkpointing just folds the WAL into the main file, it isn't
# a backup -- see EXPERIMENT_TRACKING.md). Every N writes (default 1, see
# OCEANICU_DB_BACKUP_EVERY_N_WRITES), take a WAL-safe snapshot via
# sqlite3's own backup API (NOT a raw file copy, which can catch the main
# file mid-checkpoint and miss pending WAL content) and commit it. Hooked
# into connect()'s teardown -- the one chokepoint every write passes through.
#
# Default is 1, not some larger batching value, DELIBERATELY -- this
# system's whole point is a remote production machine nobody is watching
# directly; a snapshot (and the near-real-time push it enables, see
# watch_registry_and_push.sh) per write is what makes "what just happened
# on the HPC" actually visible from bb-server1 without a delay for however
# many writes happen to accumulate first. Writes here are registrations,
# chunk start/finish, pause/resume -- rare enough that a snapshot+commit
# per write is unmeasurably cheap; raise OCEANICU_DB_BACKUP_EVERY_N_WRITES
# if that ever stops being true at some future write volume.
# ---------------------------------------------------------------------------

_DEFAULT_BACKUP_EVERY_N_WRITES = 1


def _backup_repo_dir(db_path: Path) -> Path:
    return db_path.parent / f"{db_path.name}.backups"


def _backup_write_count_path(db_path: Path) -> Path:
    return db_path.parent / f".{db_path.name}.backup_write_count"


def _maybe_backup_after_write(conn: sqlite3.Connection, db_path: Path) -> None:
    """Called right before closing a connection that actually wrote
    something (conn.total_changes > 0 -- read-only connections, e.g. from
    `list`/`show`, never trigger this). Best-effort throughout: a backup
    failure must never break the real command that triggered it, same
    spirit as _ensure_group_writable above."""
    if conn.total_changes <= 0:
        return
    try:
        n = int(os.environ.get("OCEANICU_DB_BACKUP_EVERY_N_WRITES", _DEFAULT_BACKUP_EVERY_N_WRITES))
    except ValueError:
        n = _DEFAULT_BACKUP_EVERY_N_WRITES
    if n <= 0:
        return  # explicitly disabled

    count_path = _backup_write_count_path(db_path)
    try:
        count = int(count_path.read_text().strip()) if count_path.exists() else 0
    except (ValueError, OSError):
        count = 0
    count += 1

    if count < n:
        try:
            count_path.write_text(str(count))
        except OSError:
            pass
        return

    try:
        _write_backup_snapshot_and_commit(conn, db_path, writes_covered=count)
        count_path.write_text("0")
    except Exception as exc:  # noqa: BLE001 -- best-effort, never fatal
        print(f"WARNING: DB backup snapshot failed (continuing anyway): {exc}", file=sys.stderr)
        # Don't reset the counter on failure -- retry at the next write
        # instead of silently going quiet for a full N-write cycle.
        try:
            count_path.write_text(str(count))
        except OSError:
            pass


def _write_backup_snapshot_and_commit(conn: sqlite3.Connection, db_path: Path, writes_covered: int) -> None:
    repo_dir = _backup_repo_dir(db_path)
    repo_dir.mkdir(parents=True, exist_ok=True)
    if not (repo_dir / ".git").exists():
        subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)

    snapshot_path = repo_dir / db_path.name
    # sqlite3's own backup API, not shutil.copy -- WAL-safe (takes a real
    # transactional snapshot, including anything only in the -wal file so
    # far), unlike a raw file copy which can catch the main file mid-write.
    dest = sqlite3.connect(str(snapshot_path))
    try:
        conn.backup(dest)
    finally:
        dest.close()

    git_env_args = [
        "-c", "user.email=experiment_tracking_backup@localhost",
        "-c", "user.name=experiment_tracking_backup",
    ]
    subprocess.run(["git", *git_env_args, "add", db_path.name], cwd=repo_dir, check=True)
    # Nothing to commit if this snapshot is byte-identical to the last one
    # (e.g. a write that got rolled back) -- diff-index exits non-zero only
    # when there ARE staged changes, so skip the commit rather than fail.
    staged = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=repo_dir).returncode != 0
    if staged:
        subprocess.run(
            ["git", *git_env_args, "commit", "-q", "-m",
             f"snapshot after {writes_covered} write(s), {datetime.now(timezone.utc).isoformat()}"],
            cwd=repo_dir, check=True,
        )


# ---------------------------------------------------------------------------
# experiments table
# ---------------------------------------------------------------------------

def add_experiment(
    conn: sqlite3.Connection, *, experiment_id: str, experiment_root: str, script: str, config: str,
    initial_date: str, stop_date: str, data_roots_file: Optional[str] = None,
    chunk_kind: str = "annual", chunk_multiplier: int = 1, np: int = 1,
    launcher: str = "srun", priority: int = 0, notes: Optional[str] = None,
    fabm: Optional[str] = None, chunk_delay_seconds: int = 0, user: Optional[str] = None,
) -> None:
    if launcher not in ("srun", "mpiexec"):
        raise ValueError(f"launcher must be 'srun' or 'mpiexec', got {launcher!r}")
    now = _now()
    conn.execute(
        """INSERT INTO experiments (experiment_id, experiment_root, script, config, data_roots_file,
               initial_date, stop_date, chunk_kind, chunk_multiplier, np, launcher, fabm,
               status, control, priority, chunk_delay_seconds, notes, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'not_started', 'run', ?, ?, ?, ?, ?)""",
        (experiment_id, experiment_root, script, config, data_roots_file, initial_date, stop_date,
         chunk_kind, chunk_multiplier, np, launcher, fabm, priority, chunk_delay_seconds,
         notes, now, now),
    )
    detail = (
        f"{chunk_multiplier} {chunk_kind} chunk(s) per step, {initial_date} -> {stop_date}, "
        f"priority={priority}, script={script}"
    )
    if chunk_delay_seconds:
        detail += f", chunk_delay_seconds={chunk_delay_seconds}"
    _log_history(conn, experiment_id, "added", detail, user=user)
    conn.commit()


def remove_experiment(conn: sqlite3.Connection, experiment_id: str, *, force: bool = False, user: Optional[str] = None) -> None:
    row = get_experiment(conn, experiment_id)
    if row is None:
        raise KeyError(f"no such experiment_id: {experiment_id!r}")
    if row["status"] == "in_progress" and not force:
        raise ValueError(
            f"{experiment_id!r} is in_progress -- pause it first, or pass force=True "
            f"if you're sure (this only removes registry/chunk-history rows, "
            f"it never touches files on disk)."
        )
    # Logged before the delete, not after -- history itself is never
    # deleted (no FK to experiments, see the schema's own comment), but it would
    # be a strange audit trail if its very last entry for a removed experiment
    # didn't mention the removal at all.
    _log_history(
        conn, experiment_id, "removed",
        "forced (was in_progress)" if force and row["status"] == "in_progress" else None,
        user=user,
    )
    conn.execute("DELETE FROM chunks WHERE experiment_id = ?", (experiment_id,))
    conn.execute("DELETE FROM experiments WHERE experiment_id = ?", (experiment_id,))
    conn.commit()


def get_experiment(conn: sqlite3.Connection, experiment_id: str) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM experiments WHERE experiment_id = ?", (experiment_id,)).fetchone()


def sbatch_resource_args(np: int, cores_per_node: Optional[int] = None) -> list[str]:
    """sbatch options that fit `np` MPI tasks on as few whole nodes as possible, overriding
    run_chunk.slurm's fixed header (--nodes=3 --ntasks-per-node=64), so a 125-task job asks
    for 1 node and a 183-task one for 2. Cores per node from OCEANICU_CORES_PER_NODE (default 128)."""
    cpn = cores_per_node or int(os.environ.get("OCEANICU_CORES_PER_NODE", "128"))
    np = max(1, int(np))
    nodes = -(-np // cpn)
    return [f"--nodes={nodes}", f"--ntasks-per-node={-(-np // nodes)}"]


def list_experiments(
    conn: sqlite3.Connection, *, status: Optional[str] = None, sort: Optional[str] = None,
) -> list[sqlite3.Row]:
    if sort is not None and sort not in _SORT_ORDER_BY:
        raise ValueError(f"unknown sort key {sort!r}, must be one of {LIST_SORT_KEYS}")
    order_by = _SORT_ORDER_BY[sort or "priority"]
    where, params = [], []
    if status:
        where.append("status = ?"); params.append(status)
    if sort == "upcoming":
        where.append(_UPCOMING_WHERE); params.append(EXIT_CODE_ORPHANED)
    sql = "SELECT * FROM experiments e" + (" WHERE " + " AND ".join(where) if where else "")
    return conn.execute(f"{sql} ORDER BY {order_by}", params).fetchall()


def _set_experiment_field(
    conn: sqlite3.Connection, experiment_id: str, column: str, value, event: str,
    user: Optional[str], *, repr_values: bool = False,
) -> None:
    """UPDATE one experiments column (a fixed name from the set_* functions
    below, never user input) and log "old -> new" under *event*."""
    old = get_experiment(conn, experiment_id)
    if old is None:
        raise KeyError(f"no such experiment_id: {experiment_id!r}")
    conn.execute(
        f"UPDATE experiments SET {column} = ?, updated_at = ? WHERE experiment_id = ?",
        (value, _now(), experiment_id),
    )
    fmt = repr if repr_values else str
    _log_history(conn, experiment_id, event, f"{fmt(old[column])} -> {fmt(value)}", user=user)
    conn.commit()


def set_priority(conn: sqlite3.Connection, experiment_id: str, priority: int, user: Optional[str] = None) -> None:
    _set_experiment_field(conn, experiment_id, 'priority', priority, 'priority_changed', user)


def set_data_roots_file(
    conn: sqlite3.Connection, experiment_id: str, data_roots_file: Optional[str], user: Optional[str] = None,
) -> None:
    """Change which data-roots file an experiment's chunks use, same reason
    experiment_root itself can be relative (see resolve_experiment_root): the machine
    that added an experiment doesn't always know the right data-roots file for
    wherever it actually ends up running, or that may simply change over
    the experiment's lifetime (new data mount, different machine). Read fresh at
    each chunk hand-off (chunk_runner.py resolves it against experiment_root the
    same way as script/config, if it's a bare filename), same
    next-hand-off-only semantics as set_priority/set_chunk_delay."""
    _set_experiment_field(conn, experiment_id, 'data_roots_file', data_roots_file, 'data_roots_file_changed', user, repr_values=True)


def set_np(conn: sqlite3.Connection, experiment_id: str, np: int, user: Optional[str] = None) -> None:
    """Change an experiment's process count, e.g. after finding the original --np
    was wrong for the actual production machine's node layout. Read fresh
    at each chunk hand-off, same next-hand-off-only semantics as
    set_priority/set_chunk_delay -- never affects a chunk already
    running."""
    _set_experiment_field(conn, experiment_id, 'np', np, 'np_changed', user)


def set_launcher(conn: sqlite3.Connection, experiment_id: str, launcher: str, user: Optional[str] = None) -> None:
    """Change an experiment's launcher (srun/mpiexec), e.g. after registering
    it with the wrong one for the machine it's actually going to run on.
    Same next-hand-off-only semantics as set_np/set_priority/
    set_chunk_delay -- never affects a chunk already running."""
    if launcher not in ("srun", "mpiexec"):
        raise ValueError(f"launcher must be 'srun' or 'mpiexec', got {launcher!r}")
    _set_experiment_field(conn, experiment_id, 'launcher', launcher, 'launcher_changed', user)


def set_notes(conn: sqlite3.Connection, experiment_id: str, notes: Optional[str], user: Optional[str] = None) -> None:
    """Change an experiment's free-text notes, e.g. to record why it was
    paused or what a rerun fixed, without needing direct DB access. Same
    next-hand-off-only semantics as set_np/set_launcher/set_priority for
    consistency, though notes itself has no runtime effect on chunk
    execution -- it's purely a human-facing record."""
    _set_experiment_field(conn, experiment_id, 'notes', notes, 'notes_changed', user, repr_values=True)


def rename_experiment(
    conn: sqlite3.Connection, experiment_id: str, *,
    new_experiment_id: Optional[str] = None,
    new_experiment_root: Optional[str] = None,
    force: bool = False,
    user: Optional[str] = None,
) -> None:
    """Change an experiment's experiment_id and/or experiment_root, keeping
    its chunk and history records (history rows are rewritten to the new id).

    No filesystem access: experiment_root is stored as given. Moving the
    directory is the caller's job (cmd_rename), done FIRST. PRAGMA defer_foreign_keys makes updating the
    referenced primary key safe within the transaction.
    """
    row = get_experiment(conn, experiment_id)
    if row is None:
        raise KeyError(f"no such experiment_id: {experiment_id!r}")
    if row["status"] == "in_progress" and not force:
        raise ValueError(
            f"{experiment_id!r} is in_progress -- pause it first, or pass force=True "
            f"if you're sure."
        )

    new_id = new_experiment_id or experiment_id
    new_root = new_experiment_root or row["experiment_root"]
    if new_experiment_id is None and new_experiment_root is None:
        raise ValueError("rename_experiment: nothing to change -- pass new_experiment_id and/or new_experiment_root")
    if new_id != experiment_id and get_experiment(conn, new_id) is not None:
        raise ValueError(f"{new_id!r} already exists -- refusing to clobber it")

    id_changed = new_id != experiment_id
    root_changed = new_root != row["experiment_root"]

    if id_changed:
        conn.execute("PRAGMA defer_foreign_keys=ON")
        conn.execute("UPDATE chunks SET experiment_id = ? WHERE experiment_id = ?", (new_id, experiment_id))
        conn.execute("UPDATE history SET experiment_id = ? WHERE experiment_id = ?", (new_id, experiment_id))
    conn.execute(
        "UPDATE experiments SET experiment_id = ?, experiment_root = ?, updated_at = ? WHERE experiment_id = ?",
        (new_id, new_root, _now(), experiment_id),
    )

    detail_parts = []
    if id_changed:
        detail_parts.append(f"experiment_id {experiment_id!r} -> {new_id!r}")
    if root_changed:
        detail_parts.append(f"experiment_root {row['experiment_root']!r} -> {new_root!r}")
    _log_history(conn, new_id, "renamed", "; ".join(detail_parts), user=user)
    conn.commit()


def log_cleaned(
    conn: sqlite3.Connection, experiment_id: str, removed_files: list, user: Optional[str] = None,
) -> None:
    """Audit-log entry for oceanicu_experiments.py's `clean` command --
    the file deletion itself is done by the caller; this records it."""
    _log_history(conn, experiment_id, "cleaned", f"removed: {', '.join(removed_files)}", user=user)
    conn.commit()


def set_chunk_delay(
    conn: sqlite3.Connection, experiment_id: str, chunk_delay_seconds: int, user: Optional[str] = None,
) -> None:
    """Persistent, per-experiment pacing (see the schema's own comment on this
    column): wait this many seconds before EACH future resubmission of
    this experiment's own chunks, or before picking it up as the next queued
    experiment. Unlike DELAY_ALL (a global, one-shot TIMED pause), this has no
    expiry -- 0 (the default) means no delay; set back to 0 to cancel.
    Takes effect on the very next hand-off, never retroactively, same as
    set_priority/set_stop_date/set_chunk_settings."""
    _set_experiment_field(conn, experiment_id, 'chunk_delay_seconds', chunk_delay_seconds, 'chunk_delay_changed', user)


def set_stop_date(conn: sqlite3.Connection, experiment_id: str, stop_date: str, user: Optional[str] = None) -> None:
    """Change an experiment's target end date, including while it's mid-experiment (e.g.
    currently at 2035, decide to stop at 2050 instead of 2099). Nothing
    caches stop_date -- chunk_runner.py and recompute_experiment_status both read
    it fresh from this row every time, so this takes effect on the very
    next chunk with no other bookkeeping needed. Shrinking it below a
    date already reached just means the experiment is already 'done' towards its
    (revised) goal -- it does not undo or delete any chunk already run
    past the new date."""
    _set_experiment_field(conn, experiment_id, 'stop_date', stop_date, 'stop_date_changed', user)
    recompute_experiment_status(conn, experiment_id)


def set_start_date(conn: sqlite3.Connection, experiment_id: str, initial_date: str, user: Optional[str] = None) -> None:
    """Change an experiment's own start date (the initial_date column) --
    unlike set_stop_date, this is only meaningful BEFORE the experiment's
    first chunk has actually run: next_chunk_start (see its own docstring)
    falls back to initial_date only when there's no 'done' chunk on record
    yet; once chunk 0 exists, next_chunk_start always uses the chunks'
    own history instead, so changing this has no practical effect on what
    runs next until a rerun/reset (chunk_index=0) drops every chunk row
    first. No recompute_experiment_status call needed -- unlike stop_date,
    initial_date plays no part in status derivation."""
    _set_experiment_field(conn, experiment_id, 'initial_date', initial_date, 'initial_date_changed', user)


def chunk_delay_sentinel_path(conn: sqlite3.Connection) -> Path:
    """Path of the DELAY_ALL sentinel, next to the registry DB (as PAUSE_ALL):
    a timed pause of every hand-off. Content = delay in seconds, counted from
    the file's mtime; checked before each self-resubmission, which waits out
    the remainder and then proceeds. `echo 3600 > <path>` delays an hour;
    `rm` cancels. Never stops a running chunk.
    """
    row = conn.execute("PRAGMA database_list").fetchone()
    db_file = row["file"] if row is not None else None
    if not db_file:
        raise RuntimeError("could not determine the open database's file path")
    return Path(db_file).parent / "DELAY_ALL"


def get_chunk_delay_remaining(conn) -> float:
    """Seconds still remaining on the DELAY_ALL sentinel (see its own
    docstring), 0.0 if absent, unreadable, or already expired. (A read-only
    ssh:// snapshot has no sentinel files: always 0.0 there.)"""
    try:
        path = Path(chunk_delay_sentinel_path(conn))
    except RuntimeError:
        return 0.0
    if not path.exists():
        return 0.0
    try:
        delay_seconds = float(path.read_text().strip())
        resume_time = path.stat().st_mtime + delay_seconds
    except (ValueError, OSError):
        return 0.0
    remaining = resume_time - time.time()
    return remaining if remaining > 0 else 0.0


def pause_all_sentinel_path(conn: sqlite3.Connection) -> Path:
    """Path of the PAUSE_ALL sentinel: always right next to whatever
    registry DB file *conn* actually has open (via PRAGMA database_list,
    not a hardcoded location) -- so it's automatically correct on any
    machine/folder layout the DB happens to live on, no matter which one
    that is. `touch <this path>` pauses every experiment; `rm` resumes them.
    (A read-only ssh:// snapshot has no sentinel files.)"""
    row = conn.execute("PRAGMA database_list").fetchone()
    db_file = row["file"] if row is not None else None
    if not db_file:
        raise RuntimeError("could not determine the open database's file path")
    return Path(db_file).parent / "PAUSE_ALL"


def _control_or_pause_all(conn: sqlite3.Connection, experiment_id: str) -> bool:
    """The half of is_paused that lives with the DB (the control column, and
    the PAUSE_ALL sentinel next to the DB file); is_paused adds the
    per-experiment PAUSE file."""
    if Path(pause_all_sentinel_path(conn)).exists():
        return True
    row = get_experiment(conn, experiment_id)
    return row is not None and row["control"] in ("pause_requested", "paused")


def resolve_experiment_root(experiment_root: str) -> str:
    """Resolve a relative experiment_root against this machine's
    $OCEANICU_EXPERIMENT_ROOT_BASE (per machine, not in the DB), so an
    experiment can be registered without knowing where it will run. Absolute
    paths are returned unchanged.
    """
    if Path(experiment_root).is_absolute():
        return experiment_root
    base = os.environ.get("OCEANICU_EXPERIMENT_ROOT_BASE")
    if not base:
        raise RuntimeError(
            f"experiment_root {experiment_root!r} is relative but OCEANICU_EXPERIMENT_ROOT_BASE is not "
            f"set in the environment on this machine -- export "
            f"OCEANICU_EXPERIMENT_ROOT_BASE=/abs/path (each machine that touches this "
            f"experiment's files sets its own), or register the experiment with an absolute "
            f"--experiment-root instead."
        )
    return str(Path(base) / experiment_root)


def is_paused(conn, experiment_id: str, experiment_root: Optional[str] = None) -> bool:
    """True if EITHER the DB control column, the PAUSE_ALL sentinel (see
    _control_or_pause_all), OR the per-experiment `<experiment_root>/PAUSE`
    file (a relative experiment_root is resolved against this machine's
    OCEANICU_EXPERIMENT_ROOT_BASE, see resolve_experiment_root) says to pause. Checked before every chunk launch and before every
    self-resubmission -- never mid-chunk, so a currently-running chunk
    always finishes cleanly first."""
    if _control_or_pause_all(conn, experiment_id):
        return True
    if experiment_root and (Path(resolve_experiment_root(experiment_root)) / "PAUSE").exists():
        return True
    return False


# Experiments (table alias e) a finishing job chain may pick up next; one parameter,
# EXIT_CODE_ORPHANED. Shared by _not_started_candidates and `list --sort upcoming`.
_UPCOMING_WHERE = (
    "e.control = 'run' AND (e.status = 'not_started' OR (e.status = 'failed' AND ("
    "e.resume_from_snapshot = 1 OR (SELECT c.exit_code FROM chunks c "
    "WHERE c.experiment_id = e.experiment_id ORDER BY c.chunk_index DESC LIMIT 1) = ?)))"
)


def _not_started_candidates(conn: sqlite3.Connection) -> list:
    """experiment_id + experiment_root for every control='run' experiment a finishing job
    chain may pick up next, priority order (higher first, experiment_id as tiebreak) --
    the DB half of next_experiment_to_start; the per-candidate PAUSE-file check follows,
    one candidate at a time. Two kinds, ranked together by priority:

    - not_started;
    - failed because its last chunk was interrupted from outside and is waiting to be
      continued from a restart snapshot: flagged by `rerun --from-snapshot`, or orphaned
      (EXIT_CODE_ORPHANED: HPC maintenance, node failure). A plain `kill` (EXIT_CODE_KILLED
      without the flag) is a deliberate stop and is left alone, as is a model failure."""
    rows = conn.execute(
        f"SELECT e.experiment_id, e.experiment_root FROM experiments e WHERE {_UPCOMING_WHERE} "
        "ORDER BY e.priority DESC, e.experiment_id",
        (EXIT_CODE_ORPHANED,),
    ).fetchall()
    return [dict(r) for r in rows]


def next_experiment_to_start(conn) -> Optional[str]:
    """Highest-priority experiment_id to pick up next and not paused -- what a
    run_chunk.slurm job chain starts once its current experiment reaches stop_date:
    one not started yet, or one whose last chunk was interrupted and waits to be
    continued from a restart snapshot (see _not_started_candidates). None if there is
    none. Always called by
    whichever machine is about to actually pick up the next experiment (the
    production machine), so per-candidate PAUSE-file checks (via
    is_paused, see there) correctly use ITS OWN filesystem view of each
    experiment_root."""
    if Path(pause_all_sentinel_path(conn)).exists():
        return None
    for row in _not_started_candidates(conn):
        if not is_paused(conn, row["experiment_id"], row["experiment_root"]):
            return row["experiment_id"]
    return None


def set_chunk_settings(
    conn: sqlite3.Connection, experiment_id: str, *, chunk_kind: Optional[str] = None,
    chunk_multiplier: Optional[int] = None, user: Optional[str] = None,
) -> None:
    """Change chunk size for the REMAINING (not-yet-run) part of an experiment.
    Already-completed chunks and their date-based restart filenames are
    untouched -- the next chunk simply picks up the new size."""
    old = get_experiment(conn, experiment_id)
    if old is None:
        raise KeyError(f"no such experiment_id: {experiment_id!r}")
    fields, params = [], []
    if chunk_kind is not None:
        fields.append("chunk_kind = ?"); params.append(chunk_kind)
    if chunk_multiplier is not None:
        fields.append("chunk_multiplier = ?"); params.append(chunk_multiplier)
    if not fields:
        return
    fields.append("updated_at = ?"); params.append(_now())
    params.append(experiment_id)
    conn.execute(f"UPDATE experiments SET {', '.join(fields)} WHERE experiment_id = ?", params)
    changes = []
    if chunk_kind is not None and chunk_kind != old["chunk_kind"]:
        changes.append(f"chunk_kind: {old['chunk_kind']} -> {chunk_kind}")
    if chunk_multiplier is not None and chunk_multiplier != old["chunk_multiplier"]:
        changes.append(f"chunk_multiplier: {old['chunk_multiplier']} -> {chunk_multiplier}")
    if changes:
        _log_history(conn, experiment_id, "chunk_settings_changed", "; ".join(changes), user=user)
    conn.commit()


def set_control(conn: sqlite3.Connection, experiment_id: str, control: str, user: Optional[str] = None) -> None:
    if control not in EXPERIMENT_CONTROLS:
        raise ValueError(f"control must be one of {EXPERIMENT_CONTROLS}, got {control!r}")
    if get_experiment(conn, experiment_id) is None:
        raise KeyError(f"no such experiment_id: {experiment_id!r}")
    conn.execute(
        "UPDATE experiments SET control = ?, updated_at = ? WHERE experiment_id = ?",
        (control, _now(), experiment_id),
    )
    # "pause_requested"/"run" are what oceanicu_experiments.py pause/resume
    # actually set -- named for what the user DID, not the raw column
    # value, so the history reads like an audit trail rather than a
    # column dump. "paused" is only ever set some other way (e.g. a
    # future direct API caller), kept as its own event for that case.
    event = {"pause_requested": "pause_requested", "run": "resumed", "paused": "paused"}[control]
    _log_history(conn, experiment_id, event, user=user)
    conn.commit()
    # Real, pre-existing inconsistency found 2026-08-28 while adding this
    # history log: neither this function nor chunk_runner.py's own
    # "already paused, not starting a new chunk" bail-out ever called
    # recompute_experiment_status, so the `status` column could lag `control`
    # indefinitely (is_paused() -- the check everything else actually
    # uses -- was always correct; only the displayed `status` enum was
    # stale). Fixed here since it's a one-line, clearly-safe addition
    # exactly where the inconsistency lives, not a separate unrelated
    # change.
    recompute_experiment_status(conn, experiment_id)


# ---------------------------------------------------------------------------
# chunks table
# ---------------------------------------------------------------------------

def next_chunk_index(conn: sqlite3.Connection, experiment_id: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(chunk_index), -1) + 1 AS n FROM chunks WHERE experiment_id = ?",
        (experiment_id,),
    ).fetchone()
    return int(row["n"])


def next_chunk_start(conn: sqlite3.Connection, experiment_id: str, initial_date: str) -> str:
    """Resume point: the stop of the last chunk on record, or the experiment's
    own initial_date if nothing has run yet. This is the ONLY source of
    truth for 'what's next' -- no separately-stored plan to drift from
    reality."""
    # MAX over YYYY-MM-DD strings is chronological.
    row = conn.execute(
        "SELECT MAX(stop) AS s FROM chunks WHERE experiment_id = ? AND status = 'done'",
        (experiment_id,),
    ).fetchone()
    return row["s"] if row and row["s"] else initial_date


def start_chunk(
    conn: sqlite3.Connection, *, experiment_id: str, chunk_index: int, start: str, stop: str,
    chunk_dir: str, load_restart: Optional[str], save_restart: str,
    slurm_job_id: Optional[str] = None, user: Optional[str] = None,
    script_sha256: Optional[str] = None, config_sha256: Optional[str] = None,
    submitted_host: Optional[str] = None, load_restart_time: Optional[str] = None,
) -> None:
    """Record a chunk as started -- inserts its row, flips the experiment to
    'in_progress', and logs a chunk_started history event.

    load_restart_time: which internal snapshot of *load_restart* this chunk
    was actually asked to resume from (see experiments.next_load_restart_time
    -- chunk_runner.py reads that pending, one-shot column and passes it
    straight through here). Recorded on this chunk's own row either way;
    when given, ALSO clears experiments.next_load_restart_time back to NULL
    in the same call -- consumed exactly once, never silently reused for a
    later chunk that never asked for it.
    """
    now = _now()

    # Compare against the most recent chunk still ON RECORD for this experiment
    # (BEFORE inserting this chunk's own row) -- catches a real, verifiable
    # edit to the driver script/config between attempts (a chunk blows up,
    # someone fixes a bug in the script, `rerun --from-current`, this
    # chunk_index runs again) without relying on anyone remembering to
    # mention it. Still correct across a rerun even though rerun_from
    # deletes the failed attempt's own row first: comparing against
    # whatever chunk IS still there (the last one that actually succeeded)
    # answers the same real question -- "did the script change since the
    # last chunk that ran" -- either way. None for the very first chunk of
    # an experiment (nothing to compare against yet).
    prev = conn.execute(
        "SELECT script_sha256, config_sha256 FROM chunks WHERE experiment_id = ? "
        "ORDER BY chunk_index DESC LIMIT 1",
        (experiment_id,),
    ).fetchone()
    if prev is not None:
        if script_sha256 and prev["script_sha256"] and script_sha256 != prev["script_sha256"]:
            _log_history(
                conn, experiment_id, "script_changed",
                f"{prev['script_sha256'][:12]} -> {script_sha256[:12]} (before chunk {chunk_index})",
                user=user,
            )
        if config_sha256 and prev["config_sha256"] and config_sha256 != prev["config_sha256"]:
            _log_history(
                conn, experiment_id, "config_changed",
                f"{prev['config_sha256'][:12]} -> {config_sha256[:12]} (before chunk {chunk_index})",
                user=user,
            )

    conn.execute(
        """INSERT INTO chunks (experiment_id, chunk_index, start, stop, chunk_dir,
               load_restart, load_restart_time, save_restart, slurm_job_id, submit_time,
               start_time, status, script_sha256, config_sha256, submitted_host)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', ?, ?, ?)""",
        (experiment_id, chunk_index, start, stop, chunk_dir, load_restart, load_restart_time,
         save_restart, slurm_job_id, now, now, script_sha256, config_sha256, submitted_host),
    )
    # One-shot: cleared on every chunk start, consumed or not, so a pending
    # request never carries over to a later chunk (chunk 0 loads no restart).
    conn.execute(
        "UPDATE experiments SET next_load_restart_time = NULL WHERE experiment_id = ?",
        (experiment_id,),
    )
    # Unconditional -- always bump updated_at on a new chunk start, not just
    # the first chunk's not_started->in_progress transition. Previously
    # guarded by `AND status != 'in_progress'`, which meant every chunk
    # after the first silently skipped this update (status was already
    # 'in_progress'), so `list --sort updated_at` went stale mid-run even
    # though a new chunks row/chunk_started history event landed each
    # time. finish_chunk's own updated_at bump (via recompute_experiment_
    # status, itself unconditional) already covered the finish side; this
    # brings the start side to parity. Per user, 2026-09-08.
    conn.execute(
        "UPDATE experiments SET status = 'in_progress', updated_at = ? WHERE experiment_id = ?",
        (now, experiment_id),
    )
    detail = f"chunk {chunk_index}: {start} -> {stop}"
    if load_restart:
        detail += f" (load_restart={load_restart}"
        detail += f", time={load_restart_time})" if load_restart_time else ")"
    _log_history(conn, experiment_id, "chunk_started", detail, user=user)
    conn.commit()


def finish_chunk(
    conn: sqlite3.Connection, *, experiment_id: str, chunk_index: int, exit_code: int,
    nan_detected: bool = False, user: Optional[str] = None,
) -> None:
    # status reflects only whether the chunk's process itself completed --
    # nan_detected is tracked as an independent quality flag (see
    # recompute_experiment_status), not folded into status. In practice a live
    # NaN detection also scancels the job (so exit_code != 0 anyway), but
    # a chunk that completes cleanly (exit 0) and is flagged nan_detected
    # by some other check afterwards should still count as reached/done,
    # landing the RUN in complete_with_warnings rather than failed.
    status = "done" if exit_code == 0 else "failed"
    conn.execute(
        """UPDATE chunks SET end_time = ?, exit_code = ?, nan_detected = ?, status = ?
           WHERE experiment_id = ? AND chunk_index = ?""",
        (_now(), exit_code, int(nan_detected), status, experiment_id, chunk_index),
    )
    event = "chunk_finished" if exit_code == 0 else "chunk_failed"
    detail = f"chunk {chunk_index} exit_code={exit_code}" + (" nan_detected" if nan_detected else "")
    _log_history(conn, experiment_id, event, detail, user=user)
    conn.commit()
    new_status = recompute_experiment_status(conn, experiment_id)
    # "a full simulation stops" (user, 2026-08-28): a terminal status --
    # reached stop_date (clean or with warnings) or failed outright --
    # gets its own top-level history entry distinct from the per-chunk
    # one above, so scanning history for "did this experiment ever finish" (or
    # "when did it finish") doesn't require re-deriving it from chunk
    # rows every time.
    if new_status in ("complete", "complete_with_warnings", "failed"):
        _log_history(conn, experiment_id, f"run_{new_status}", f"after chunk {chunk_index}", user=user)
        conn.commit()


ORPHAN_AGE = timedelta(days=4)


def chunk_orphan_state(row) -> str:
    """'alive', 'unknown' or 'orphaned' for a chunk row marked running.

    'unknown': squeue can't tell (unavailable, or no job id recorded) and the
    chunk started less than ORPHAN_AGE ago -- callers leave it alone, so a
    slow squeue never gets a live chunk marked failed. Shared by
    chunk_runner.py's start-of-chunk lock and reap_orphaned_chunks.py."""
    alive = is_slurm_job_running(row["slurm_job_id"])
    if alive:
        return "alive"
    if alive is None:
        started = row["start_time"]
        if not started or datetime.now(timezone.utc) - datetime.fromisoformat(started) <= ORPHAN_AGE:
            return "unknown"
    return "orphaned"


def is_slurm_job_running(job_id: Optional[str]) -> Optional[bool]:
    """True/False if squeue can tell us the job is still active; None if
    it can't be determined (no job_id recorded, squeue unavailable, or it
    errored) -- callers fall back to a time-based staleness check.
    Shared by chunk_runner.py's own start-of-chunk lock/
    orphan check and reap_orphaned_chunks.py's periodic watchdog sweep --
    single source of truth for "is this recorded job actually still
    alive," not duplicated logic that could quietly drift apart."""
    if not job_id:
        return None
    try:
        result = subprocess.run(
            ["squeue", "-h", "-j", str(job_id)], capture_output=True, text=True, timeout=15,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return bool(result.stdout.strip())


def cancel_slurm_job(job_id: str) -> tuple[bool, str]:
    """Best-effort `scancel <job_id>`. Returns (success, message).

    A failure here (job already gone,
    scancel unavailable, timeout) is reported but not fatal to the
    caller -- cmd_kill still marks the chunk failed in the DB regardless,
    since "no longer tracked as running" is the actual intent either way.
    """
    try:
        result = subprocess.run(
            ["scancel", str(job_id)], capture_output=True, text=True, timeout=15,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        return False, f"scancel unavailable/timed out: {exc}"
    if result.returncode != 0:
        return False, (result.stderr.strip() or result.stdout.strip() or f"scancel exited {result.returncode}")
    return True, "scancel issued"


def record_queue_command(conn: sqlite3.Connection, experiment_id: str, detail: str,
                          user: Optional[str] = None) -> None:
    """Log a queued command's result (its id, queued_by, queued_at, queue
    file; success or failure) to history, right after
    get_commands_and_update_registry.py applied it.

    *user* is entry['queued_by'] -- who queued it -- not the cron account that
    applied it; the action's own history entry keeps the applying account.
    """
    _log_history(conn, experiment_id, "queue_command", detail, user=user)
    conn.commit()


def list_running_chunks(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Every chunk currently marked 'running', across ALL experiments --
    the cross-experiment counterpart to get_running_chunk (which is
    scoped to one experiment_id, used as chunk_runner.py's own start-of-
    chunk lock). Used by reap_orphaned_chunks.py's periodic watchdog
    sweep to find every experiment that might have a stale 'running'
    chunk left behind by a job that died without chunk_runner.py itself
    getting the chance to record the failure (e.g. the whole job's
    cgroup OOM-killed at once, taking out chunk_runner.py along with the
    MPI ranks it was waiting on -- confirmed happening in production,
    2026-09-01)."""
    return conn.execute(
        "SELECT * FROM chunks WHERE status = 'running' ORDER BY experiment_id, chunk_index",
    ).fetchall()


def get_running_chunk(conn: sqlite3.Connection, experiment_id: str) -> Optional[sqlite3.Row]:
    """The chunk currently marked 'running' for this experiment, if any -- used
    as a lock: chunk_runner.py refuses to start a new chunk while one is
    already recorded as running (see chunk_runner.py's own liveness/
    staleness check for what happens if that recorded chunk turns out to
    be a crashed/orphaned job rather than a genuinely active one)."""
    return conn.execute(
        "SELECT * FROM chunks WHERE experiment_id = ? AND status = 'running' "
        "ORDER BY chunk_index DESC LIMIT 1",
        (experiment_id,),
    ).fetchone()


def get_chunk(conn: sqlite3.Connection, experiment_id: str, chunk_index: int) -> Optional[sqlite3.Row]:
    """One chunk's full row, by index, regardless of status -- unlike
    get_done_chunk_restart (which only ever returns something for a
    'done' row), this exists so a caller can tell the difference between
    "no such chunk", "it exists but isn't done", and "it's done but
    something else about it is wrong" -- see chunk_runner.py's own
    next_chunk_start/next_chunk_index consistency check, which needs
    exactly that distinction to fail loudly with a useful diagnostic
    instead of silently building a chunk_dir whose date range doesn't
    match its own numeric index."""
    return conn.execute(
        "SELECT * FROM chunks WHERE experiment_id = ? AND chunk_index = ?",
        (experiment_id, chunk_index),
    ).fetchone()


def get_done_chunk_restart(conn: sqlite3.Connection, experiment_id: str, chunk_index: int) -> Optional[str]:
    """save_restart path of a specific completed chunk -- what the NEXT
    chunk's --load-restart should point at."""
    row = conn.execute(
        "SELECT save_restart FROM chunks WHERE experiment_id = ? AND chunk_index = ? AND status = 'done'",
        (experiment_id, chunk_index),
    ).fetchone()
    return row["save_restart"] if row else None


def list_chunks(conn: sqlite3.Connection, experiment_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM chunks WHERE experiment_id = ? ORDER BY chunk_index", (experiment_id,)
    ).fetchall()


def log_job_submitted(conn: sqlite3.Connection, experiment_id: str, job_id: str,
                      user: Optional[str] = None) -> None:
    """Record a successful sbatch for this experiment, so `list` can show it as queued
    until its chunk starts (see queued_jobs)."""
    _log_history(conn, experiment_id, "job_submitted", f"job {job_id}", user=user)
    conn.commit()


def log_job_cancelled(conn: sqlite3.Connection, experiment_id: str, job_id: str,
                      user: Optional[str] = None) -> None:
    _log_history(conn, experiment_id, "job_cancelled", f"job {job_id}", user=user)
    conn.commit()


def queued_jobs(conn: sqlite3.Connection) -> dict[str, str]:
    """{experiment_id: job id} for experiments whose newest job_submitted /
    job_cancelled / chunk_started event is a job_submitted: a job is in SLURM's
    queue (or was, if it died before starting a chunk) and no chunk has started since."""
    rows = conn.execute(
        "SELECT h.experiment_id, h.event, h.detail FROM history h JOIN ("
        "  SELECT experiment_id, MAX(id) AS id FROM history"
        "  WHERE event IN ('job_submitted', 'job_cancelled', 'chunk_started') GROUP BY experiment_id"
        ") last ON h.id = last.id"
    ).fetchall()
    return {r["experiment_id"]: (r["detail"] or "").removeprefix("job ")
            for r in rows if r["event"] == "job_submitted"}


def get_latest_chunk_indices(conn: sqlite3.Connection) -> dict[str, int]:
    """{experiment_id: highest chunk_index reached so far} for every
    experiment that has at least one chunk row -- one grouped query for
    all experiments at once (not N+1 per-experiment lookups), so `list`
    can show each experiment's actual current chunk alongside its
    chunk_kind/chunk_multiplier config, not just the config that
    determines the SIZE of chunks it runs. An experiment with no chunks
    yet simply has no entry in the returned dict."""
    rows = conn.execute(
        "SELECT experiment_id, MAX(chunk_index) AS latest FROM chunks GROUP BY experiment_id"
    ).fetchall()
    return {r["experiment_id"]: r["latest"] for r in rows}


def rerun_from(
    conn: sqlite3.Connection, experiment_id: str, *, chunk_index: Optional[int] = None,
    user: Optional[str] = None, note: Optional[str] = None, force: bool = False,
    restart_time: Optional[str] = None, cancel_jobs: bool = True, from_snapshot: bool = False,
) -> int:
    """Drop the chunk records from *chunk_index* on, so the next submission
    redoes them; earlier chunks (and so the restart to load) are kept:

      chunk_index=None  redo the last chunk on record.
      chunk_index=N     redo chunk N onward.
      chunk_index=0     from scratch: the state right after `add` (see cmd_reset).

    Never starts anything and never touches files (chunk_runner archives an
    existing chunk_dir aside). A chunk still running is refused unless
    force=True, which first scancels its job (unless cancel_jobs=False, for
    --dry-run).

    restart_time: which snapshot of the redone chunk's restart file to load
    (for files holding several), stored as the one-shot
    experiments.next_load_restart_time. Not allowed for chunk 0.

    from_snapshot: for an interrupted LAST chunk (killed, orphaned, HPC
    maintenance) whose restart file holds intermediate snapshots
    (save_restart_interval). Its row is kept, marked failed, and
    experiments.resume_from_snapshot is set; the next chunk_runner.py start
    (which has netCDF4) then keeps the chunk as done up to its newest
    complete snapshot -- or *restart_time*, a snapshot in THAT chunk's own
    restart file -- and continues from it, or redoes the chunk whole if no
    snapshot is usable (see resume_chunk_at_snapshot / abandon_snapshot_resume).
    Returns 0 (no chunk row dropped).
    """
    row = get_experiment(conn, experiment_id)
    if row is None:
        raise KeyError(f"no such experiment_id: {experiment_id!r}")
    scancel_note = None
    if row["status"] == "in_progress":
        if not force:
            raise ValueError(
                f"{experiment_id!r} is in_progress -- pause it first (and wait for the running "
                f"chunk to actually finish -- pause never interrupts mid-chunk), kill it "
                f"(oceanicu-experiments kill), or pass force=True if you're sure (force also "
                f"scancels the live job first, same as kill does -- it never just drops the "
                f"chunk row out from under a job that's still actually running and writing to "
                f"its own chunk_dir)."
            )
        # force=True and genuinely in_progress: scancel the live job FIRST,
        # same as kill -- otherwise this would drop the row(s) out from
        # under a job still actually running, an orphaned-job situation
        # (job alive, DB no longer tracking it) this should never create
        # on purpose, only reap_orphaned_chunks.py cleaning up after one
        # that happened by accident.
        running = get_running_chunk(conn, experiment_id)
        if running is not None and running["slurm_job_id"]:
            if cancel_jobs:
                ok, msg = cancel_slurm_job(running["slurm_job_id"])
                scancel_note = f"scancel {running['slurm_job_id']}: {'ok' if ok else 'FAILED'} ({msg})"
            else:  # oceanicu_experiments.py --dry-run
                scancel_note = f"would scancel {running['slurm_job_id']} (dry run, not cancelled)"
    if chunk_index is None:
        row = conn.execute(
            "SELECT MAX(chunk_index) AS n FROM chunks WHERE experiment_id = ?", (experiment_id,)
        ).fetchone()
        if row is None or row["n"] is None:
            return 0  # nothing has run yet, nothing to rewind
        chunk_index = int(row["n"])
    if from_snapshot:
        last = conn.execute(
            "SELECT * FROM chunks WHERE experiment_id = ? ORDER BY chunk_index DESC LIMIT 1", (experiment_id,)
        ).fetchone()
        if last is None:
            raise ValueError(f"{experiment_id!r} has no chunks -- nothing to resume")
        if chunk_index is not None and chunk_index != last["chunk_index"]:
            raise ValueError(f"--from-snapshot resumes the last chunk ({last['chunk_index']}), not chunk {chunk_index}")
        if last["status"] == "done":
            raise ValueError(f"chunk {last['chunk_index']} finished normally -- nothing to resume")
        now = _now()
        if last["status"] == "running":
            exit_code = EXIT_CODE_KILLED if scancel_note else EXIT_CODE_ORPHANED
            conn.execute(
                "UPDATE chunks SET status = 'failed', exit_code = ?, end_time = COALESCE(end_time, ?) "
                "WHERE experiment_id = ? AND chunk_index = ?",
                (exit_code, now, experiment_id, last["chunk_index"]),
            )
        conn.execute(
            "UPDATE experiments SET control = 'run', resume_from_snapshot = 1, next_load_restart_time = ?, "
            "updated_at = ? WHERE experiment_id = ?",
            (restart_time, now, experiment_id),
        )
        detail = (f"chunk {last['chunk_index']} ({last['start']} -> {last['stop']}) to be continued from "
                  f"{'its snapshot ' + restart_time if restart_time else 'its newest complete snapshot'} "
                  f"at the next chunk start")
        if scancel_note:
            detail += f" -- forced while in_progress, {scancel_note}"
        if note:
            detail += f" -- {note}"
        _log_history(conn, experiment_id, "rerun", detail, user=user)
        conn.commit()
        recompute_experiment_status(conn, experiment_id)
        return 0

    if restart_time and chunk_index == 0:
        raise ValueError(
            "--restart-time needs a chunk that loads a restart -- chunk 0 starts from "
            "initial conditions; rerun from chunk 1 or later instead."
        )

    # Capture the hash of the chunk actually being redone BEFORE dropping
    # it: start_chunk's own script_changed/config_changed detection
    # compares the NEXT chunk against whatever's still in the chunks
    # table, but this DELETE is about to remove the very row that would
    # otherwise be compared against -- most visible when chunk_index is
    # the experiment's first chunk (nothing precedes it to fall back to), where
    # that automatic detection would otherwise have nothing to compare
    # against at all. Embedding it here means the information is never
    # lost even in that case -- just read from the rerun event's own text
    # instead of a separate script_changed event.
    dropped = conn.execute(
        "SELECT script_sha256, config_sha256 FROM chunks WHERE experiment_id = ? AND chunk_index = ?",
        (experiment_id, chunk_index),
    ).fetchone()

    cur = conn.execute(
        "DELETE FROM chunks WHERE experiment_id = ? AND chunk_index >= ?", (experiment_id, chunk_index)
    )
    n_dropped = cur.rowcount
    conn.execute(
        "UPDATE experiments SET control = 'run', next_load_restart_time = ?, resume_from_snapshot = 0, "
        "updated_at = ? WHERE experiment_id = ?",
        (restart_time, _now(), experiment_id),
    )
    detail = f"dropped {n_dropped} chunk(s) from index {chunk_index} onward"
    if dropped is not None and (dropped["script_sha256"] or dropped["config_sha256"]):
        detail += (f" (chunk {chunk_index} was script={(dropped['script_sha256'] or '?')[:12]} "
                   f"config={(dropped['config_sha256'] or '?')[:12]})")
    if scancel_note:
        detail += f" -- forced while in_progress, {scancel_note}"
    if restart_time:
        detail += f" -- restart_time={restart_time}"
    if note:
        detail += f" -- {note}"
    _log_history(conn, experiment_id, "rerun", detail, user=user)
    conn.commit()
    recompute_experiment_status(conn, experiment_id)
    return n_dropped


def resume_chunk_at_snapshot(
    conn: sqlite3.Connection, experiment_id: str, *, chunk_index: int, snapshot_date: str,
    snapshot_time: str, detail: str = "", user: Optional[str] = None,
) -> None:
    """Act on `rerun --from-snapshot`: keep interrupted chunk *chunk_index* as
    done up to *snapshot_date* (YYYY-MM-DD; its chunk_dir keeps its original
    name), and have the next chunk load that snapshot (*snapshot_time*, ISO)
    from its restart file -- not the file's last record, which may be the one
    being written when it was killed."""
    row = get_chunk(conn, experiment_id, chunk_index)
    if row is None or row["status"] != "failed":
        raise ValueError(f"chunk {chunk_index} of {experiment_id!r} is not an interrupted (failed) chunk")
    if not (row["start"] < snapshot_date < row["stop"]):
        raise ValueError(f"snapshot {snapshot_date} is not inside chunk {chunk_index} ({row['start']} -> {row['stop']})")
    conn.execute(
        "UPDATE chunks SET status = 'done', stop = ? WHERE experiment_id = ? AND chunk_index = ?",
        (snapshot_date, experiment_id, chunk_index),
    )
    conn.execute(
        "UPDATE experiments SET resume_from_snapshot = 0, next_load_restart_time = ?, updated_at = ? "
        "WHERE experiment_id = ?",
        (snapshot_time, _now(), experiment_id),
    )
    msg = (f"chunk {chunk_index} ({row['start']} -> {row['stop']}, exit_code={describe_exit_code(row['exit_code'])}) "
           f"kept up to its snapshot {snapshot_time}; the next chunk continues from there")
    _log_history(conn, experiment_id, "resumed_from_snapshot", msg + (f" -- {detail}" if detail else ""), user=user)
    conn.commit()
    recompute_experiment_status(conn, experiment_id)


def abandon_snapshot_resume(
    conn: sqlite3.Connection, experiment_id: str, *, chunk_index: int, reason: str, user: Optional[str] = None,
) -> None:
    """`rerun --from-snapshot` found no usable snapshot: drop chunk *chunk_index*
    so it is redone whole, as a plain `rerun --from-current` would."""
    conn.execute("DELETE FROM chunks WHERE experiment_id = ? AND chunk_index >= ?", (experiment_id, chunk_index))
    conn.execute(
        "UPDATE experiments SET resume_from_snapshot = 0, next_load_restart_time = NULL, updated_at = ? "
        "WHERE experiment_id = ?",
        (_now(), experiment_id),
    )
    _log_history(conn, experiment_id, "rerun",
                 f"no usable snapshot in chunk {chunk_index} ({reason}) -- redoing it from its start", user=user)
    conn.commit()
    recompute_experiment_status(conn, experiment_id)


def recompute_experiment_status(conn: sqlite3.Connection, experiment_id: str) -> str:
    """Derive the experiment-level status from its chunk history -- 'complete' is
    reserved for a genuinely clean finish (see module docstring); an experiment
    that reached its stop_date via a retried or NaN-recovered chunk lands
    in 'complete_with_warnings' instead, so a clean pass is visible at a
    glance without reading chunk history."""
    experiment = get_experiment(conn, experiment_id)
    if experiment is None:
        raise KeyError(f"no such experiment_id: {experiment_id!r}")
    chunks = list_chunks(conn, experiment_id)
    now = _now()

    if not chunks:
        new_status = "not_started"
    elif any(c["status"] == "running" for c in chunks):
        new_status = "in_progress"
    elif chunks[-1]["status"] == "failed":
        new_status = "failed"
    else:
        done = [c for c in chunks if c["status"] == "done"]
        # String comparison: valid because every date is stored as YYYY-MM-DD
        # (oceanicu_experiments.py's _date_arg, chunk_runner's strftime).
        reached_end = bool(done) and done[-1]["stop"] >= experiment["stop_date"]
        any_warning = any(c["status"] == "failed" or c["nan_detected"] for c in chunks)
        if reached_end and not any_warning:
            new_status = "complete"
        elif reached_end:
            new_status = "complete_with_warnings"
        elif experiment["control"] in ("paused", "pause_requested"):
            new_status = "paused"
        else:
            new_status = "in_progress"

    conn.execute(
        "UPDATE experiments SET status = ?, updated_at = ? WHERE experiment_id = ?",
        (new_status, now, experiment_id),
    )
    conn.commit()
    return new_status

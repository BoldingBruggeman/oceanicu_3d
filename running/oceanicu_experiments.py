#!/usr/bin/env python
"""oceanicu_experiments.py -- manage the production-experiment tracking registry.

Use --queue -- this is the default, correct way for almost everybody,
not a fallback for the rare case. Appends the exact same command, same
flags, same validation, to a local YAML file instead of touching a
registry directly -- no network path to anything required:

    oceanicu_experiments.py --queue ~/hpc_commands/queue_<you>.yaml add \\
                             --experiment-id ... --experiment-root ... --script ... --config ...
                             --initial-date 2015-01-01 --stop-date 2099-12-31
                             [--data-roots-file ...] [--chunk-kind annual]
                             [--chunk-multiplier 5] [--np 192] [--priority 0]
    oceanicu_experiments.py --queue ~/hpc_commands/queue_<you>.yaml <any write command below>

    # stage a new experiment's own files (filtered by --include, default
    # generated*.py/generated*.yaml) directly into its real, resolved
    # experiment_root (OCEANICU_EXPERIMENT_ROOT_BASE) -- doesn't touch
    # any registry, no --db needed:
    oceanicu_experiments.py stage --experiment-root ... --source-dir /wherever/you/generated/it

That queue directory is plain data, deliberately NOT part of this git
repo -- see EXPERIMENT_TRACKING.md "Command queue" for where it actually lives
and how it reaches the registry from there.

list/show are read-only: point them at the bb-server1 mirror from any
machine with an ssh:// path (a read-only snapshot, fetched per run; the
mirror itself may be a little behind the HPC):

    OCEANICU_EXPERIMENT_DB=ssh://oceanicu-relay/data/OceanICU/oceanicu_3d/experiments/submission_registry.sqlite

    oceanicu_experiments.py list   [--status in_progress] [--like MPI-ESM1-2-HR] [--sort upcoming]
    oceanicu_experiments.py show   --experiment-id ...              # experiment + full chunk history

Every WRITE command below also works without --queue, but only if you
run them on the machine that has the AUTHORITATIVE registry (an ssh://
snapshot refuses writes). A local copy of a mirror does NOT count:
pointing --db at one "succeeds" with no warning, writes into a copy with
no effect on the real thing, and vanishes next time a real push
overwrites it. On this project's actual HPC, nobody runs these directly
by hand at all -- see EXPERIMENT_TRACKING.md "Set up an experiment" before using any of
these without --queue. Grouped below by what they actually do, not
alphabetically:

    # Lifecycle -- bring an experiment's files/registry row into or out
    # of existence, or relocate/rename it (see stage, above, for the
    # local-file-only half of this):
    oceanicu_experiments.py add    --experiment-id ... --experiment-root ... --script ... --config ...
                             --initial-date 2015-01-01 --stop-date 2099-12-31
                             [--data-roots-file ...] [--chunk-kind annual]
                             [--chunk-multiplier 5] [--np 192] [--priority 0]
    oceanicu_experiments.py remove --experiment-id ... [--force]
    oceanicu_experiments.py rename --experiment-id ... [--new-experiment-id ...] [--new-experiment-root ...] [--force]
    oceanicu_experiments.py clean  --experiment-id ... [--force]   # rm generated*.py/generated*.yaml at its real experiment_root

    # Start / stop / kill -- whether and when chunks actually run:
    oceanicu_experiments.py submit-chunk --experiment-id ...   # sbatch run_chunk.slurm now; HPC only, never touches the registry
    oceanicu_experiments.py pause  --experiment-id ... | --all
    oceanicu_experiments.py resume --experiment-id ... | --all
    oceanicu_experiments.py kill   --experiment-id ...   # scancel the running chunk now, unlike pause
    oceanicu_experiments.py delay-all --seconds N | --clear

    # Alter the situation -- settings that take effect on the NEXT
    # chunk hand-off, never retroactively:
    oceanicu_experiments.py chunk-size --experiment-id ... --chunk-kind ... --chunk-multiplier ...
    oceanicu_experiments.py set-priority --experiment-id ... --priority ...
    oceanicu_experiments.py set-chunk-delay --experiment-id ... --seconds N   # persistent, per-experiment pacing
    oceanicu_experiments.py set-start-date --experiment-id ... --start-date ...   # only takes effect before chunk 0 runs
    oceanicu_experiments.py set-stop-date --experiment-id ... --stop-date ...
    oceanicu_experiments.py set-data-roots-file --experiment-id ... --path ...
    oceanicu_experiments.py set-np --experiment-id ... --np ...
    oceanicu_experiments.py set-launcher --experiment-id ... --launcher srun|mpiexec
    oceanicu_experiments.py set-notes --experiment-id ... --notes ...

    # Recovery -- rewind an experiment's own progress:
    oceanicu_experiments.py rerun  --experiment-id ... [--from-chunk N | --from-current | --from-scratch] [--note ...] [--force]
    oceanicu_experiments.py rerun  --experiment-id ... --from-snapshot [--restart-time ...] [--force]   # continue an interrupted chunk from its last restart snapshot
    oceanicu_experiments.py reset  --experiment-id ... [--note ...] [--force]   # = rerun --from-scratch, clearer name: back to just-added state

    # preview ANY of the above for real, against a scratch copy in /tmp,
    # without ever writing to the configured registry:
    oceanicu_experiments.py --dry-run <any command above>

pause/resume set the DB `control` column -- the normal, auditable way.
For a genuine HPC-overload emergency, `touch <experiment_root>/PAUSE` (one experiment)
works even if this tool or the DB itself is unreachable; for pausing
everything, see experiment_tracking.pause_all_sentinel_path (its location is
derived from wherever the registry DB actually lives, not a fixed path).
Either mechanism takes effect only between chunks, never mid-chunk -- a
currently-running chunk always finishes cleanly first, and needs a manual
resume to lift.

delay-all is different: a TIMED pause on an already-running system ("the
HPC needs to be used for something else for a while") -- the next
submission waits out the remainder then proceeds automatically, no manual
resume needed, and it's live-adjustable at any time by running `delay-all
--seconds N` again with a new value (see experiment_tracking.
chunk_delay_sentinel_path for the raw file, if this tool itself is
unreachable).
"""

from __future__ import annotations

import argparse
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import yaml

import experiment_tracking as rt

# Keys on the parsed argparse.Namespace that are about HOW the command
# runs, never part of the command's own meaning -- never serialized into
# a queued command (see _queue_command/get_commands_and_update_registry.py).
_QUEUE_EXCLUDE_KEYS = {"db", "dry_run", "queue", "cmd", "func"}

_EXPERIMENT_COLUMNS = [
    "experiment_id", "status", "control", "chunk_kind", "chunk_multiplier",
    "actual_chunk", "initial_date", "stop_date", "priority", "chunk_delay_seconds", "np",
    "updated_at",
]

# Shorter header labels for `list` only (lookups use the real column names).
_EXPERIMENT_COLUMN_LABELS = {
    "chunk_kind": "chunk",
    "chunk_multiplier": "multiplier",
    "actual_chunk": "actual",
    "chunk_delay_seconds": "delay",
    "next_load_restart_time": "pending restart-time",
}


def _cell(r, c: str):
    """r[c], tolerating a column that genuinely doesn't exist on this
    particular row -- e.g. a chunk fetched from an as-yet-unmigrated
    (read-only mirror) registry that predates a newer column like
    last_health_check. dict raises KeyError for a missing key,
    sqlite3.Row raises IndexError for the same thing -- catch both
    rather than assuming which container type r is. '' (not None) so
    the column still renders as an empty cell, not the literal string
    'None'."""
    try:
        return r[c]
    except (KeyError, IndexError):
        return ""


def _print_table(rows: list, columns: list[str], labels: dict[str, str] | None = None) -> None:
    labels = labels or {}
    if not rows:
        print("(none)")
        return
    # Width from the displayed label, not the column name.
    widths = {c: max(len(labels.get(c, c)), *(len(str(_cell(r, c))) for r in rows)) for c in columns}
    header = "  ".join(labels.get(c, c).ljust(widths[c]) for c in columns)
    print(header)
    print("  ".join("-" * widths[c] for c in columns))
    for r in rows:
        print("  ".join(str(_cell(r, c)).ljust(widths[c]) for c in columns))


def _resolve_real_db_path(args: argparse.Namespace):
    resolved = rt.resolve_db_path_arg(args.db)
    assert resolved is not None  # required=True (default) guarantees this, or raises
    return rt._parse_db_spec(resolved)  # Path, or RemoteSpec for an ssh:// snapshot


def _pull_snapshot_copy(real_db, scratch_db: Path) -> None:
    """Copy *real_db* to a fresh local file at *scratch_db* for a dry run
    (skipped when it does not exist yet: the dry run then starts empty). An
    ssh:// registry is fetched with rt.fetch_snapshot (consistent under WAL);
    nothing is ever written back."""
    if isinstance(real_db, rt.RemoteSpec):
        rt.fetch_snapshot(real_db, scratch_db)
    elif real_db.exists():
        shutil.copy2(real_db, scratch_db)


def _snapshot(db_path: Path) -> dict:
    """Full state worth comparing before/after: every experiment row, plus (for
    whichever experiment_id this invocation names, if any) its full chunk
    history -- cheap enough to just always capture both in full rather
    than trying to guess which command touches what. Works uniformly
    whether *db_path* exists yet or not -- connect() creates an empty
    schema either way, so an as-yet-nonexistent scratch DB just reads
    back as "no experiments", no special-casing needed."""
    with rt.connect(db_path) as conn:
        experiments = [dict(r) for r in rt.list_experiments(conn)]
        # actual_chunk is derived, not a real column (see cmd_list's own
        # identical merge) -- _EXPERIMENT_COLUMNS/_print_diff expect it on
        # every row regardless, so it has to be added here too or a
        # dry-run diff KeyErrors the moment it reaches that column.
        latest = rt.get_latest_chunk_indices(conn)
        for e in experiments:
            e["actual_chunk"] = latest.get(e["experiment_id"], "")
        chunks = {r["experiment_id"]: [dict(c) for c in rt.list_chunks(conn, r["experiment_id"])] for r in experiments}
        history = {r["experiment_id"]: [dict(h) for h in rt.list_history(conn, r["experiment_id"])] for r in experiments}
    return {"experiments": experiments, "chunks": chunks, "history": history}


def _print_diff(before: dict, after: dict) -> None:
    before_experiments = {r["experiment_id"]: r for r in before["experiments"]}
    after_experiments = {r["experiment_id"]: r for r in after["experiments"]}

    added = after_experiments.keys() - before_experiments.keys()
    removed = before_experiments.keys() - after_experiments.keys()
    changed = {
        rid for rid in (after_experiments.keys() & before_experiments.keys())
        if before_experiments[rid] != after_experiments[rid]
    }

    if not (added or removed or changed):
        print("No change to any experiment row.")
    for rid in sorted(added):
        print(f"+ {rid}: NEW")
        _print_table([after_experiments[rid]], _EXPERIMENT_COLUMNS)
    for rid in sorted(removed):
        print(f"- {rid}: REMOVED")
    for rid in sorted(changed):
        print(f"~ {rid}:")
        for key in _EXPERIMENT_COLUMNS:
            if before_experiments[rid][key] != after_experiments[rid][key]:
                print(f"    {key}: {before_experiments[rid][key]!r} -> {after_experiments[rid][key]!r}")

    for rid in sorted(added | changed):
        n_before = len(before["chunks"].get(rid, []))
        n_after = len(after["chunks"].get(rid, []))
        if n_before != n_after:
            print(f"    chunks: {n_before} -> {n_after}")
        h_before = before["history"].get(rid, [])
        h_after = after["history"].get(rid, [])
        if len(h_after) != len(h_before):
            print(f"    history: {len(h_before)} -> {len(h_after)} entries")
            for h in h_after[len(h_before):]:
                who = f" ({h['user']})" if h['user'] else ""
                print(f"      + {h['event']}{who}" + (f": {h['detail']}" if h['detail'] else ""))


def _preview_chunk_runner(scratch_db: Path, experiment_id: str) -> None:
    """What run_chunk.slurm's own chunk_runner.py call would actually do
    next for this experiment, given the (dry-run) registry state -- resolved
    dates, chunk directory, load/save-restart paths, the real launch
    command -- by really invoking chunk_runner.py --dry-run against the
    same scratch copy, not re-deriving/guessing the logic separately."""
    script = Path(__file__).resolve().parent / "chunk_runner.py"
    print(f"[dry-run] what run_chunk.slurm would do next for {experiment_id!r}:")
    result = subprocess.run(
        [sys.executable, str(script), "--db", str(scratch_db), "--experiment-id", experiment_id, "--dry-run"],
        capture_output=True, text=True,
    )
    output = result.stdout + result.stderr
    if "OCEANICU_EXPERIMENT_ROOT_BASE is not set" in output:
        print("    -- can't preview: experiment_root is relative and this machine has no "
              "OCEANICU_EXPERIMENT_ROOT_BASE set. NOT a real problem -- this is the same known "
              "limitation as the PAUSE-file check (see EXPERIMENT_TRACKING.md's \"One real "
              "limitation\" note): resolved on whichever machine actually runs the chunk, "
              "once that machine's OCEANICU_EXPERIMENT_ROOT_BASE is exported there. --")
        return
    for line in output.splitlines():
        print(f"    {line}")


def _queue_command(queue_path: Path, args: argparse.Namespace) -> int:
    """Append this command to a command-queue YAML file instead of
    touching a real registry at all -- for a registry with no network
    path to it (see EXPERIMENT_TRACKING.md "Command queue").
    get_commands_and_update_registry.py, run wherever the registry actually
    lives, later replays each pending
    entry through this exact same CLI (reconstructed from the stored
    args, as real --flag values) -- so queuing and running directly go
    through identical validation/behavior, nothing duplicated here."""
    if args.cmd in ("list", "show", "stage", "queue-result"):
        print(f"ERROR: {args.cmd!r} doesn't touch a registry -- nothing to queue.", file=sys.stderr)
        return 1

    queue_path = Path(queue_path)
    # Never create a missing --queue directory: a typo'd path would "succeed"
    # into a folder nothing reads. A new file in an existing folder is fine.
    if not queue_path.parent.is_dir():
        print(
            f"ERROR: {queue_path.parent} does not exist -- refusing to create it "
            f"(check for a typo in --queue). Create the folder yourself first if "
            f"this is genuinely a new location.",
            file=sys.stderr,
        )
        return 1
    if queue_path.exists():
        data = yaml.safe_load(queue_path.read_text()) or {}
    else:
        data = {}
    # Tolerate a bare list (the pre-wrapper format some older/hand-made
    # queue files still use) instead of crashing on .setdefault -- see
    # the matching normalization in get_commands_and_update_registry.py.
    if isinstance(data, list):
        data = {"commands": data}
    # A bare "commands:" parses as None, which setdefault keeps.
    commands = data.get("commands")
    if commands is None:
        commands = data["commands"] = []

    call_args = {k: v for k, v in vars(args).items() if k not in _QUEUE_EXCLUDE_KEYS}
    cmd_id = f"cmd-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(2)}"
    # Prepended, not appended -- newest entry on top for anyone eyeballing
    # the file by hand. get_commands_and_update_registry.py sorts by
    # queued_at before applying, and within the same second by position
    # (lower in the file = queued earlier), so this order is relied on.
    commands.insert(0, {
        "id": cmd_id,
        "action": args.cmd,
        "args": call_args,
        "queued_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "queued_by": rt._current_user(),
        "status": "pending",
        "applied_at": None,
        "note": None,
    })

    queue_path.write_text(yaml.safe_dump(data, sort_keys=False))
    print(f"queued {cmd_id}: {args.cmd} {call_args.get('experiment_id', '')}".rstrip())
    print(f"-- commit and push/rsync {queue_path} for it to actually cross to the registry's "
          f"own machine; nothing has been applied yet.")
    return 0


_STAGE_DEFAULT_INCLUDES = ["generated*.py", "generated*.yaml", "gotm.yaml", "fabm*.yaml"]
_STAGE_DEFAULT_EXCLUDE_DIRS = ["__pycache__"]
_STAGE_DEFAULT_EXCLUDE_PATTERNS = ["*.nc"]

_EXPERIMENT_DEFAULTS_PATH = Path(__file__).resolve().parent / "experiment_defaults.yaml"
# Fallback if experiment_defaults.yaml is ever missing (a partial/old
# deployment) -- must match that file's own values exactly. Never a hard
# crash just because this one file didn't make the trip; best-effort.
_EXPERIMENT_DEFAULTS_FALLBACK = {
    "chunk_kind": "annual",
    "chunk_multiplier": 1,
    "np": 1,
    "launcher": "srun",
    "priority": 0,
    "chunk_delay_seconds": 0,
    "data_roots_file": None,
    "notes": None,
    "fabm": None,
}


def _load_experiment_defaults() -> dict:
    """Single source of truth for `add`'s optional-flag defaults -- see
    experiment_defaults.yaml's own header for why it lives where it does."""
    try:
        loaded = yaml.safe_load(_EXPERIMENT_DEFAULTS_PATH.read_text()) or {}
    except OSError:
        loaded = {}
    return {**_EXPERIMENT_DEFAULTS_FALLBACK, **loaded}


_EXPERIMENT_DEFAULTS = _load_experiment_defaults()


def cmd_stage(args: argparse.Namespace) -> int:
    """rsync --source-dir directly into the experiment's REAL destination --
    resolve_experiment_root(experiment_root), i.e. exactly the same path
    chunk_runner.py/is_paused resolve against THIS machine's own
    OCEANICU_EXPERIMENT_ROOT_BASE -- not a separate staging area. Whatever
    machine runs `stage` (workstation, bb-server1) writes to its own local
    copy of that same relative-path tree; getting those files onto the
    HPC's own copy is a separate, filtered sync (see
    bin/pull_experiment_files.sh) using the same --include/--exclude
    pattern as here, kept small deliberately (see EXPERIMENT_TRACKING.md
    "Command queue") -- filtered to only the files that actually matter
    (driver script, utils module, config, plus the run's own gotm.yaml/
    fabm*.yaml -- see driver/scripts/fabm.py's own comments on why those
    two are bare, cwd-relative filenames rather than resolve_data_path'd
    ${VAR} references, and so need their own real per-run copy -- --include
    patterns, default generated*.py/generated*.yaml/gotm.yaml/fabm*.yaml)
    -- never the whole directory verbatim,
    since a real experiment_root commonly has __pycache__/, logs, restart
    files, and NetCDF output alongside the 2-3 files it actually needs
    (see this project's own NSe/experiments tree). For a later queued
    `add` to pick up: get_commands_and_update_registry.py verifies these
    files are actually present at the resolved experiment_root before
    registering the run, but doesn't copy them itself -- `stage` already
    wrote them to their real, final location directly. Doesn't touch any
    registry -- pure local file staging, --db/--dry-run/--queue don't
    apply here.

    rsync, not shutil: this is filtered by pattern, not by exact
    filename, so an include/exclude filter (rsync's own well-tested
    syntax) is the right tool -- not reinventing it with fnmatch/glob.

    --exclude (default *.nc) is a belt-and-braces guard, not the actual
    mechanism keeping output data out -- the default --include list is
    already a whitelist (generated*.py/generated*.yaml/gotm.yaml/fabm*.yaml
    only), so *.nc
    never matches it and is already excluded by the trailing catch-all
    below. This exists for the case where --include is later widened
    (e.g. to *) and this experiment_root already has real NetCDF output
    sitting right next to its driver script (a real risk here, since
    stage's destination now IS the real, eventually-populated experiment
    directory, not a separate empty staging area) -- rsync evaluates
    filter rules in order and stops at the first match, so putting this
    exclude BEFORE the include patterns means it always wins regardless
    of what --include ends up being, not just under the current
    defaults."""
    source_dir = Path(args.source_dir)
    if not source_dir.is_dir():
        print(f"ERROR: {source_dir}: not a directory", file=sys.stderr)
        return 1

    dest_dir = Path(rt.resolve_experiment_root(args.experiment_root))
    dest_dir.mkdir(parents=True, exist_ok=True)

    includes = args.include or _STAGE_DEFAULT_INCLUDES
    cmd = ["rsync", "-a", "--prune-empty-dirs"]
    for name in args.exclude_dir:
        cmd += ["--exclude", f"{name}/"]
    for pattern in args.exclude:
        cmd += ["--exclude", pattern]
    for pattern in includes:
        cmd += ["--include", pattern]
    # '*/' lets rsync descend; --prune-empty-dirs drops directories with no match.
    cmd += ["--include", "*/", "--exclude", "*"]
    cmd += [f"{source_dir}/", f"{dest_dir}/"]

    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        print(f"ERROR: rsync failed: {result.stderr.strip()}", file=sys.stderr)
        return 1

    staged = sorted(p for p in dest_dir.rglob("*") if p.is_file())
    if not staged:
        print(f"WARNING: nothing matched {includes} under {source_dir} -- "
              f"{dest_dir} is empty.", file=sys.stderr)
        return 1
    for p in staged:
        print(f"staged {p.relative_to(dest_dir)}")
    return 0


def _refuse_direct_unless_hpc(args: argparse.Namespace, what: str = "add") -> "str | None":
    """A direct (non---queue) `add` or `delay-all` against the real path is exactly the
    footgun documented in "Set up an experiment": bb-server1's mirror copy sits
    at the SAME path string as the authoritative registry on the HPC
    (deliberately, so push_registry_snapshot.sh needs no path
    translation), so a path-based check alone can't tell them apart --
    only the machine differs. OCEANICU_HPC=1 (set only by
    setup_experiment_tracking.sh's hpc role) is the actual signal. Returns an
    error message to print and abort on, or None to proceed.

    Exemptions, both legitimate and never the real mirror: --dry-run
    (already redirected to a throwaway scratch copy before this ever
    runs) and an obvious /tmp/ scratch path (this session's own, and
    EXPERIMENT_TRACKING.md's documented, testing convention -- the real
    registry is never there)."""
    if args.dry_run:
        return None
    db = rt.resolve_db_path_arg(args.db, required=False) or ""
    # Resolved: "/tmp/../data/real.sqlite" starts with "/tmp/" too.
    if db and "://" not in db and Path(db).resolve().is_relative_to("/tmp"):
        return None
    if os.environ.get("OCEANICU_HPC") == "1":
        return None
    return (
        f"refusing to {what} directly -- this doesn't look like the HPC "
        "(OCEANICU_HPC is not set) and the target isn't an obvious scratch "
        "path. Use --queue instead (the default, correct way -- see "
        "EXPERIMENT_TRACKING.md \"Set up an experiment\"), or export OCEANICU_HPC=1 if this "
        "really is the machine that owns the authoritative registry."
    )


def cmd_add(args: argparse.Namespace) -> int:
    refusal = _refuse_direct_unless_hpc(args)
    if refusal:
        print(f"ERROR: {refusal}", file=sys.stderr)
        return 1
    with rt.connect(args.db) as conn:
        rt.add_experiment(
            conn, experiment_id=args.experiment_id, experiment_root=args.experiment_root, script=args.script,
            config=args.config, initial_date=args.initial_date, stop_date=args.stop_date,
            data_roots_file=args.data_roots_file, chunk_kind=args.chunk_kind,
            chunk_multiplier=args.chunk_multiplier, np=args.np, launcher=args.launcher,
            priority=args.priority, notes=args.notes, fabm=args.fabm,
            chunk_delay_seconds=args.chunk_delay_seconds, user=rt._current_user(),
        )
    print(f"added {args.experiment_id!r}")
    return 0


def cmd_remove(args: argparse.Namespace) -> int:
    with rt.connect(args.db) as conn:
        try:
            rt.remove_experiment(conn, args.experiment_id, force=args.force, user=rt._current_user())
        except (KeyError, ValueError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
    print(f"removed {args.experiment_id!r} from the registry (files on disk untouched)")
    return 0


def cmd_rename(args: argparse.Namespace) -> int:
    """Rename an experiment's experiment_id and/or move its
    experiment_root -- for reusing/relocating an experiment (e.g.
    before `clean` + `stage`-ing a fresh copy of its generated files
    from a remote source) without losing its chunk/history record.

    A --new-experiment-root move is real disk I/O this function does
    itself (rename_experiment's own DB update never touches the
    filesystem -- see its docstring), so it must happen BEFORE the DB
    update, and never at all under --dry-run (the generic scratch-DB
    redirect in main() protects the SQLite side automatically, but does
    nothing for a real `shutil.move` performed here)."""
    if args.new_experiment_id is None and args.new_experiment_root is None:
        print("ERROR: nothing to do -- pass --new-experiment-id and/or --new-experiment-root", file=sys.stderr)
        return 1

    with rt.connect(args.db) as conn:
        row = rt.get_experiment(conn, args.experiment_id)
        if row is None:
            print(f"ERROR: no such experiment_id: {args.experiment_id!r}", file=sys.stderr)
            return 1

        old_root_resolved = None
        new_root_resolved = None
        if args.new_experiment_root is not None:
            old_root_resolved = Path(rt.resolve_experiment_root(row["experiment_root"]))
            new_root_resolved = Path(rt.resolve_experiment_root(args.new_experiment_root))
            if not old_root_resolved.is_dir():
                print(f"ERROR: {old_root_resolved} (current experiment_root, resolved) isn't a directory on "
                      f"this machine -- refusing to guess; run this from the machine that actually holds it.",
                      file=sys.stderr)
                return 1
            if new_root_resolved.exists():
                print(f"ERROR: {new_root_resolved} (new experiment_root, resolved) already exists -- "
                      f"refusing to overwrite it.", file=sys.stderr)
                return 1
            if args.dry_run:
                print(f"[dry-run] would mv {old_root_resolved} -> {new_root_resolved}")
            else:
                new_root_resolved.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(old_root_resolved), str(new_root_resolved))

        try:
            rt.rename_experiment(
                conn, args.experiment_id,
                new_experiment_id=args.new_experiment_id,
                new_experiment_root=args.new_experiment_root,
                force=args.force, user=rt._current_user(),
            )
        except (KeyError, ValueError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            if new_root_resolved is not None and not args.dry_run:
                print(f"WARNING: {old_root_resolved} was already moved to {new_root_resolved} before this "
                      f"failed -- the registry still has the OLD experiment_root on record. Move it back, "
                      f"or re-run rename with the same --new-experiment-root to finish the DB update.",
                      file=sys.stderr)
            return 1

    msg = f"renamed {args.experiment_id!r}"
    if args.new_experiment_id:
        msg += f" -> {args.new_experiment_id!r}"
    if args.new_experiment_root:
        msg += f", root moved to {args.new_experiment_root}"
    print(msg)
    return 0


def cmd_clean(args: argparse.Namespace) -> int:
    """Remove generated*.py/generated*.yaml at an experiment's real,
    resolved experiment_root -- the exact files/location `stage`
    writes to, so `clean` then `stage` is the intended pair for
    overwriting an experiment's generated files from a fresh remote
    source. Non-recursive, same as stage's own destination."""
    with rt.connect(args.db) as conn:
        row = rt.get_experiment(conn, args.experiment_id)
        if row is None:
            print(f"ERROR: no such experiment_id: {args.experiment_id!r}", file=sys.stderr)
            return 1
        if row["status"] == "in_progress" and not args.force:
            print(f"ERROR: {args.experiment_id!r} is in_progress -- pause it first, or pass --force "
                  f"if you're sure.", file=sys.stderr)
            return 1

        root = Path(rt.resolve_experiment_root(row["experiment_root"]))
        matches = sorted(root.glob("generated*.py")) + sorted(root.glob("generated*.yaml"))
        if not matches:
            print(f"no generated*.py/generated*.yaml files under {root} -- nothing to clean")
            return 0

        for f in matches:
            if args.dry_run:
                print(f"[dry-run] would remove {f}")
            else:
                f.unlink()
                print(f"removed {f}")

        if not args.dry_run:
            rt.log_cleaned(conn, args.experiment_id, [f.name for f in matches], user=rt._current_user())
    return 0


def cmd_kill(args: argparse.Namespace) -> int:
    """scancel the actually-running SLURM job for an experiment's current
    chunk, then mark that chunk failed -- for exactly the case `pause`
    doesn't cover: pause only takes effect at the NEXT chunk boundary, it
    never interrupts a chunk already running, so a paused experiment can
    still show status=running (correctly!) for a long time. This is the
    tool for "no, stop it now" without removing the experiment from the
    registry the way `remove` does.

    With --pending: instead scancel this experiment's jobs that are still
    PENDING in SLURM (found by the Comment label submit-chunk/run_chunk.slurm
    set), e.g. to resubmit them with other resources. Only a job_cancelled
    history line is written: a pending job has no chunk record yet."""
    if args.pending:
        return _kill_pending(args)
    user = rt._current_user()
    with rt.connect(args.db) as conn:
        running = rt.get_running_chunk(conn, args.experiment_id)
        if running is None:
            print(f"ERROR: no chunk currently marked running for {args.experiment_id!r} -- nothing to kill.",
                  file=sys.stderr)
            return 1
        chunk_index = running["chunk_index"]
        job_id = running["slurm_job_id"]
        if not job_id:
            print(f"ERROR: chunk {chunk_index} for {args.experiment_id!r} has no recorded slurm_job_id -- "
                  f"can't scancel it. (Use 'remove --force' instead if you just want the DB row gone.)",
                  file=sys.stderr)
            return 1
        if args.dry_run:
            ok, msg = True, "dry run, not cancelled"
        else:
            ok, msg = rt.cancel_slurm_job(job_id)
        if ok:
            print(f"scancel {job_id}: {msg}")
        else:
            print(f"WARNING: scancel {job_id} failed ({msg}) -- job may already be gone; "
                  f"marking the chunk failed in the DB anyway.", file=sys.stderr)
        rt.finish_chunk(conn, experiment_id=args.experiment_id, chunk_index=chunk_index,
                         exit_code=rt.EXIT_CODE_KILLED, nan_detected=False, user=user)
    print(f"{args.experiment_id}: chunk {chunk_index} (SLURM job {job_id}) killed and marked failed. "
          f"Resubmit it (submit-chunk) to continue from its newest complete restart snapshot, "
          f"or 'rerun --from-current' (or --from-chunk/--from-scratch) to redo it whole.")
    return 0


def _kill_pending(args: argparse.Namespace) -> int:
    import getpass
    out, why = _squeue(["-h", "-u", getpass.getuser(), "-t", "PENDING", "-o", "%i|%k"])
    if out is None:
        print(f"ERROR: {why}", file=sys.stderr)
        return 1
    jobs = [j for j, _, k in (line.partition("|") for line in out.splitlines()) if k.strip() == args.experiment_id]
    if not jobs:
        print(f"{args.experiment_id}: no pending job carries its name -- nothing to cancel.")
        return 0
    rc = 0
    for job in jobs:
        ok, msg = (True, "dry run, not cancelled") if args.dry_run else rt.cancel_slurm_job(job)
        print(f"scancel {job} (pending, {args.experiment_id}): {msg}")
        rc = rc or (0 if ok else 1)
        if ok and not args.dry_run:
            try:
                with rt.connect(args.db) as conn:
                    rt.log_job_cancelled(conn, args.experiment_id, job, user=rt._current_user())
            except Exception:  # noqa: BLE001
                pass
    return rc


def cmd_submit_chunk(args: argparse.Namespace) -> int:
    """Directly `sbatch run_chunk.slurm` for an ALREADY-REGISTERED
    experiment -- the one deliberate exception to get_commands_and_
    update_registry.py's own rule ("never calls sbatch, submitting a
    job is always a deliberate manual action"). For occasional manual
    use (e.g. queued from orca/bb-server1 via --queue when nobody's
    logged into HPC directly to run sbatch by hand) -- NOT a replacement
    for the routine self-resubmission chain, which stays exactly as
    automatic as before.

    Only reads the registry, for the experiment's np, which sets --nodes and
    --ntasks-per-node (rt.sbatch_resource_args); if that read fails the
    run_chunk.slurm header applies. After a successful sbatch it adds a
    job_submitted history line (best effort), so `list` shows `queued`. Just `cd running/ && sbatch
    --export=ALL,EXPERIMENT_ID=...`, mirroring run_chunk.slurm's own
    self-resubmission call exactly (same ALL, prefix for the same
    reason -- see its own comment on job 11233's HOME-dropping
    incident). This means it's safe to run from ANY machine's own
    oceanicu-experiments (including via --queue, where get_commands_and_
    update_registry.py's generic subprocess dispatch already handles
    any subcommand uniformly -- no special-casing needed there), not
    just the one that holds the real DB -- but the ACTUAL sbatch call
    only ever succeeds on a machine that's actually part of the SLURM
    cluster (the HPC) with run_chunk.slurm physically deployed there,
    same as every other SLURM-only command in this file.

    Does NOT accept --db / doesn't override OCEANICU_EXPERIMENT_DB --
    the submitted job inherits whatever's already in ITS OWN
    environment (ALL, prefix), exactly matching how run_chunk.slurm's
    own self-resubmission never re-specifies it either. Set up once via
    the HPC's own cron/shell environment, not re-plumbed per
    submission.

    Sources ~/.bashrc itself, in THIS process, before calling sbatch --
    per user, 2026-09-28: run_chunk.slurm used to do this internally,
    but that broke a manual `sbatch run_chunk.slurm` invocation (root
    cause not fully understood, but reproducible), so it was moved out
    to here instead. This path is the one that actually needs it: when
    triggered via --queue, the process calling this is get_commands_and_
    update_registry.py under cron, which has none of ~/.bashrc's
    effects (module/conda) the way an interactive login shell does --
    --export=ALL then carries THIS process's own (now-sourced)
    environment into the job. A manual sbatch run_chunk.slurm by hand
    never goes through this function at all, so it's unaffected either
    way."""
    script_dir = Path(__file__).resolve().parent
    run_chunk = script_dir / "run_chunk.slurm"
    if not run_chunk.is_file():
        print(f"ERROR: {run_chunk} not found -- submit-chunk only works on a machine with "
              f"run_chunk.slurm actually deployed (the HPC).", file=sys.stderr)
        return 1
    resources = ""
    try:  # nodes from the experiment's np; on any trouble run_chunk.slurm's header applies
        with rt.connect(args.db) as conn:
            exp = rt.get_experiment(conn, args.experiment_id)
        if exp is not None:
            resources = " ".join(rt.sbatch_resource_args(exp["np"])) + " "
    except Exception:  # noqa: BLE001
        pass
    sbatch_cmd = (
        f"sbatch {resources}--export=ALL,EXPERIMENT_ID={shlex.quote(args.experiment_id)} "
        f"{shlex.quote(str(run_chunk))}"
    )
    # bash -c so ~/.bashrc is sourced (module/conda for the cron/queue path)
    # in the shell that runs sbatch. `;` not `&&`: ~/.bashrc on scylla exits
    # non-zero without output, which must not block sbatch.
    result = subprocess.run(
        ["bash", "-c", f"source ~/.bashrc; {sbatch_cmd}"],
        cwd=script_dir, capture_output=True, text=True,
    )
    if result.returncode != 0:
        # Details on stderr: the queue dispatch records stderr as the note.
        output = (result.stdout + result.stderr).strip()
        if "sbatch" in output and "not found" in output:
            print("ERROR: sbatch not found -- submit-chunk only works on a machine that's "
                  "actually part of the SLURM cluster (the HPC), not orca/bb-server1. Queue it "
                  "with --queue instead, for get_commands_and_update_registry.py to apply on "
                  "HPC.", file=sys.stderr)
        else:
            print(f"ERROR: sbatch failed (rc={result.returncode}): {output}", file=sys.stderr)
        return 1
    print(result.stdout.strip())
    job_id = result.stdout.strip().split()[-1] if result.stdout.strip() else ""
    if job_id.isdigit():  # label for job-queue, best effort, like run_chunk.slurm's _submit
        try:
            subprocess.run(["scontrol", "update", f"JobId={job_id}", f"Comment={args.experiment_id}"],
                           capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            pass
        try:  # so `list` shows it as queued; best effort
            with rt.connect(args.db) as conn:
                rt.log_job_submitted(conn, args.experiment_id, job_id, user=rt._current_user())
        except Exception:  # noqa: BLE001
            pass
    return 0


def cmd_pull_code(args: argparse.Namespace) -> int:
    """`git pull` the oceanicu_3d checkout this script itself lives in --
    for queuing a code update (e.g. a chunk_runner.py/run_chunk.slurm fix)
    from orca/bb-server1 via --queue, when nobody's logged into the HPC
    directly to run it by hand. Same shape as cmd_submit_chunk's own
    exception to "nothing here touches the registry" -- no rt.connect(),
    no DB read/write of any kind, --db/--dry-run don't apply. Applied via
    get_commands_and_update_registry.py's own generic --queue dispatch,
    same as any other subcommand -- no special-casing needed there (see
    its own docstring: "this file never needs updating when a new
    oceanicu_experiments.py subcommand is added").

    Explicitly `origin claude` -- every real checkout this project uses
    (orca, bb-server1, shark) is on the `claude` branch, not whatever a
    bare `git pull` would fall back to via the checkout's own upstream
    tracking config (which may be unset or pointed at `main` on a
    checkout set up differently, e.g. the HPC's). `--ff-only` is
    deliberately NOT used -- if the HPC-side checkout ever has real
    local commits of its own (e.g. a hand-edited driver script fix,
    same real scenario pull_experiment_files.sh's own -u guards against
    for a different file), a plain (non-ff-only) pull's own merge/
    conflict behavior surfaces that loudly rather than silently
    overwriting it."""
    repo_root = Path(__file__).resolve().parent.parent
    if not (repo_root / ".git").is_dir():
        print(f"ERROR: {repo_root} is not a git checkout -- pull-code only works where "
              f"oceanicu_3d itself was cloned with git (the HPC's own checkout).", file=sys.stderr)
        return 1
    result = subprocess.run(["git", "-C", str(repo_root), "pull", "origin", "claude"], capture_output=True, text=True)
    output = (result.stdout + result.stderr).strip()
    if result.returncode != 0:
        # Details on stderr: the queue dispatch records stderr as the note.
        print(f"ERROR: git pull failed (rc={result.returncode}): {output}", file=sys.stderr)
        return 1
    if output:
        print(output)
    if args.no_ocean_post:
        return 0
    return _pull_ocean_post(args.ocean_post_dir)


# The conda env ocean-post's analyses run in on the HPC (`conda run -n ocean-stack ...`).
OCEAN_POST_ENV = "ocean-stack"
# This machine's ocean-post checkout, saved by `pull-code --ocean-post-dir` (gitignored).
OCEAN_POST_DIR_FILE = Path(__file__).resolve().parent / "ocean_post_dir.local"


def _git_root(path: Path) -> Optional[Path]:
    for d in (path, *path.parents):
        if (d / ".git").exists():
            return d
    return None


def _ocean_post_checkout(explicit: Optional[str] = None) -> tuple[Optional[Path], str]:
    """This machine's ocean-post git checkout, or (None, why). In order: *explicit*
    (`--ocean-post-dir`, then saved to OCEAN_POST_DIR_FILE for later pulls), the saved
    path, $OCEANICU_OCEAN_POST_DIR, then the installed ocean_post package (an editable
    install, ocean_post -> <checkout>/lib) through this interpreter or `conda run -n
    OCEAN_POST_ENV` -- the queue's cron job may have no conda on its PATH."""
    if explicit:
        root = _git_root(Path(explicit).expanduser())
        if root is None:
            return None, f"--ocean-post-dir {explicit} is not in a git checkout"
        OCEAN_POST_DIR_FILE.write_text(f"{root}\n")
        return root, ""
    for source, value in (("saved in " + OCEAN_POST_DIR_FILE.name,
                           OCEAN_POST_DIR_FILE.read_text().strip() if OCEAN_POST_DIR_FILE.is_file() else ""),
                          ("$OCEANICU_OCEAN_POST_DIR", os.environ.get("OCEANICU_OCEAN_POST_DIR", ""))):
        if value:
            root = _git_root(Path(value).expanduser())
            if root is None:
                return None, f"{value} ({source}) is not in a git checkout"
            return root, ""
    probe = "import ocean_post, pathlib; print(pathlib.Path(ocean_post.__file__).resolve().parent)"
    tried = []
    for label, cmd in (("this python", [sys.executable, "-c", probe]),
                       (f"conda env {OCEAN_POST_ENV!r}", ["conda", "run", "-n", OCEAN_POST_ENV, "python", "-c", probe])):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        except FileNotFoundError:
            tried.append(f"{label}: {cmd[0]} not found on PATH")
            continue
        except (OSError, subprocess.TimeoutExpired) as exc:
            tried.append(f"{label}: {exc}")
            continue
        lines = r.stdout.strip().splitlines()
        if r.returncode == 0 and lines:
            root = _git_root(Path(lines[-1]))
            if root is None:
                return None, f"ocean_post at {lines[-1]} is not in a git checkout (not an editable install)"
            return root, ""
        tried.append(f"{label}: ocean_post not importable")
    return None, ("no checkout found (" + "; ".join(tried) + ") -- queue `pull-code --ocean-post-dir "
                  "<path>` once to set it")


def _pull_ocean_post(explicit: Optional[str] = None) -> int:
    """`git pull --ff-only origin claude` in the ocean-post checkout, if there is one and
    it is on branch claude -- another branch is left alone rather than merged into. It is
    the production copy analyses run from: --ff-only never makes a merge commit there,
    a local commit or a conflicting edit fails the pull and is reported instead."""
    checkout, why = _ocean_post_checkout(explicit)
    if checkout is None:
        print(f"ocean-post: not pulled -- {why}")
        return 0
    branch = subprocess.run(["git", "-C", str(checkout), "branch", "--show-current"],
                            capture_output=True, text=True).stdout.strip()
    if branch != "claude":
        print(f"ocean-post: not pulled -- {checkout} is on branch {branch or '(detached)'!r}, not claude")
        return 0
    result = subprocess.run(["git", "-C", str(checkout), "pull", "--ff-only", "origin", "claude"],
                            capture_output=True, text=True)
    output = (result.stdout + result.stderr).strip()
    if result.returncode != 0:
        print(f"ERROR: ocean-post git pull in {checkout} failed (rc={result.returncode}): {output}", file=sys.stderr)
        return 1
    print(f"ocean-post ({checkout}): {output}")
    return 0


def _trim_updated_at(rows: list) -> list:
    """updated_at is stored+returned as a full ISO-8601 timestamp with UTC
    offset (e.g. '2026-09-08T07:18:48+00:00') -- display-only trim down to
    whole seconds (drop the '+00:00'), same as script/config_sha256 already
    get truncated for display in cmd_show. Per user, 2026-09-08."""
    out = []
    for r in rows:
        d = dict(r)
        if d.get("updated_at"):
            d["updated_at"] = str(d["updated_at"])[:19]
        out.append(d)
    return out


def _display_status(status: str, queued_job: Optional[str]) -> str:
    """`queued` while a submitted job waits in SLURM and no chunk has started since
    (the registry's own status says in_progress or failed then); the stored status
    is left alone."""
    if queued_job is not None and status in ("not_started", "in_progress", "failed", "interrupted"):
        return "queued"
    return status


def cmd_list(args: argparse.Namespace) -> int:
    with rt.connect(args.db) as conn:
        rows = rt.list_experiments(conn, status=args.status, sort=args.sort)
        if args.like:
            rows = [r for r in rows if args.like in r["experiment_id"]]
        # chunk_kind/chunk_multiplier are config (how BIG the next chunk
        # will be) -- actual_chunk is the highest chunk_index this
        # experiment has actually reached so far, one grouped query for
        # every experiment rather than a per-row lookup.
        latest = rt.get_latest_chunk_indices(conn)
        queued = rt.queued_jobs(conn)
        rows = [{**dict(r), "actual_chunk": latest.get(r["experiment_id"], ""),
                 "status": _display_status(r["status"], queued.get(r["experiment_id"]))} for r in rows]
        _print_table(_trim_updated_at(rows), _EXPERIMENT_COLUMNS, labels=_EXPERIMENT_COLUMN_LABELS)
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    with rt.connect(args.db) as conn:
        experiment = rt.get_experiment(conn, args.experiment_id)
        if experiment is None:
            print(f"ERROR: no such experiment_id: {args.experiment_id!r}", file=sys.stderr)
            return 1
        print("experiment:")
        _print_table(_trim_updated_at([experiment]), _EXPERIMENT_COLUMNS + ["experiment_root", "script", "config", "launcher", "fabm", "data_roots_file", "next_load_restart_time", "notes"], labels=_EXPERIMENT_COLUMN_LABELS)
        print()
        print("chunks:")
        chunks = rt.list_chunks(conn, args.experiment_id)
        # Short hash prefix, as in the script_changed/config_changed history events.
        chunks_display = [
            {
                **dict(c),
                "exit_code": rt.describe_exit_code(c["exit_code"]),
                "script_sha256": (c["script_sha256"] or "")[:12],
                "config_sha256": (c["config_sha256"] or "")[:12],
            }
            for c in chunks
        ]
        _print_table(
            chunks_display,
            ["chunk_index", "start", "stop", "status", "exit_code", "nan_detected",
             "script_sha256", "config_sha256", "slurm_job_id", "submitted_host",
             "start_time", "end_time", "last_health_check"],
        )
        print()
        print("history:")
        history = rt.list_history(conn, args.experiment_id)
        _print_table(history, ["timestamp", "user", "event", "detail"])
    return 0


# set-* subcommand -> (experiment_tracking setter, args attribute, message after "<id>: ")
_SET_COMMANDS = {
    "set-priority": ("set_priority", "priority", "priority set to {v}"),
    "set-data-roots-file": ("set_data_roots_file", "path", "data_roots_file set to {v!r}"),
    "set-np": ("set_np", "np", "np set to {v}"),
    "set-launcher": ("set_launcher", "launcher", "launcher set to {v!r}"),
    "set-notes": ("set_notes", "notes", "notes set to {v!r}"),
    "set-chunk-delay": ("set_chunk_delay", "seconds",
                        "chunk_delay_seconds set to {v} (takes effect on the next chunk/resubmission)"),
    "set-stop-date": ("set_stop_date", "stop_date", "stop_date set to {v} (takes effect on the next chunk)"),
    "set-start-date": ("set_start_date", "start_date",
                       "initial_date set to {v} -- only takes effect if chunk 0 hasn't run yet "
                       "(next_chunk_start falls back to initial_date only when no chunk is 'done'); "
                       "otherwise this has no practical effect until a rerun/reset drops all chunks first"),
}


def cmd_set_field(args: argparse.Namespace) -> int:
    setter, attr, message = _SET_COMMANDS[args.cmd]
    value = getattr(args, attr)
    with rt.connect(args.db) as conn:
        try:
            getattr(rt, setter)(conn, args.experiment_id, value, user=rt._current_user())
        except (KeyError, ValueError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
    print(f"{args.experiment_id}: " + message.format(v=value))
    return 0


def cmd_chunk_size(args: argparse.Namespace) -> int:
    with rt.connect(args.db) as conn:
        try:
            rt.set_chunk_settings(
                conn, args.experiment_id, chunk_kind=args.chunk_kind, chunk_multiplier=args.chunk_multiplier,
                user=rt._current_user(),
            )
        except KeyError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
    print(f"{args.experiment_id}: chunk size updated for the remaining (not-yet-run) part of the experiment")
    return 0


def cmd_pause(args: argparse.Namespace) -> int:
    user = rt._current_user()
    with rt.connect(args.db) as conn:
        if args.all:
            for r in rt.list_experiments(conn):
                rt.set_control(conn, r["experiment_id"], "pause_requested", user=user)
            print("pause requested for all experiments")
        else:
            try:
                rt.set_control(conn, args.experiment_id, "pause_requested", user=user)
            except KeyError as exc:
                print(f"ERROR: {exc}", file=sys.stderr)
                return 1
            print(f"pause requested for {args.experiment_id!r} (takes effect after the current chunk finishes)")
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    user = rt._current_user()
    with rt.connect(args.db) as conn:
        if args.all:
            for r in rt.list_experiments(conn):
                rt.set_control(conn, r["experiment_id"], "run", user=user)
            print("resumed all experiments")
        else:
            try:
                rt.set_control(conn, args.experiment_id, "run", user=user)
            except KeyError as exc:
                print(f"ERROR: {exc}", file=sys.stderr)
                return 1
            print(f"resumed {args.experiment_id!r}")
    return 0


def cmd_delay_all(args: argparse.Namespace) -> int:
    # The DELAY_ALL file only acts on the HPC; written anywhere else it does nothing.
    refusal = _refuse_direct_unless_hpc(args, "delay-all")
    if refusal:
        print(f"ERROR: {refusal}", file=sys.stderr)
        return 1
    with rt.connect(args.db) as conn:
        path = rt.chunk_delay_sentinel_path(conn)
        if args.dry_run:
            print(f"[dry-run] would {'remove' if args.clear else f'write {args.seconds}s to'} {path}")
            return 0
        if args.clear:
            Path(path).unlink(missing_ok=True)
            print(f"cleared {path} -- resubmissions proceed immediately again")
            return 0
        Path(path).write_text(str(args.seconds))
        mins = args.seconds / 60
        print(f"wrote {path} ({args.seconds}s) -- any chunk/experiment about to be submitted "
              f"in the next ~{mins:.0f} min will wait out the remainder first, then "
              f"proceed automatically. A chunk already RUNNING is never interrupted -- "
              f"this only delays the hand-off to the next one.")
    return 0


def cmd_rerun(args: argparse.Namespace) -> int:
    if args.from_scratch:
        chunk_index = 0
    elif args.from_chunk is not None:
        chunk_index = args.from_chunk
    else:
        chunk_index = None  # "from the present chunk"
    with rt.connect(args.db) as conn:
        try:
            n = rt.rerun_from(conn, args.experiment_id, chunk_index=chunk_index, user=rt._current_user(),
                               note=args.note, force=args.force, restart_time=args.restart_time,
                               cancel_jobs=not args.dry_run, from_snapshot=args.from_snapshot)
        except (KeyError, ValueError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
    if args.from_snapshot:
        print(f"{args.experiment_id}: the next submission continues the interrupted chunk from "
              f"{'its snapshot ' + args.restart_time if args.restart_time else 'its newest complete restart snapshot'} "
              f"(or redoes it whole if none is usable)")
        return 0
    print(f"{args.experiment_id}: dropped {n} chunk record(s) -- next submission redoes from there")
    if args.restart_time:
        print(f"  will resume from snapshot {args.restart_time!r} instead of the restart "
              f"file's own last snapshot (one-shot; consumed by that next chunk)")
    return 0


def cmd_reset(args: argparse.Namespace) -> int:
    """rerun --from-scratch under a clearer, more discoverable name --
    same primitive (rerun_from(chunk_index=0)), same in-progress guard.
    Returns an experiment to exactly the state right after `add`: every
    chunk record dropped, next submission starts fresh at initial_date
    with no load_restart. Never starts anything itself, same as `add`
    doesn't -- a human (or submit-chunk) still has to actually sbatch
    it. Files already on disk are untouched (chunk_runner.py archives a
    pre-existing chunk_dir aside rather than overwriting, same
    protection rerun --from-scratch already had)."""
    with rt.connect(args.db) as conn:
        try:
            n = rt.rerun_from(conn, args.experiment_id, chunk_index=0, user=rt._current_user(),
                               note=args.note, force=args.force, cancel_jobs=not args.dry_run)
        except (KeyError, ValueError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
    print(f"{args.experiment_id}: reset -- dropped {n} chunk record(s), back to the state right "
          f"after 'add' (nothing started; sbatch/submit-chunk it when ready)")
    return 0


_CHUNK_DIR_RE = re.compile(r"^(?P<num>\d{3})_(?P<start>\d{8})_(?P<end>\d{8})$")


def cmd_recover_chunks(args: argparse.Namespace) -> int:
    """Rebuild chunk history rows for an experiment whose registry chunk
    records were dropped by accident (`reset`/`rerun --from-scratch` run
    against the wrong experiment, or one chunk too many) while the real
    chunk_dir output on disk survived untouched -- rerun_from never
    deletes files, only registry rows (see its own docstring).

    Reconstructs chunks 0 .. --up-to-chunk - 1 as 'done', one at a time
    in order (each chunk's load_restart is the previous one's own
    save_restart, same as a real run), by parsing start/stop straight
    from each chunk_dir's own name (NNN_STARTDATE_ENDDATE -- ground
    truth, not recomputed from initial_date/chunk_kind/chunk_multiplier)
    and computing the restart file chunk_runner.py itself would have
    written (restart_<config-stem>_<stop>.nc, see its own save_restart
    construction) -- REFUSING to record a chunk as done unless that
    exact file actually exists, so this never fabricates a done row for
    a chunk that didn't really produce usable restart output.

    Chunk --up-to-chunk itself (and anything after) is left completely
    untouched. Idempotent: chunk indices already present in the
    registry are skipped, not re-inserted or errored on -- safe to
    re-run after fixing whatever stopped an earlier attempt partway
    through. Queueable like any other command here (--queue) for when
    the files/registry live on a machine nobody's logged into directly --
    this only ever reads chunk_dir names/restart files and writes
    registry rows, no sbatch, so it needs no --dry-run special-case
    (the generic scratch-DB one already covers it, same as `add`)."""
    with rt.connect(args.db) as conn:
        experiment = rt.get_experiment(conn, args.experiment_id)
        if experiment is None:
            print(f"ERROR: no such experiment_id: {args.experiment_id!r}", file=sys.stderr)
            return 1

        experiment_root = Path(rt.resolve_experiment_root(experiment["experiment_root"]))
        setup_name = Path(experiment["config"]).stem
        existing = {row["chunk_index"] for row in rt.list_chunks(conn, args.experiment_id)}

        chunks_on_disk: dict[int, Path] = {}
        for child in sorted(experiment_root.iterdir()):
            if not child.is_dir():
                continue
            m = _CHUNK_DIR_RE.match(child.name)
            if m:
                chunks_on_disk[int(m["num"])] = child

        missing = [i for i in range(args.up_to_chunk) if i not in chunks_on_disk]
        if missing:
            print(f"ERROR: no chunk_dir on disk for chunk index(es) {missing} under {experiment_root} "
                  f"-- refusing to fabricate a 'done' row for a chunk that was never actually run.",
                  file=sys.stderr)
            return 1

        user = rt._current_user()
        load_restart = None
        for i in range(args.up_to_chunk):
            chunk_dir = chunks_on_disk[i]
            if i in existing:
                print(f"chunk {i}: already in the registry -- skipping")
                row = rt.get_chunk(conn, args.experiment_id, i)
                if row is None:
                    print(f"ERROR: chunk {i} was just listed as existing but get_chunk found nothing "
                          f"-- registry changed underneath this command, retry.", file=sys.stderr)
                    return 1
                load_restart = row["save_restart"]
                continue

            m = _CHUNK_DIR_RE.match(chunk_dir.name)
            assert m is not None  # guaranteed by the chunks_on_disk scan above
            start = f"{m['start'][:4]}-{m['start'][4:6]}-{m['start'][6:]}"
            stop = f"{m['end'][:4]}-{m['end'][4:6]}-{m['end'][6:]}"
            save_restart = str(chunk_dir / f"restart_{setup_name}_{m['end']}.nc")

            if not Path(save_restart).is_file():
                print(f"ERROR: chunk {i} ({chunk_dir.name}) has no restart file at {save_restart} "
                      f"-- refusing to record it as done. Fix or remove this chunk_dir, or lower "
                      f"--up-to-chunk, then retry.", file=sys.stderr)
                return 1

            print(f"chunk {i}: {start} -> {stop}  load_restart={load_restart}  save_restart={save_restart}")
            rt.start_chunk(
                conn, experiment_id=args.experiment_id, chunk_index=i,
                start=start, stop=stop, chunk_dir=str(chunk_dir),
                load_restart=load_restart, save_restart=save_restart, user=user,
            )
            rt.finish_chunk(conn, experiment_id=args.experiment_id, chunk_index=i, exit_code=0, user=user)
            load_restart = save_restart

    print(f"{args.experiment_id}: chunks 0..{args.up_to_chunk - 1} recorded as done -- "
          f"next submission starts chunk {args.up_to_chunk}")
    return 0


def _experiment_info(experiment_id: str, db) -> dict:
    """rel (folder relative to OCEANICU_EXPERIMENT_ROOT_BASE), done/running chunk
    folder names (in chunk order) and the experiment's status, from the registry."""
    import transfer as tr

    base = tr.experiment_root_base()
    with rt.connect(db) as conn:
        exp = rt.get_experiment(conn, experiment_id)
        if exp is None:
            raise RuntimeError(f"no such experiment_id in registry: {experiment_id!r}")
        root = Path(rt.resolve_experiment_root(exp["experiment_root"]))
        chunks = [dict(c) for c in rt.list_chunks(conn, experiment_id) if c["chunk_dir"]]
        status = exp["status"]
    try:
        rel = str(root.resolve().relative_to(base.resolve()))
    except ValueError:
        raise RuntimeError(f"{root} is not under OCEANICU_EXPERIMENT_ROOT_BASE={base}")
    return {
        "rel": rel, "status": status,
        "done": [Path(c["chunk_dir"]).name for c in chunks if c["status"] == "done"],
        "running": [Path(c["chunk_dir"]).name for c in chunks if c["status"] == "running"],
    }


def _experiment_rel_root(experiment_id: str, db) -> tuple[str, list[str]]:
    """(experiment folder relative to OCEANICU_EXPERIMENT_ROOT_BASE, names of its done chunk folders)."""
    import transfer as tr

    info = _experiment_info(experiment_id, db)
    root = tr.experiment_root_base() / info["rel"]
    return info["rel"], [d for d in info["done"] if (root / d).is_dir()]


def _transfer_synced(args: argparse.Namespace) -> int:
    """transfer --list-synced / --remove-synced."""
    import transfer as tr

    if args.remove_synced:
        if not args.experiment_id:
            raise RuntimeError("--remove-synced needs --experiment-id (the registry says which chunks are "
                               "done and which one is running)")
        info = _experiment_info(args.experiment_id, getattr(args, "db", None))
        rel = info["rel"]
        complete = info["status"] in ("complete", "complete_with_warnings")
        keep = None if (complete or args.include_last_restart or not info["done"]) else info["done"][-1]
        only = None
        if args.chunk:
            root = tr.experiment_root_base() / rel
            only = [p.name for p in tr.chunk_dirs_matching(root, args.chunk)]
        log = tr.Logger(tr.requests_dir() / "logs" / f"{tr.now_stamp()}_{rel.replace('/', '__')}_remove.log")
        log(f"{args.experiment_id}: status {info['status']}, {len(info['done'])} done chunk(s), "
            f"running: {', '.join(info['running']) or 'none'}"
            + (f"; keeping restart of {keep}" if keep else ""))
        with tr.transfer_lock():
            tr.remove_synced(rel, done_chunks=info["done"], running_chunks=info["running"], keep_restart_of=keep,
                             dest=args.dest, yes=args.yes, only_chunks=only, log=log)
        if args.yes:
            tr.push_log(log.path, args.dest)
        return 0

    if bool(args.experiment_id) == bool(args.path):
        raise RuntimeError("--list-synced needs --experiment-id or --path")
    rel = args.path.strip("/") if args.path else _experiment_info(args.experiment_id, getattr(args, "db", None))["rel"]
    rows = tr.synced_summary(rel)
    if not rows:
        print(f"{rel}: nothing synced yet (ledger {tr.ledger_path(rel)})")
        return 0
    print(f"{rel}  (ledger {tr.ledger_path(rel)})")
    print(f"  {'folder':32} {'synced':>8} {'size':>12} {'still here':>10} {'size':>12}")
    tot = [0, 0, 0, 0]
    for name, n, b, n_here, b_here in rows:
        print(f"  {name:32} {n:8d} {tr.fmt_gb(b):>12} {n_here:10d} {tr.fmt_gb(b_here):>12}")
        tot = [tot[0] + n, tot[1] + b, tot[2] + n_here, tot[3] + b_here]
    print(f"  {'total':32} {tot[0]:8d} {tr.fmt_gb(tot[1]):>12} {tot[2]:10d} {tr.fmt_gb(tot[3]):>12}")
    return 0


def cmd_transfer(args: argparse.Namespace) -> int:
    """Push finished chunks from the HPC login node to bb-server1 (default
    bb-server1:/data/OceanICU/DTU, $OCEANICU_TRANSFER_DEST or --dest). See
    transfer.py. Never writes the registry. Applied from the queue it runs
    in the background (the queue cron returns at once); by hand or from
    cron it runs in the foreground."""
    import transfer as tr

    if args.list_synced or args.remove_synced:
        return _transfer_synced(args)

    if args.pending_requests:
        if args.experiment_id or args.path or args.chunk:
            raise RuntimeError("--pending-requests takes no --experiment-id/--path/--chunk")
        return 1 if tr.process_requests(dest=args.dest, min_free_gb=args.min_free) else 0

    if bool(args.experiment_id) == bool(args.path):
        raise RuntimeError("give exactly one of --experiment-id, --path or --pending-requests")
    whole = False
    if args.path:
        rel = args.path.strip("/")
        chunks = args.chunk or []
        whole = not chunks
    else:
        rel, done = _experiment_rel_root(args.experiment_id, getattr(args, "db", None))
        chunks = args.chunk or done
        if not chunks:
            raise RuntimeError(f"{args.experiment_id}: no done chunks to transfer")

    background = (os.environ.get("OCEANICU_APPLYING_QUEUE") == "1" and not args.size_only
                  and not args.foreground)
    label = rel.replace("/", "__")
    log_path = tr.requests_dir() / "logs" / f"{tr.now_stamp()}_{label}.log"
    if background:
        # The detached child waits for the lock (--log-file marks it), so several
        # transfers queued together, or one meeting the cron, run one after another.
        child = [sys.executable, str(Path(__file__).resolve()), "transfer", "--foreground",
                 "--path", rel, "--min-free", str(args.min_free), "--log-file", str(log_path)]
        for c in chunks:
            child += ["--chunk", str(c)]
        for ex in args.exclude or []:
            child += ["--exclude", ex]
        if args.overwrite:
            child += ["--overwrite"]
        if args.dest:
            child += ["--dest", args.dest]
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "a") as out:
            proc = subprocess.Popen(child, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                    start_new_session=True)
        print(f"transfer of {rel} ({len(chunks) or 'all'} chunk(s)) started in the background, "
              f"pid {proc.pid}, log {log_path} (copied to {tr.destination(args.dest)}/"
              f"{tr.REMOTE_LOGS_DIRNAME}/ when done)")
        return 0

    log = tr.Logger(Path(args.log_file) if args.log_file else log_path)
    try:
        with tr.transfer_lock(wait=bool(args.log_file)):
            rc = tr.transfer_experiment(rel, chunks=None if whole else [str(c) for c in chunks], whole=whole,
                                        dest=args.dest, min_free_gb=args.min_free, size_only=args.size_only,
                                        excludes=args.exclude or [], overwrite=args.overwrite, log=log)
    except tr.TransferError as exc:
        log(f"ERROR: {exc}")
        rc = 1
    if not args.size_only:
        tr.push_log(log.path, args.dest)
    if rc == 2:
        print(f"transfer of {rel}: some chunk folders refused (already at the destination with other "
              f"files); see the log, then --overwrite if they may be replaced", file=sys.stderr)
    elif rc:
        print(f"transfer of {rel} failed (rc={rc})", file=sys.stderr)
    return rc


def cmd_disk_space(args: argparse.Namespace) -> int:
    """df/quota of the HPC file systems we use, du -sh of named experiments.
    Never touches the registry. Queue it; the report comes back as the note."""
    import transfer as tr

    du_paths = [rt.resolve_experiment_root(e) for e in (args.experiment_id or [])]
    print(tr.disk_space_report(paths=args.path or [], du_paths=du_paths))
    return 0


_SQUEUE_FIELDS = ("job", "state", "elapsed", "limit", "nodes", "cpus", "start", "comment", "reason")


def _squeue(argv: list[str]) -> tuple[Optional[str], str]:
    """(stdout, "") or (None, why) -- squeue missing (not the HPC), failed or too slow."""
    try:
        r = subprocess.run(["squeue", *argv], capture_output=True, text=True, timeout=60)
    except FileNotFoundError:
        return None, "squeue not found -- job-queue only works on the HPC; queue it with --queue"
    except subprocess.TimeoutExpired:
        return None, "squeue timed out"
    if r.returncode != 0:
        return None, f"squeue failed (rc={r.returncode}): {(r.stdout + r.stderr).strip()}"
    return r.stdout, ""


def job_queue_report(db: Optional[str], user: str, all_users: bool = False) -> tuple[int, str]:
    """This user's SLURM jobs, each matched to its experiment: a running chunk's
    recorded job id first, else the job comment run_chunk.slurm sets at submission.
    Then what squeue and the registry disagree on: in_progress experiments with no
    chunk running (waiting for a pending job, or stuck), and chunks marked running
    whose job squeue no longer knows. With all_users, a per-user cpu summary and sinfo."""
    out, why = _squeue(["-h", "-u", user, "-o", "|".join(
        ("%i", "%T", "%M", "%l", "%D", "%C", "%S", "%k", "%R"))])
    if out is None:
        return 1, why
    jobs = [dict(zip(_SQUEUE_FIELDS, line.split("|", len(_SQUEUE_FIELDS) - 1)))
            for line in out.splitlines() if line.strip()]

    running: dict[str, Any] = {}
    in_progress: list[str] = []
    registry_note = ""
    try:
        with rt.connect(db) as conn:
            running = {str(r["slurm_job_id"]): r for r in rt.list_running_chunks(conn) if r["slurm_job_id"]}
            in_progress = [r[0] for r in conn.execute(
                "SELECT experiment_id FROM experiments WHERE status = 'in_progress' ORDER BY experiment_id")]
    except Exception as exc:  # the squeue part is still worth reporting
        registry_note = f"(registry not read: {exc})"

    lines = [f"host {os.uname().nodename}, user {user}, {len(jobs)} job(s)"]
    if jobs:
        rows = []
        for j in jobs:
            chunk = running.get(j["job"])
            if chunk is not None:
                what = f"{chunk['experiment_id']} chunk {chunk['chunk_index']} ({chunk['start'][:10]} -> {chunk['stop'][:10]})"
            elif j["comment"] and j["comment"] != "(null)":
                what = j["comment"]
            else:
                what = "?"
            start = j["start"] if j["start"] not in ("N/A", "Unknown") else "-"
            rows.append([j["job"], j["state"], j["elapsed"], j["limit"], j["cpus"], start, what, j["reason"]])
        head = ["job", "state", "elapsed", "limit", "cpus", "start (expected if pending)", "experiment", "reason/nodes"]
        widths = [max(len(str(r[i])) for r in [head, *rows]) for i in range(len(head))]
        for r in [head, *rows]:
            lines.append("  ".join(str(c).ljust(w) for c, w in zip(r, widths)).rstrip())
    if registry_note:
        lines.append(registry_note)
    queued_ids = {j["job"] for j in jobs}
    labelled = {j["comment"] for j in jobs}
    busy = {r["experiment_id"] for r in running.values()}
    waiting = [e for e in in_progress if e not in busy]
    for e in waiting:
        state = "a pending job carries its name" if e in labelled else \
            "no chunk running and no job labelled with it -- waiting in an unlabelled pending job, or stuck"
        lines.append(f"in_progress, between chunks: {e}: {state}")
    for job_id, r in running.items():
        if job_id not in queued_ids:
            lines.append(f"registry says running, squeue doesn't know job {job_id}: "
                         f"{r['experiment_id']} chunk {r['chunk_index']}")
    if all_users:
        everyone, why = _squeue(["-h", "-o", "%u|%T|%C"])
        if everyone is None:
            lines.append(why)
        else:
            per_user: dict[str, list[int]] = {}
            for line in everyone.splitlines():
                u, state, cpus = (line.split("|") + ["", "", "0"])[:3]
                tot = per_user.setdefault(u, [0, 0])
                tot[0 if state == "RUNNING" else 1] += int(cpus) if cpus.isdigit() else 0
            lines.append("all users: cpus running / pending")
            for u, (run, pend) in sorted(per_user.items(), key=lambda kv: -sum(kv[1])):
                lines.append(f"  {u:<12} {run:>7} {pend:>7}")
        import transfer as tr
        lines.append(tr._run(["sinfo", "-s"], timeout=60))
        lines.append(tr._run(["sinfo", "-N", "-o", "%.14N %.9P %.5c %.9m %.11T %.30E"], timeout=60))
    return 0, "\n".join(lines)


def cmd_job_queue(args: argparse.Namespace) -> int:
    """squeue for this user on the HPC, matched to experiments. Never writes the
    registry. Queue it; the report comes back as the note (see queue-result)."""
    rc, report = job_queue_report(getattr(args, "db", None), os.environ.get("USER", ""), args.all)
    print(report, file=sys.stderr if rc else sys.stdout)
    return rc


_APPLIED_REMOTE_DEFAULT = "bb-server1:/data/OceanICU/oceanicu_3d/experiments/hpc_commands"


def cmd_queue_result(args: argparse.Namespace) -> int:
    """Show what happened to queued commands: status and note from the newest
    applied-queue_*.yaml files the HPC pushed back (default on bb-server1)."""
    import transfer as tr

    remote = args.remote or os.environ.get("OCEANICU_APPLIED_QUEUE_REMOTE") or _APPLIED_REMOTE_DEFAULT
    host, path = tr.split_dest(remote)
    script = (f"cd {shlex.quote(path)} && for f in $(ls -1t applied-queue_*.yaml 2>/dev/null | head -n {int(args.files)}); "
              f"do echo \"--- # $f\"; cat \"$f\"; done")
    cmd = ["ssh", "-o", "BatchMode=yes", host, script] if host else ["bash", "-c", script]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"couldn't read {remote}: {res.stderr.strip()}")
    entries: dict[str, dict] = {}
    for doc in yaml.safe_load_all(res.stdout):
        if isinstance(doc, list):
            doc = {"commands": doc}
        for e in (doc or {}).get("commands") or []:
            if not isinstance(e, dict) or "id" not in e:
                continue
            old = entries.get(e["id"])
            if old is None or str(e.get("applied_at") or "") >= str(old.get("applied_at") or ""):
                entries[e["id"]] = e
    rows = sorted(entries.values(), key=lambda e: str(e.get("applied_at") or ""), reverse=True)
    if args.id:
        rows = [e for e in rows if e["id"] == args.id or e["id"].startswith(args.id)]
    if args.action:
        rows = [e for e in rows if e.get("action") == args.action]
    rows = rows[: args.last]
    if not rows:
        print("no matching applied commands (newest "
              f"{args.files} applied-queue file(s) searched; try --files more)")
        return 1
    for e in rows:
        eid = (e.get("args") or {}).get("experiment_id") or ""
        print(f"{e.get('applied_at') or '-':25}  {e.get('status') or '?':8}  {e.get('action') or '?':14}  "
              f"{eid}  [{e['id']}]")
        note = str(e.get("note") or "").strip()
        if note:
            lines = note.splitlines()
            shown = lines if args.id else lines[:4]
            for line in shown:
                print(f"      {line}")
            if len(shown) < len(lines):
                print(f"      ... ({len(lines) - len(shown)} more line(s), --id {e['id']} shows all)")
    return 0


def _add_common(sp: argparse.ArgumentParser) -> None:
    """Give a subparser its own --db/--dry-run so they work AFTER the
    subcommand too (e.g. `oceanicu_experiments.py list --db X`), not just before.

    default=SUPPRESS is required, not just default=None/False: argparse
    parses each subparser into a fresh namespace and then unconditionally
    copies every key from it onto the parent namespace, so a plain default
    here would silently clobber a real --db/--dry-run value already given
    BEFORE the subcommand whenever it isn't repeated after. SUPPRESS makes
    argparse omit the key entirely when the flag isn't present in the
    subcommand's own args, so the parent's value survives untouched.
    """
    sp.add_argument("--db", default=argparse.SUPPRESS, help="override the SQLite registry path")
    sp.add_argument("--dry-run", action="store_true", default=argparse.SUPPRESS,
                    help="copy the real registry to a scratch file in /tmp, run the command "
                         "against THAT (a real execution, not a simulated one), report what "
                         "changed, and leave the resulting file for inspection. The real "
                         "registry is never opened for writing.")
    sp.add_argument("--queue", default=argparse.SUPPRESS, metavar="PATH",
                    help="append this command to a command-queue YAML file instead of "
                         "touching a real registry at all -- see EXPERIMENT_TRACKING.md "
                         "\"Command queue\"")


def _date_arg(value: str) -> str:
    """argparse type for registry dates: exactly YYYY-MM-DD, the only form
    chunk_runner._parse_date accepts and the registry compares as strings."""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise argparse.ArgumentTypeError(f"{value!r} is not a YYYY-MM-DD date")
    return value


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db", default=None, help="override the SQLite registry path")
    p.add_argument("--dry-run", action="store_true",
                    help="copy the real registry to a scratch file in /tmp, run the command "
                         "against THAT (a real execution, not a simulated one), report what "
                         "changed, and leave the resulting file for inspection. The real "
                         "registry is never opened for writing.")
    p.add_argument("--queue", default=None, metavar="PATH",
                    help="append this command to a command-queue YAML file instead of "
                         "touching a real registry at all -- see EXPERIMENT_TRACKING.md "
                         "\"Command queue\"")
    sub = p.add_subparsers(dest="cmd", required=True)

    # --- Registry lifecycle: bring an experiment's files/registry row into
    # or out of existence, or relocate/rename it. ------------------------
    st = sub.add_parser(
        "stage",
        help="rsync (filtered by --include, default generated*.py/generated*.yaml/gotm.yaml/"
             "fabm*.yaml) an "
             "experiment's generated files directly into its real, resolved experiment_root "
             "(see OCEANICU_EXPERIMENT_ROOT_BASE), for a later --queue'd add to pick up "
             "(see EXPERIMENT_TRACKING.md \"Command queue\") -- doesn't touch any registry, no "
             "--db needed",
    )
    st.set_defaults(func=cmd_stage)
    st.add_argument("--experiment-root", required=True,
                    help="resolved the same way as `add`'s own --experiment-root -- a relative "
                         "one is resolved against THIS machine's own OCEANICU_EXPERIMENT_ROOT_BASE, "
                         "since that's where stage actually writes the files")
    st.add_argument("--source-dir", required=True, metavar="PATH",
                    help="directory containing the experiment's generated files -- only files "
                         "matching --include are actually copied, so real clutter "
                         "alongside them (__pycache__, logs, ...) is left behind")
    st.add_argument("--include", action="append", default=None, metavar="PATTERN",
                    help="rsync include pattern, repeatable (default: generated*.py, generated*.yaml, "
                         "gotm.yaml, fabm*.yaml)")
    st.add_argument("--exclude-dir", action="append", default=list(_STAGE_DEFAULT_EXCLUDE_DIRS),
                    metavar="NAME", help="subdirectory name to exclude entirely, repeatable "
                                          "(default: __pycache__)")
    st.add_argument("--exclude", action="append", default=list(_STAGE_DEFAULT_EXCLUDE_PATTERNS),
                    metavar="PATTERN", help="rsync exclude pattern, repeatable, checked BEFORE "
                                             "--include so it always wins (default: *.nc -- "
                                             "never sweep real output data into the experiment's "
                                             "own directory, even if --include is later widened)")

    a = sub.add_parser("add"); _add_common(a); a.set_defaults(func=cmd_add)
    a.add_argument("--experiment-id", required=True)
    a.add_argument("--experiment-root", required=True,
                    help="absolute or relative -- a relative experiment-root is resolved against "
                         "OCEANICU_EXPERIMENT_ROOT_BASE on whichever machine actually touches this "
                         "experiment's files (see EXPERIMENT_TRACKING.md), so you don't need to know the "
                         "production path when adding from elsewhere")
    a.add_argument("--script", required=True)
    a.add_argument("--config", required=True)
    a.add_argument("--initial-date", required=True, metavar="YYYY-MM-DD", type=_date_arg)
    a.add_argument("--stop-date", required=True, metavar="YYYY-MM-DD", type=_date_arg)
    a.add_argument("--data-roots-file", default=_EXPERIMENT_DEFAULTS["data_roots_file"])
    a.add_argument("--chunk-kind", default=_EXPERIMENT_DEFAULTS["chunk_kind"], choices=["annual", "monthly", "daily"])
    a.add_argument("--chunk-multiplier", type=int, default=_EXPERIMENT_DEFAULTS["chunk_multiplier"])
    a.add_argument("--np", type=int, default=_EXPERIMENT_DEFAULTS["np"])
    a.add_argument("--launcher", default=_EXPERIMENT_DEFAULTS["launcher"], choices=["srun", "mpiexec"])
    a.add_argument("--priority", type=int, default=_EXPERIMENT_DEFAULTS["priority"])
    a.add_argument("--chunk-delay-seconds", type=int, default=_EXPERIMENT_DEFAULTS["chunk_delay_seconds"],
                    help="wait this many seconds before EACH future resubmission of this "
                         "experiment's own chunks, or before it's picked up as the next queued "
                         f"experiment (default: {_EXPERIMENT_DEFAULTS['chunk_delay_seconds']}, "
                         "see experiment_defaults.yaml). Persistent, not one-shot -- "
                         "changeable later with set-chunk-delay. Different from delay-all, "
                         "which is a global, one-shot TIMED pause, not tied to one experiment.")
    a.add_argument("--notes", default=_EXPERIMENT_DEFAULTS["notes"])
    # As the generated script's --fabm/--no-fabm: None = its own setting,
    # 'off'/'on' = bare --no-fabm/--fabm, else a fabm.yaml path.
    a.add_argument("--fabm", nargs="?", const="on", default=_EXPERIMENT_DEFAULTS["fabm"], metavar="PATH",
                    help="override the experiment's FABM state at chunk-run time (bare --fabm "
                         "reuses the script's configured path; --fabm PATH forces a "
                         "specific one; default: don't override, use whatever the "
                         "script was generated with)")
    a.add_argument("--no-fabm", dest="fabm", action="store_const", const="off",
                    help="force FABM off at chunk-run time, regardless of the script's own setting")

    r = sub.add_parser("remove"); _add_common(r); r.set_defaults(func=cmd_remove)
    r.add_argument("--experiment-id", required=True)
    r.add_argument("--force", action="store_true")

    rn = sub.add_parser(
        "rename",
        help="change an experiment's experiment_id and/or move its experiment_root -- for "
             "reusing/relocating an experiment (e.g. before `clean` + `stage`-ing a fresh copy "
             "of its generated files from a remote source) without losing its chunk/history "
             "record",
    )
    _add_common(rn); rn.set_defaults(func=cmd_rename)
    rn.add_argument("--experiment-id", required=True, help="the experiment's CURRENT experiment_id")
    rn.add_argument("--new-experiment-id", default=None,
                     help="new experiment_id -- chunks and history rows move to it too, and a "
                          "'renamed' history entry records the old id")
    rn.add_argument("--new-experiment-root", default=None,
                     help="new experiment_root -- the CURRENT resolved root is mv'd to the new "
                          "resolved location on THIS machine (refuses if the current one isn't "
                          "found locally, or the new one already exists), and only then is the "
                          "registry updated; stored in the DB as given, unresolved, same as add's "
                          "own --experiment-root")
    rn.add_argument("--force", action="store_true", help="allow renaming an in_progress experiment")

    cl = sub.add_parser(
        "clean",
        help="remove generated*.py/generated*.yaml at an experiment's real, resolved "
             "experiment_root -- the exact files/location `stage` writes to, so `clean` then "
             "`stage` is the intended pair for overwriting an experiment's generated files from "
             "a fresh remote source",
    )
    _add_common(cl); cl.set_defaults(func=cmd_clean)
    cl.add_argument("--experiment-id", required=True)
    cl.add_argument("--force", action="store_true", help="allow cleaning an in_progress experiment")

    # --- Inspect: read-only. ---------------------------------------------
    l = sub.add_parser("list"); _add_common(l); l.set_defaults(func=cmd_list)
    l.add_argument("--status", default=None, choices=list(rt.EXPERIMENT_STATUSES))
    l.add_argument("--like", default=None, help="substring filter on experiment_id")
    l.add_argument("--sort", default="updated_at", choices=list(rt.LIST_SORT_KEYS),
                    help="default: updated_at (newest first). upcoming: only the experiments a "
                         "finishing job chain would pick up next (not_started, or interrupted and "
                         "waiting to continue from a snapshot; control=run), in pick-up order -- "
                         "a PAUSE file in an experiment_root is not checked here")

    s = sub.add_parser("show"); _add_common(s); s.set_defaults(func=cmd_show)
    s.add_argument("--experiment-id", required=True)

    # --- Start / stop / kill: whether and when chunks actually run. -----
    sc = sub.add_parser("submit-chunk"); _add_common(sc); sc.set_defaults(func=cmd_submit_chunk)
    sc.add_argument("--experiment-id", required=True,
                     help="sbatch run_chunk.slurm for this ALREADY-REGISTERED experiment, right "
                          "now -- for occasional manual use (e.g. via --queue from orca/bb-server1 "
                          "when nobody's on HPC directly), not the routine self-resubmission chain "
                          "(unaffected either way). Never touches the registry at all -- --db/"
                          "--dry-run don't apply. Only actually works run on the HPC itself, with "
                          "run_chunk.slurm deployed alongside this script, same as every other "
                          "SLURM-only command here.")

    pc = sub.add_parser(
        "pull-code",
        help="git pull the oceanicu_3d checkout this script itself lives in, and ocean-post's -- for queuing a "
             "code update (e.g. a chunk_runner.py fix) via --queue when nobody's logged into "
             "the HPC directly. Never touches the registry -- --db/--dry-run don't apply.",
    )
    _add_common(pc); pc.set_defaults(func=cmd_pull_code)
    pc.add_argument("--no-ocean-post", action="store_true",
                    help="only oceanicu_3d. By default the ocean-post checkout behind the installed "
                         "ocean_post package (this interpreter, else conda env ocean-stack) is pulled "
                         "too (--ff-only), if it is on branch claude.")
    pc.add_argument("--ocean-post-dir", default=None, metavar="PATH",
                    help="this machine's ocean-post checkout; saved (running/ocean_post_dir.local) "
                         "and used by later pulls without it")

    tf = sub.add_parser(
        "transfer",
        help="HPC login node only: push finished chunks (plus the experiment's generated/fabm/gotm files "
             "and chunk_runner.log) to bb-server1:/data/OceanICU/DTU (or $OCEANICU_TRANSFER_DEST / --dest), "
             "same relative path. Refuses if less than --min-free GB would be left there. Queued, it runs "
             "in the background; see queue-result. Never touches the registry's contents.",
    )
    _add_common(tf); tf.set_defaults(func=cmd_transfer)
    tf_what = tf.add_mutually_exclusive_group()
    tf_what.add_argument("--experiment-id", help="all its done chunks (or only --chunk ...)")
    tf_what.add_argument("--path", metavar="REL",
                         help="a folder relative to OCEANICU_EXPERIMENT_ROOT_BASE: whole, or only --chunk ...")
    tf_what.add_argument("--pending-requests", action="store_true",
                         help="handle the request files chunk_runner left in "
                              "$OCEANICU_EXPERIMENT_ROOT_BASE/transfer_requests/ (the 3-hourly cron)")
    tf.add_argument("--chunk", action="append", metavar="N|DIR",
                    help="chunk index (0, 5, ...) or chunk folder name; repeatable")
    tf.add_argument("--dest", default=None, metavar="HOST:PATH",
                    help="default $OCEANICU_TRANSFER_DEST or bb-server1:/data/OceanICU/DTU")
    tf.add_argument("--min-free", type=float, default=500.0, metavar="GB",
                    help="refuse if less than this would be left at the destination (default 500)")
    tf.add_argument("--size-only", action="store_true",
                    help="only report the size to send and the free space there")
    tf.add_argument("--exclude", action="append", metavar="PATTERN", help="extra rsync --exclude, repeatable")
    tf.add_argument("--foreground", action="store_true", help="don't detach, even when applied from the queue")
    tf.add_argument("--overwrite", action="store_true",
                    help="also send chunk folders that already exist at the destination with files this "
                         "transfer didn't put there (an earlier copy or version). Files it replaces are kept "
                         "in <dest>/_replaced/<stamp>/. Never used by --pending-requests")
    tf_mode = tf.add_mutually_exclusive_group()
    tf_mode.add_argument("--list-synced", action="store_true",
                         help="per chunk folder: files in the ledger of synced files, and how much of it "
                              "is still here unchanged")
    tf_mode.add_argument("--remove-synced", action="store_true",
                         help="with --experiment-id: remove here files that are in the ledger, unchanged "
                              "since the sync, still identical at the destination (checked now) and inside a "
                              "done chunk folder. Never experiment files, a running chunk, or the newest done "
                              "chunk's restart (unless the experiment is complete or --include-last-restart). "
                              "Only reports, unless --yes")
    tf.add_argument("--yes", action="store_true", help="with --remove-synced: really remove")
    tf.add_argument("--include-last-restart", action="store_true",
                    help="with --remove-synced: also the newest done chunk's restart (the run can then not "
                         "continue from it here)")
    tf.add_argument("--log-file", default=None, help=argparse.SUPPRESS)

    ds = sub.add_parser(
        "disk-space",
        help="df/quota of the file systems in use where this runs (queue it to ask the HPC); "
             "du -sh per --experiment-id. Never touches the registry.",
    )
    _add_common(ds); ds.set_defaults(func=cmd_disk_space)
    ds.add_argument("--experiment-id", action="append", help="also du -sh its folder; repeatable")
    ds.add_argument("--path", action="append", help="also df this path; repeatable")

    jq = sub.add_parser(
        "job-queue",
        help="squeue for this user (queue it to ask the HPC): each job matched to its experiment, "
             "expected start of pending jobs, in_progress experiments with no chunk running. "
             "Never writes the registry.",
    )
    _add_common(jq); jq.set_defaults(func=cmd_job_queue)
    jq.add_argument("--all", action="store_true", help="also cpus running/pending per user, sinfo -s, and per node: cores, memory (MB), state, why down")

    qr = sub.add_parser(
        "queue-result",
        help="status and note of applied queue commands, from the applied-queue_*.yaml files "
             "the HPC pushes back (default bb-server1's hpc_commands/). Read-only.",
    )
    _add_common(qr); qr.set_defaults(func=cmd_queue_result)
    qr.add_argument("--id", default=None, help="one command (prefix is enough); shows its full note")
    qr.add_argument("--action", default=None, help="only this action, e.g. transfer or disk-space")
    qr.add_argument("--last", type=int, default=20, help="show this many (default 20)")
    qr.add_argument("--files", type=int, default=10, help="read the newest N applied files (default 10)")
    qr.add_argument("--remote", default=None, metavar="HOST:PATH",
                    help=f"default $OCEANICU_APPLIED_QUEUE_REMOTE or {_APPLIED_REMOTE_DEFAULT}")

    pa = sub.add_parser("pause"); _add_common(pa); pa.set_defaults(func=cmd_pause)
    g1 = pa.add_mutually_exclusive_group(required=True)
    g1.add_argument("--experiment-id")
    g1.add_argument("--all", action="store_true")

    re_ = sub.add_parser("resume"); _add_common(re_); re_.set_defaults(func=cmd_resume)
    g2 = re_.add_mutually_exclusive_group(required=True)
    g2.add_argument("--experiment-id")
    g2.add_argument("--all", action="store_true")

    k = sub.add_parser("kill"); _add_common(k); k.set_defaults(func=cmd_kill)
    k.add_argument("--experiment-id", required=True,
                    help="scancel this experiment's currently-running chunk (if any) and mark it "
                         "failed -- unlike pause, takes effect immediately rather than at the next "
                         "chunk boundary; unlike remove, the experiment stays in the registry")
    k.add_argument("--pending", action="store_true",
                    help="instead scancel the experiment's jobs still PENDING in SLURM (by their "
                         "Comment label); only a history line is written")

    da = sub.add_parser(
        "delay-all",
        help="pause the hand-off before the next chunk/experiment submission for N seconds, "
             "then resume automatically -- e.g. the HPC is needed for something else "
             "for a while. Unlike pause/resume, a chunk already running is never "
             "affected, and nothing needs to be manually resumed afterward.",
    )
    _add_common(da)
    da.set_defaults(func=cmd_delay_all)
    g4 = da.add_mutually_exclusive_group(required=True)
    g4.add_argument("--seconds", type=int, metavar="N",
                     help="wait this many seconds (from now) before the next "
                          "submission proceeds; live-adjustable at any time by "
                          "running this again with a new value")
    g4.add_argument("--clear", action="store_true",
                     help="cancel any pending delay -- submissions proceed immediately again")

    # --- Alter the situation: change an experiment's settings, in effect
    # from its next chunk hand-off onward -- never retroactive, never
    # affects a chunk already running. ------------------------------------
    c = sub.add_parser("chunk-size"); _add_common(c); c.set_defaults(func=cmd_chunk_size)
    c.add_argument("--experiment-id", required=True)
    c.add_argument("--chunk-kind", default=None, choices=["annual", "monthly", "daily"])
    c.add_argument("--chunk-multiplier", type=int, default=None)

    sp = sub.add_parser("set-priority"); _add_common(sp); sp.set_defaults(func=cmd_set_field)
    sp.add_argument("--experiment-id", required=True)
    sp.add_argument("--priority", type=int, required=True)

    scd = sub.add_parser(
        "set-chunk-delay",
        help="persistent, per-experiment pacing -- wait N seconds before EACH future resubmission "
             "of this experiment's own chunks (0 = no delay, the default). Different from "
             "delay-all, which is a global, one-shot TIMED pause covering every experiment.",
    )
    _add_common(scd); scd.set_defaults(func=cmd_set_field)
    scd.add_argument("--experiment-id", required=True)
    scd.add_argument("--seconds", type=int, required=True, metavar="N")

    sd = sub.add_parser("set-stop-date"); _add_common(sd); sd.set_defaults(func=cmd_set_field)
    sd.add_argument("--experiment-id", required=True)
    sd.add_argument("--stop-date", required=True, metavar="YYYY-MM-DD", type=_date_arg)

    ssd = sub.add_parser("set-start-date"); _add_common(ssd); ssd.set_defaults(func=cmd_set_field)
    ssd.add_argument("--experiment-id", required=True)
    ssd.add_argument("--start-date", required=True, metavar="YYYY-MM-DD", type=_date_arg)

    sdrf = sub.add_parser(
        "set-data-roots-file",
        help="change which data-roots file this experiment's future chunks use -- same reason "
             "experiment-root can be relative (EXPERIMENT_TRACKING.md): the add-machine doesn't always "
             "know the right one for wherever this ends up actually running, or it can "
             "change over the experiment's lifetime. Takes effect on the next chunk, never "
             "retroactively.",
    )
    _add_common(sdrf); sdrf.set_defaults(func=cmd_set_field)
    sdrf.add_argument("--experiment-id", required=True)
    sdrf.add_argument("--path", required=True)

    snp = sub.add_parser(
        "set-np",
        help="change this experiment's process count -- takes effect on the next chunk, never "
             "retroactively (never affects a chunk already running).",
    )
    _add_common(snp); snp.set_defaults(func=cmd_set_field)
    snp.add_argument("--experiment-id", required=True)
    snp.add_argument("--np", type=int, required=True)

    sl = sub.add_parser(
        "set-launcher",
        help="change this experiment's launcher (srun/mpiexec) -- e.g. after registering it "
             "with the wrong one for the machine it's actually going to run on. Takes effect on "
             "the next chunk, never retroactively (never affects a chunk already running).",
    )
    _add_common(sl); sl.set_defaults(func=cmd_set_field)
    sl.add_argument("--experiment-id", required=True)
    sl.add_argument("--launcher", required=True, choices=["srun", "mpiexec"])

    sn = sub.add_parser(
        "set-notes",
        help="change this experiment's free-text notes -- e.g. to record why it was paused "
             "or what a rerun fixed, without needing direct DB access.",
    )
    _add_common(sn); sn.set_defaults(func=cmd_set_field)
    sn.add_argument("--experiment-id", required=True)
    sn.add_argument("--notes", required=True)

    # --- Recovery: rewind an experiment's own progress. ------------------
    rr = sub.add_parser("rerun"); _add_common(rr); rr.set_defaults(func=cmd_rerun)
    rr.add_argument("--experiment-id", required=True)
    rr.add_argument("--note", default=None,
                     help="optional free-text reason, recorded in the history log alongside "
                          "this rerun (e.g. 'fixed off-by-one in river forcing script') -- "
                          "complements the automatic script_changed/config_changed detection "
                          "(see chunk_runner.py), which shows THAT something changed; this is "
                          "for saying WHY.")
    g3 = rr.add_mutually_exclusive_group()
    g3.add_argument("--from-chunk", type=int, default=None, metavar="N")
    g3.add_argument("--from-current", action="store_true")
    g3.add_argument("--from-scratch", action="store_true")
    g3.add_argument("--from-snapshot", action="store_true",
                     help="continue an interrupted last chunk (killed, HPC maintenance, node failure) "
                          "from the newest complete snapshot in its own restart file -- written when "
                          "the config has save_restart_interval -- instead of redoing it whole. The "
                          "chunk is kept as done up to that snapshot (its directory keeps its name) "
                          "and the next chunk starts there; with no usable snapshot the chunk is "
                          "redone whole. The snapshot is chosen at the next chunk start, where the "
                          "restart file can be read; that chunk's log lists the snapshots and what "
                          "the interrupted chunk's output files still hold. With --restart-time: "
                          "that snapshot of the interrupted chunk's restart file instead.")
    rr.add_argument("--force", action="store_true",
                     help="allow dropping a chunk row that's still marked running -- scancels "
                          "the live job first (same as kill), then proceeds. Without this, "
                          "rerun refuses outright while the experiment is in_progress.")
    rr.add_argument("--restart-time", default=None, metavar="ISO8601",
                     help="resume the redone chunk from this specific internal snapshot of its "
                          "load_restart file, instead of the file's own default (its last "
                          "snapshot) -- only meaningful when that file actually holds more than "
                          "one (a restart written with add_restart(interval=...)). One-shot: "
                          "consumed by the very next chunk that actually starts, then cleared -- "
                          "never silently reused for a later chunk. Omitting this on a rerun "
                          "clears any previously-pending, not-yet-consumed request too.")

    rs = sub.add_parser("reset"); _add_common(rs); rs.set_defaults(func=cmd_reset)
    rs.add_argument("--experiment-id", required=True,
                     help="drop EVERY chunk record -- back to exactly the state right after "
                          "'add' (nothing started; sbatch/submit-chunk it when ready). Same "
                          "primitive as 'rerun --from-scratch', under a clearer name.")
    rs.add_argument("--note", default=None,
                     help="optional free-text reason, recorded in the history log")
    rs.add_argument("--force", action="store_true",
                     help="allow resetting while a chunk is still marked running -- scancels "
                          "the live job first (same as kill), then proceeds. Without this, "
                          "reset refuses outright while the experiment is in_progress.")

    rc = sub.add_parser(
        "recover-chunks",
        help="rebuild registry chunk rows from real chunk_dir output on disk, for when "
             "reset/rerun --from-scratch dropped chunk history by accident. See its own "
             "docstring for exactly what it does and doesn't touch.",
    )
    _add_common(rc); rc.set_defaults(func=cmd_recover_chunks)
    rc.add_argument("--experiment-id", required=True)
    rc.add_argument("--up-to-chunk", type=int, required=True, metavar="N",
                     help="replay chunks 0..N-1 as done; chunk N itself is left untouched")

    args = p.parse_args()

    if args.queue:
        if args.dry_run:
            print("ERROR: --queue and --dry-run don't combine -- queuing never touches a "
                  "real registry to begin with.", file=sys.stderr)
            return 1
        return _queue_command(Path(args.queue), args)

    # --dry-run only redirects the registry to a scratch copy; these commands
    # act outside the registry (sbatch, git pull, rsync), so they would run for real.
    if args.cmd in ("submit-chunk", "pull-code", "stage", "transfer") and args.dry_run:
        print(f"ERROR: --dry-run doesn't work for {args.cmd} -- it acts outside the registry "
              f"(sbatch / git pull / rsync), so running it WOULD do the real thing.",
              file=sys.stderr)
        return 1

    if not args.dry_run:
        try:
            return args.func(args)
        except RuntimeError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1

    # --- dry run: run the real command against a scratch copy of the
    # registry (empty if none is configured) and report what changed.
    try:
        real_db = _resolve_real_db_path(args)
    except RuntimeError:
        real_db = None

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    scratch_db = Path(tempfile.gettempdir()) / f"oceanicu_experiments_dryrun_{args.cmd}_{stamp}.sqlite"
    if real_db is None:
        print(f"[dry-run] no --db/OCEANICU_EXPERIMENT_DB configured -- "
              f"starting {scratch_db} completely empty")
    else:
        _pull_snapshot_copy(real_db, scratch_db)
        if scratch_db.exists():
            print(f"[dry-run] copied real registry ({real_db}) -> {scratch_db}")
        else:
            print(f"[dry-run] real registry ({real_db}) doesn't exist yet -- "
                  f"starting {scratch_db} empty")

    before = _snapshot(scratch_db)
    args.db = scratch_db  # redirect the command at the scratch copy only
    # No backup git repo next to a throwaway scratch registry.
    os.environ["OCEANICU_DB_BACKUP_EVERY_N_WRITES"] = "0"

    print(f"[dry-run] running: {args.cmd} ...")
    try:
        rc = args.func(args)
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    after = _snapshot(scratch_db)
    print()
    print(f"[dry-run] result (command exit code {rc}):")
    _print_diff(before, after)

    # Preview what run_chunk.slurm would submit next for the named experiment
    # (or, for --all, every not_started/in_progress one).
    experiment_ids: list[str] = []
    if getattr(args, "experiment_id", None):
        experiment_ids = [args.experiment_id]
    elif getattr(args, "all", False):
        experiment_ids = [r["experiment_id"] for r in after["experiments"] if r["status"] in ("not_started", "in_progress")]
    print()
    for eid in experiment_ids:
        _preview_chunk_runner(scratch_db, eid)

    print()
    print("[dry-run] real registry was never opened for writing.")
    print(f"[dry-run] resulting DB left at {scratch_db} for inspection:")
    print(f"[dry-run]   sqlite3 {scratch_db}")
    print(f"[dry-run]   python oceanicu_experiments.py --db {scratch_db} list")
    return rc


if __name__ == "__main__":
    sys.exit(main())

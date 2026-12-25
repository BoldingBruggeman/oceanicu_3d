# Production experiment tracking

A small SQLite-backed system for running chunked pyGETM production
simulations on SLURM and keeping track of what's been run and what's
next, without hand-editing a spreadsheet.

No packaging -- plain files. This is where they live in the repo; on any
machine that actually runs them (production machine, relay), deploy the ones that machine needs
together in one directory, wherever makes sense there -- `run_chunk.slurm`
finds its own deployed location at runtime (see "Launch it"), so there's
no path to hardcode or tell it about, and no requirement that every
machine use the same directory or even the same username:

| file | what it does |
|---|---|
| `experiment_tracking.py` | the SQLite schema + data-access functions. Not usually called directly. |
| `oceanicu_experiments.py` | the CLI you use day to day: register experiments, check status, pause/resume, rerun. |
| `experiment_defaults.yaml` | single source of truth for `add`'s optional-flag defaults (`chunk_kind`, `chunk_multiplier`, `np`, `launcher`, `priority`, `chunk_delay_seconds`) -- edit this, not scattered argparse literals. Lives here so it travels with `oceanicu_experiments.py` via whatever already deploys `running/`; falls back to hardcoded values if ever missing rather than crashing. |
| `chunk_runner.py` | runs exactly one chunk. Called by `run_chunk.slurm`; you don't normally invoke it by hand except when testing (see below). |
| `reap_orphaned_chunks.py` | cron watchdog: proactively marks chunks stuck at `status=running` as failed once their SLURM job is confirmed dead (or old enough that it's assumed dead) -- catches a job whose whole cgroup got killed before `chunk_runner.py` itself could record the failure. Login node only (needs `squeue`). See `setup_experiment_tracking.sh`'s own printed cron guidance (`hpc` role, "Optional FOURTH cron") for the crontab line. |
| `run_chunk.slurm` | the SLURM job. Runs one chunk, then resubmits itself for the next one -- or, once an experiment reaches its `stop_date`, for the next queued experiment (see "The queue" below). |
| `chunk_chain.py` | `run_chunk.slurm`'s non-SLURM counterpart -- a plain self-chaining Python loop for a host with no scheduler (workstation, cloud VM, orca). See "Launch it (non-SLURM host)" below. Unit-tested in `test_chunk_chain.py`. |
| `get_commands_and_update_registry.py` | pulls queued commands in from bb-server1 (optional, `--pull-from`) and replays whatever's pending (see "Command queue" below) against the local registry -- only needed wherever the registry actually lives. Renamed from `apply_commands.py` when the pull step was added. |
| `setup_experiment_tracking.sh` | one-shot env/directory setup per machine role (see below) -- standalone, no dependency on anything else here. |
| `bin/push_registry_snapshot.sh` | pushes the registry out to bb-server1 (see "Keeping bb-server1's copy of the registry up to date") -- only needed wherever the registry actually lives. Refuses to push a 0-experiment snapshot over a remote that already has real ones (`OCEANICU_ALLOW_EMPTY_PUSH=1` overrides) -- added after a real incident where something emptied the HPC's own copy and the routine push then destroyed bb-server1's good copy too. |
| `bin/watch_registry_and_push.sh` | persistent watcher: calls `push_registry_snapshot.sh` the moment a fresh backup snapshot appears, instead of waiting for the next cron interval. Login node only; meant to be kept alive by `restart_registry_watcher.sh`, not run by hand. |
| `bin/restart_registry_watcher.sh` | cron watchdog: (re)starts `watch_registry_and_push.sh` if it's not already running. Login node only. |
| `bin/pull_experiment_files.sh` | pulls freshly staged experiment files (driver script/config) in from bb-server1, filtered the same way `stage` writes them -- see "Command queue". Login node only. `rsync -u`: never overwrites a file that's newer on this machine than on bb-server1, so a driver-script fix hand-edited directly here (e.g. after a chunk failure) survives the next routine pull instead of being silently clobbered by bb-server1's older copy. |

## Use `oceanicu-experiments`, not `python oceanicu_experiments.py`

Every example from here on uses `oceanicu-experiments` -- a thin wrapper
(`running/bin/oceanicu-experiments`) that just forwards to the real script, so
there's no full path to type every time. Put it on `PATH` once, on any
machine (workstation, bb-server1, the HPC -- all the same):

```bash
export PATH="/abs/path/to/oceanicu_3d/running/bin:$PATH"
```

Add that to `~/.bashrc` to make it permanent. `chunk-runner` (for
`chunk_runner.py`) and `get-commands-and-update-registry` come along the
same way, for free -- one `PATH` addition covers everything in
`running/bin`. `watch_registry_and_push.sh`, `restart_registry_watcher.sh`,
`push_registry_snapshot.sh`, and `pull_experiment_files.sh` are plain
executable bash living in the same directory -- no wrapper needed, they
just work by their own name once `running/bin` is on `PATH` too, `.sh`
and all. (cron jobs are the
one exception: cron doesn't source `~/.bashrc`, so a crontab line still
needs either a full path or its own explicit `PATH=` -- see "Keeping
bb-server1's copy of the registry up to date" below.
`get-commands-and-update-registry` and `push_registry_snapshot.sh` are
mainly useful for *manual* invocation -- see "Don't wait for the cron
interval if something's urgent" in "Command queue" and the equivalent
note in "Keeping bb-server1's copy up to date".)

`setup_experiment_tracking.sh` deliberately has **no** `bin/` wrapper -- it's
meant to be copied as a single standalone file to a machine with no
`oceanicu_3d` checkout at all (see its own header comment), so tying it
to `running/bin` being on `PATH`, or to the rest of `running/` being
present one directory up, would work against the one thing it's
designed for.

**`oceanicu-experiments` is never required -- it's purely convenience.**
`python /abs/path/to/oceanicu_3d/running/oceanicu_experiments.py` does exactly
the same thing, always, with no wrapper needed; substitute it freely
anywhere `oceanicu-experiments` appears below if `PATH` isn't set up yet, or
never will be on a given machine. `PATH` is the preferred way once it's
in place, purely because there's less to type.

**First time on a new machine:** `setup_experiment_tracking.sh hpc|relay|workstation ...`
sets up the env vars (`OCEANICU_EXPERIMENT_DB`/`OCEANICU_EXPERIMENT_ROOT_BASE`/
`OCEANICU_HPC_COMMANDS_DIR`/`OCEANICU_HPC`, `hpc` role only -- see "Set up an
experiment" for what that last one actually gates) and directory scaffold
(`hpc_commands/`) for that machine's role in one go -- see the script's own
header for exact usage. The `hpc` role takes **two independent paths**, not
one: the real experiment tree (`OCEANICU_EXPERIMENT_ROOT_BASE`, where the
registry DB and staged/running experiment files live) and `hpc_commands/`
(`OCEANICU_HPC_COMMANDS_DIR`, the small transient command-queue directory)
-- they have different lifecycles and no required relationship to each
other, so neither has to nest inside the other. It's a single, standalone
file with no dependency on this repo, so it's the one thing worth
copying ahead of everything else onto a machine that has no git access
at all (e.g. the HPC).

**A database path is only needed on a machine that can actually reach
the authoritative registry -- there is no default anywhere, not even a
hardcoded production one, and most machines don't need one at all.**
`--queue`/`stage` (see "Command queue" below -- the default, correct way
for almost everybody) never open a real registry connection, so a
workstation that only ever queues commands and stages files needs no
`OCEANICU_EXPERIMENT_DB` at all. `oceanicu-experiments --dry-run` is the same way
(happy to run with no DB configured, see "Dry-run" below). A database
path is required for everything else -- `list`/`show` against a real or
mirrored registry (an `ssh://` path reads a snapshot, see "Reading the
registry from another machine"), and any direct write command run on the
production machine itself -- either `--db PATH` on the command, or `export OCEANICU_EXPERIMENT_DB=PATH`
in the environment, including on the `sbatch` command line itself for
`run_chunk.slurm` (see "Launch it"). This code runs on whatever
machine/cluster a job lands on, with whatever folder layout that machine
has, so no path is safe to assume there either. Point at a scratch DB
while testing (`OCEANICU_EXPERIMENT_DB=/tmp/test.sqlite`) with zero risk of
touching the real one just because a flag was forgotten. Without a path
where one actually is required, the command fails fast with a clear
error rather than guessing.

## The core idea

- An **experiment** is one continuous simulation (e.g. `CNRM-ESM2-1/ssp126`)
  split into sequential **chunks**. You register the experiment once;
  chunks are executed and recorded automatically as SLURM jobs go.
- **What's next is never stored** -- it's always "wherever the last
  completed chunk left off," computed on the fly. So there's no separate
  chunk plan to keep in sync with reality, and changing chunk size
  mid-experiment (see below) just works.
- Everything for one chunk -- its logs, its 2d/3d output, **and** the
  restart file it saves -- lives together in one directory:
  `<experiment_root>/<NNN>_<start>_<stop>/`. The next chunk's
  `--load-restart` just points at the previous chunk's own restart file
  in *its* folder.

## Set up an experiment

**Use `--queue` -- this is the default, correct way for almost
everybody, not a fallback for the rare case.** It appends the exact same
command, with the exact same flags and validation, to a local YAML file
instead of touching a registry directly -- no network path to anything
required, nothing to get wrong about which machine you're on:

```bash
oceanicu-experiments --queue ~/hpc_commands/queue_kb.yaml add \
    --experiment-id NSe/CMIP6/CNRM-ESM2-1/ssp126/run01 \
    --experiment-root NSe/CMIP6/CNRM-ESM2-1/ssp126/run01 \
    --script generated_nse_cmip6.py \
    --config generated_nse_cmip6_config.yaml \
    --data-roots-file bb-server1_data_roots.yaml \
    --initial-date 2015-01-01 --stop-date 2099-12-31 \
    --chunk-kind annual --chunk-multiplier 5 \
    --np 192 --launcher srun
```

That queues the request; it doesn't touch a real registry yet. `rsync`
your queue directory to bb-server1, and it crosses from there to wherever
the authoritative registry actually lives, applied by
`get_commands_and_update_registry.py` -- see "Command queue" further
down for the full flow (staging a new experiment's own files, multiple people's
queue files, how it actually reaches the HPC). The flag reference below
applies identically either way.

<details>
<summary>The direct form -- only if you have an actual, live path to
the <em>authoritative</em> registry (rare; expand if that's you)</summary>

Same command, without `--queue`, run wherever that live path actually
is: on the production machine itself. **A copy of the registry sitting
somewhere reachable is not the same thing as a live path to it** -- if
bb-server1 (or anywhere else) only ever holds a read-only mirror (see
"Keeping bb-server1's copy of the registry up to date"), pointing `--db`
straight at that file "succeeds" with no warning, writes into a copy
with no effect on the real thing, and then silently vanishes the next
time a real push overwrites it. **On this project's actual HPC, nobody
ever runs this direct form by hand at all** -- every real write happens
through `get_commands_and_update_registry.py` replaying a queued entry,
which calls this exact same command internally, always against the real
local path.

Because bb-server1's mirror deliberately sits at the exact same path
string as the authoritative registry (so `push_registry_snapshot.sh`
needs no path translation), a path alone can't tell the two apart --
only the machine can. So `add` specifically checks for that machine
directly: it refuses to run unless `OCEANICU_HPC=1` is set (only by
`setup_experiment_tracking.sh`'s `hpc` role) or the target is an obvious `/tmp/`
scratch path (this project's own testing convention) or `--dry-run` is
set (already redirected to a throwaway copy regardless). `delay-all` has
the same guard, since its `DELAY_ALL` file only acts on the HPC. The other
direct write commands (`pause`/`set-*`/etc.) don't have it yet.

```bash
oceanicu-experiments add \
    --experiment-id NSe/CMIP6/CNRM-ESM2-1/ssp126/run01 \
    --experiment-root NSe/CMIP6/CNRM-ESM2-1/ssp126/run01 \
    --script generated_nse_cmip6.py \
    --config generated_nse_cmip6_config.yaml \
    --data-roots-file bb-server1_data_roots.yaml \
    --initial-date 2015-01-01 --stop-date 2099-12-31 \
    --chunk-kind annual --chunk-multiplier 5 \
    --np 192 --launcher srun
```

</details>

`experiment-id` is just a label -- use whatever's meaningful, but the
`<experiment>/<source>/<model>/<scenario>/<run-name>` shape (matching the
actual folder layout) is a sane convention. `script`/`config` are the
already-generated pyGETM driver script and its setup YAML (per-experiment, made
in advance -- this tool doesn't generate them) -- **always a bare
filename**, resolved against `experiment-root`, so they just need to live there
(an absolute path works too if one lives somewhere else). `chunk-kind` is
`annual`/`monthly`/`daily`, `chunk-multiplier` is how many of those per
chunk (5 x annual = 5-year chunks).

**`experiment-root` can be relative too**, for the same reason `script`/`config`
can: you often `add` an experiment from a workstation that doesn't know exactly
where its output will actually land on the production machine (it's
often, but not always, the same relative path as `experiment-id`, as above --
`--experiment-root` is always explicit, never inferred from `experiment-id`). A
relative `experiment-root` is resolved against `OCEANICU_EXPERIMENT_ROOT_BASE`, an env
var set independently on each machine that actually touches this experiment's
files (chunk_runner.py, `run_chunk.slurm`, is_paused's own PAUSE-file
check) -- not stored in the DB, same idea as
`OCEANICU_EXPERIMENT_DB`. An absolute `experiment-root` is used
as-is and needs no base path at all; existing experiments registered with one
keep working unchanged. If a relative `experiment-root` is used and
`OCEANICU_EXPERIMENT_ROOT_BASE` isn't set on whichever machine is currently
touching the filesystem, that machine fails loudly rather than guessing.

```bash
# ONLY needed on the production machine (or wherever actually touches
# this experiment's files) -- never on a workstation that only ever queues.
export OCEANICU_EXPERIMENT_ROOT_BASE=/data/OceanICU/oceanicu_3d/experiments
```

**Spelled out, since it's the whole point of `--queue`:** nothing about
a relative path is resolved when you queue it, and nothing is baked in
at any point while it's in transit (`hpc_commands/`, `rsync`, the
`--pull-from` step). `experiment_tracking.py`'s `resolve_experiment_root` does the
resolving -- and only the resolving, never the storing -- fresh, every
single time something needs an actual filesystem path, against
`OCEANICU_EXPERIMENT_ROOT_BASE` **as set on the machine asking at that
instant**. Concretely, for an experiment queued from a workstation that has
never seen the HPC's directory layout: the DB row keeps the relative
`experiment-root` you typed; `oceanicu-experiments stage` (wherever it
was run -- see "Command queue") resolves it once, against THAT
machine's own `OCEANICU_EXPERIMENT_ROOT_BASE`, to know where to write
the experiment's generated files; `get_commands_and_update_registry.py`'s
own `add` handling resolves it again on the HPC, just to check those
files actually arrived there (see "Command queue" -- `bin/pull_experiment_files.sh`
is what gets them there, not this resolution step itself);
`chunk_runner.py`/`run_chunk.slurm` resolve it yet again, independently,
every chunk. Multiple resolutions of the same stored string, each on
its own machine, landing on a coherent path only because every machine
that matters (the HPC, specifically) is reading the same env var --
never the workstation's own (which typically doesn't even have
`OCEANICU_EXPERIMENT_ROOT_BASE` set, and doesn't need to, since it's
just a local staging mirror there, not the real thing). An absolute
`--experiment-root` sidesteps all of this identically everywhere, which
is exactly why it's the escape hatch when an experiment's output needs
to live somewhere outside the normal base path.

`launcher` defaults to `srun` (matches the real production SLURM
scripts); pass `--launcher mpiexec` if a particular setup needs it
instead.

`--fabm` overrides FABM at chunk-run time, without regenerating the
driver script -- real testing need: run the exact same setup with and
without FABM. Mirrors the generated driver script's own `--fabm`/
`--no-fabm` (see `pygetm_config.codegen`'s `_emit_argparse`) one level up:

```bash
--fabm                    # force FABM on, reusing the script's own configured path
--fabm /path/to/fabm.yaml # force FABM on with a specific path
--no-fabm                 # force FABM off, regardless of the script's own setting
# omit entirely           # no override -- run with whatever the script was generated with
```

## Launch it

**This has to run on the production machine itself** -- `sbatch` submits
to whatever SLURM cluster the current shell can reach, so this is never
something a workstation/queue-only user does; on this project's actual
HPC it's the one thing PML does by hand, per the experiment's own deliberate
never-automatic-submission rule (see "Command queue").

```bash
cd /path/to/running && sbatch --export=ALL,EXPERIMENT_ID='NSe/CMIP6/CNRM-ESM2-1/ssp126/run01',OCEANICU_EXPERIMENT_DB='/path/to/submission_registry.sqlite' run_chunk.slurm
```

**Both `cd`-first and the leading `ALL,` are load-bearing, not style --
both were found broken in production (job 11233), see run_chunk.slurm's
own header comment for the full story:**
- `cd` first: `run_chunk.slurm` locates chunk_runner.py/experiment_tracking.py
  via `$SLURM_SUBMIT_DIR`, not its own script path -- SLURM copies the
  submitted script into a per-job spool directory and runs that copy, so
  the script can't reliably find its own real location any other way.
- `ALL,`: without it, `--export` replaces the job's ENTIRE environment
  with just the listed vars -- `HOME` included, which broke `source
  ~/.bashrc` (and everything downstream of it: conda, `module load`)
  in production. `ALL,` inherits the submitting shell's full environment,
  then adds/overrides `EXPERIMENT_ID` etc. on top.

Both `EXPERIMENT_ID`/`OCEANICU_EXPERIMENT_DB` are required on this first
submission regardless -- `run_chunk.slurm` refuses to guess either, same
as the Python layer, since there's no path that's safe to assume on a
machine whose folder layout isn't known in advance; every self-
resubmission after that (next chunk, or next experiment) carries both
forward automatically. `OCEANICU_EXPERIMENT_DB` must be the local registry
file here: an `ssh://` path is a read-only snapshot, so chunk_runner.py could
not record anything.

**If `OCEANICU_EXPERIMENT_DB` is already set in your own shell** (e.g.
via `setup_experiment_tracking.sh hpc`'s `.bashrc` export), reference it
instead of retyping the path -- one less place for the two to drift out
of sync:

```bash
cd /path/to/running && sbatch --export=ALL,EXPERIMENT_ID='NSe/CMIP6/CNRM-ESM2-1/ssp126/run01',OCEANICU_EXPERIMENT_DB=$OCEANICU_EXPERIMENT_DB run_chunk.slurm
```

Note the lack of single quotes around `$OCEANICU_EXPERIMENT_DB` -- unlike
`EXPERIMENT_ID` (a literal string typed fresh each time), this one needs
to actually expand. Single quotes suppress ALL variable expansion in
bash, so `'$OCEANICU_EXPERIMENT_DB'` would pass that literal string, not
its value, straight into `--export` -- silently wrong, not an error.
Double-quoting (`"$OCEANICU_EXPERIMENT_DB"`) also works and is the safer
habit in general. `EXPERIMENT_ID` still needs quotes (single or double)
since it's a fresh literal, not something already in your environment.

`run_chunk.slurm` locates chunk_runner.py/experiment_tracking.py at its own
runtime location, not a hardcoded path -- `sbatch path/to/run_chunk.slurm`
works from wherever it's actually deployed on that machine, whoever's
account that is.

That job runs the next chunk (chunk 0, since nothing's run yet -- no
`--load-restart`), then submits itself again for chunk 1, and so on,
until the experiment reaches its `stop_date`, gets paused, or a chunk fails (in
which case it stops resubmitting and leaves the failure for you to look
at -- it never blindly retries).

Every resubmission (next chunk, or next experiment -- see below) is a genuinely
fresh `sbatch` call: new SLURM job ID, fresh walltime, goes through the
normal scheduler queue like any other job. It is not a job array and not
an in-place continuation of the current allocation, so there can be a
real wait between one job finishing and the next one starting if the
cluster is busy.

**Pause the hand-off between jobs for a while, live, on a system that's
already running** -- e.g. "the HPC needs to be used for something else
for a while" -- with:

```bash
oceanicu-experiments delay-all --seconds 3600   # wait 1h before the next submission
oceanicu-experiments delay-all --clear          # cancel early
```

Off the HPC, add `--queue <file>`: without it `delay-all` refuses (unless
`OCEANICU_HPC=1`, a `/tmp/` scratch registry or `--dry-run`), because the
`DELAY_ALL` file would otherwise land on the local machine and do nothing.

Unlike pause/resume (a separate, existing mechanism -- see below -- which
stops resubmission indefinitely until a human runs `resume`), this is a
TIMED pause: the next self-resubmission (next chunk of the same experiment, or
the next queued experiment -- never while a chunk is actually executing) waits
out the remainder then proceeds automatically, no manual resume needed.
It's genuinely live-adjustable, not just settable-once-at-launch: run
`delay-all --seconds N` again with a new value at any time, including
while a job is already mid-wait because of an earlier call -- the wait is
polled, not one fixed sleep, so a shortened, extended, or cleared delay
takes effect within the poll interval (60s), not only on the next
hand-off. Mechanically this is a `DELAY_ALL` file next to the registry
DB, mirroring the `PAUSE_ALL` sentinel's own convention (see
`experiment_tracking.chunk_delay_sentinel_path` for the raw file if this tool
itself is unreachable) -- content is the delay in seconds, its own mtime
marks when it was set.

(The no-SLURM `test_experiment_tracking/run_chunk_local.py` stand-in honors the
same sentinel, for the same reason, if you're testing this locally
first.)

## Launch it (non-SLURM host)

`chunk_chain.py` is `run_chunk.slurm`'s counterpart for a host with no job
scheduler at all -- a plain workstation, a cloud VM, orca. Same outer
decision logic (success -> next chunk; nothing left -> pick up the next
queued experiment or stop; a chunk failing -> stop, no auto-retry), but as
a single long-running Python process that calls `chunk_runner.py` in a
loop instead of `sbatch`-resubmitting a fresh SLURM job each time (there's
no walltime to renew here, so nothing to gain from a fresh OS process per
chunk):

```bash
python3 chunk_chain.py --experiment-id NSe/CMEMS/v01E [--db PATH]
# or in the background:
nohup python3 chunk_chain.py --experiment-id NSe/CMEMS/v01E > chunk_chain.log 2>&1 &
```

`--db`/`OCEANICU_EXPERIMENT_DB` resolve exactly like `chunk_runner.py`'s
own (no hardcoded default). The experiment must already be registered
with `--launcher mpiexec --np N` (`oceanicu-experiments add`/`set-launcher`/
`set-np`) -- `chunk_chain.py` never touches that choice itself, it only
replaces the outer SLURM-specific loop; which launcher/how many ranks is
still a per-*experiment* registry setting, read straight off the row by
`chunk_runner.py` the same way it always was.

Honors `delay-all`/`PAUSE_ALL`/`rerun` exactly like the SLURM path (same
registry, same sentinels). Not replicated (same reasoning as `run_chunk.
slurm`'s own on-hold items): the NaN-monitoring log-tail (`chunk_runner.
py`'s `finish_chunk()` hardcodes `nan_detected=False` today, so there's
nothing real to mirror). Stops cleanly on SIGINT/SIGTERM, checked between chunks only --
never kills a chunk that's actually running.

## The queue

Once an experiment reaches its `stop_date` cleanly (`complete` or
`complete_with_warnings`), its job chain doesn't just stop -- it looks up
the highest-priority unpaused experiment waiting to run and `sbatch`s *that*
one next, same mechanism as chunk-to-chunk. Waiting means `not_started`, or
interrupted and waiting to be continued from a restart snapshot: flagged by
`rerun --from-snapshot` (e.g. `--force` to stop a running chunk now and continue
it later), or orphaned by HPC maintenance or a node failure. A plain `kill` and
a model failure are deliberate stops and are not picked up. So in
practice you only need to manually `sbatch` once (or once per experiment you
want started concurrently); everything after that is picked up
automatically as allocations free up. An experiment that **fails** does *not*
auto-advance to the next queued one -- that stays a deliberate stop, so a
failure doesn't silently vanish under a pile of unrelated experiments.

Priority controls this queue order (higher first, `experiment_id` alphabetical
as a tiebreak) and can be changed at any time, including for an experiment
that's already going:

```bash
oceanicu-experiments set-priority --experiment-id NSe/CMIP6/CNRM-ESM2-1/ssp126/run01 --priority 10
```

It only affects which waiting experiment gets picked up next -- it has no
effect on an experiment that's already running. To see the waiting experiments
in pick-up order (a PAUSE file in an experiment_root is not checked there):

```bash
oceanicu-experiments list --sort upcoming
```

Plain `list` sorts by `updated_at`, newest first.

## Check status

```bash
oceanicu-experiments list                          # everything
oceanicu-experiments list --status in_progress
oceanicu-experiments list --like CNRM-ESM2-1        # substring match on experiment_id
oceanicu-experiments show --experiment-id NSe/CMIP6/CNRM-ESM2-1/ssp126/run01   # + full chunk history
```

`status` on an experiment is one of:

| status | meaning |
|---|---|
| `not_started` | registered, no chunks run yet |
| `in_progress` | chunks are running / more are expected |
| `paused` | pause requested or sentinel present, no chunk currently running |
| `complete` | reached `stop_date`, every chunk exited 0, no NaN ever flagged -- a genuinely clean finish |
| `complete_with_warnings` | reached `stop_date`, but a chunk was retried and/or a NaN was flagged along the way -- reached the end, but look at the chunk history before trusting it |
| `failed` | the most recent chunk failed and nothing has re-run it yet |

Only `complete` means "all done and in good shape" without needing to
read further; `complete_with_warnings` is the flag for "finished, but
check it."

## Pause / resume (soft-kill)

Two independent ways, either is enough to pause -- and **both only take
effect between chunks**, never mid-chunk, so a currently-running
simulation always finishes that chunk cleanly first, restart file and
all, before anything stops.

```bash
# the normal way
oceanicu-experiments pause  --experiment-id NSe/CMIP6/CNRM-ESM2-1/ssp126/run01
oceanicu-experiments resume --experiment-id NSe/CMIP6/CNRM-ESM2-1/ssp126/run01
oceanicu-experiments pause  --all      # everything
oceanicu-experiments resume --all

# the emergency way -- works even if the Python env is unreachable, no
# tooling required, just `touch`. PAUSE_ALL lives next to whichever DB
# file is actually configured (wherever that is on this machine) -- not a
# fixed path, find it with:
python -c "import experiment_tracking as rt
with rt.connect() as conn: print(rt.pause_all_sentinel_path(conn))"

touch <experiment_root>/PAUSE          # this experiment only
touch <the path printed above>  # everything
rm    <the path printed above>  # resume everything
```

Use the `PAUSE_ALL` sentinel if the HPC is overloaded and you need
everything to stop cleanly without touching the database at all.

## Kill a running chunk right now (hard-kill)

Pause/PAUSE_ALL above are both soft -- they only stop the *next* chunk
from starting, never the currently-running one. If a chunk is already
running and you need it stopped immediately (not "after it finishes"),
and you're not ready to `remove` the experiment from the registry
entirely:

```bash
oceanicu-experiments kill --experiment-id NSe/CMIP6/CNRM-ESM2-1/ssp126/run01
```

Looks up the chunk currently marked `running` for that experiment, runs
`scancel` on its recorded `slurm_job_id`, and marks the chunk `failed`
regardless of whether the scancel itself succeeded (a job that's
already gone is not an error -- the point is the DB no longer claims
something is running that isn't, or that you no longer want running).
Must be run on a machine that's actually part of the SLURM cluster (the
HPC) -- same constraint as `squeue`/`scancel` themselves, not runnable
from bb-server1 or a workstation. Once killed, `rerun --from-current`
(or `--from-chunk`/`--from-scratch`) redoes it.

## Resetting an experiment back to just-added

```bash
oceanicu-experiments reset --experiment-id NSe/CMIP6/CNRM-ESM2-1/ssp126/run01 [--note '...'] [--force]
```

Drops every chunk record -- back to exactly the state right after
`add` (`status=not_started`, `control=run`, same as a fresh `add`
produces). Never starts anything itself, same as `add` doesn't -- a
human (or `submit-chunk`) still has to actually `sbatch` it. Files
already on disk are untouched (`chunk_runner.py` archives a
pre-existing `chunk_dir` aside rather than overwriting it). Same
primitive as `rerun --from-scratch`, under a clearer name.

Refuses outright while the experiment is `in_progress` (a chunk is
actually recorded running) unless `--force` is given -- `--force`
**does `scancel` the live job first** (same as `kill`), then proceeds;
it does not just drop the DB row out from under a job that's still
genuinely running and writing to its own `chunk_dir`, which would
leave an orphaned job SLURM still thinks is alive with nothing in the
registry tracking it. Same guard/force semantics now also apply to
plain `rerun` (`--from-chunk`/`--from-current`/`--from-scratch`), not
just `reset` -- dropping a live chunk's own row was always the same
risk regardless of which chunk index was targeted.

## Submitting a chunk manually, from orca/bb-server1

The routine chunk chain is entirely self-resubmitting (`run_chunk.slurm`
`sbatch`s itself for the next chunk) -- no manual submission needed for
normal operation. For the occasional exception (nobody's logged into
HPC directly, an already-registered experiment needs a submission
right now):

```bash
oceanicu-experiments --queue hpc_commands/queue_kb.yaml submit-chunk --experiment-id NSe/CMIP6/CNRM-ESM2-1/ssp126/run01
```

queues a plain `sbatch --export=ALL,EXPERIMENT_ID=... run_chunk.slurm`
for `get_commands_and_update_registry.py` to run on HPC, next pull --
the one deliberate exception to that script's own rule ("never calls
sbatch"). Deliberately **never touches the registry at all** -- no
`--db`/`--dry-run` (a dry-run doesn't make sense here: there's no DB to
safely redirect at a scratch copy the way every other command's
`--dry-run` works, so it's refused outright rather than silently
submitting a real job while claiming not to). The experiment must
already be registered (`add`) with its files already staged --
`submit-chunk` only ever does the one `sbatch` call, nothing else.

Only actually runs on a machine that's part of the SLURM cluster (same
constraint as `kill`/`squeue`/`scancel`) -- queueing it from orca/
bb-server1 works fine (it's just a YAML entry until applied), running
it directly there does not (`sbatch` itself doesn't exist there).

## Monitoring a running chunk

There is no automatic stall watchdog. An `sstat`-based one (`health_check.py`)
was tried and removed: `sstat`'s job accounting is unreliable on the cluster
(`TotalCPU` is not a valid field, `AveCPU` returns garbage). A log-growth
signal is the open alternative; it needs a stall threshold that is safe for
every domain's report interval and scyllapfs write lag. Until then, stop a
hung chunk by hand with `oceanicu-experiments kill`.

## Change chunk size mid-experiment

```bash
oceanicu-experiments chunk-size --experiment-id NSe/CMIP6/CNRM-ESM2-1/ssp126/run01 \
    --chunk-multiplier 10
```

Only affects chunks that haven't run yet. Restart files are named by
actual date, not by chunk index, so a size change never conflicts with
what's already on disk.

## Pace one experiment's own chunks

Persistent, per-experiment setting -- wait N seconds before EACH future
resubmission of THIS experiment's own chunks (or before it's picked up as the
next queued experiment), unlike `delay-all` above (a global, one-shot TIMED
pause covering every experiment). Default 0 (no delay) if never set:

```bash
oceanicu-experiments add ... --chunk-delay-seconds 30   # at registration time
oceanicu-experiments set-chunk-delay --experiment-id NSe/CMIP6/CNRM-ESM2-1/ssp126/run01 --seconds 30
oceanicu-experiments set-chunk-delay --experiment-id NSe/CMIP6/CNRM-ESM2-1/ssp126/run01 --seconds 0  # cancel
```

Same "takes effect on the very next hand-off, never retroactively"
behaviour as `chunk-size`/`set-stop-date` above -- read fresh from the DB
each time, not cached anywhere. Shown in both `list` and `show`.

## Change data-roots-file or np mid-experiment

Same reason `experiment-root` can be relative (see "Set up an experiment" above): the
machine that added an experiment doesn't always know the right `data-roots-file`
for wherever it actually ends up running, and `np` sometimes turns out
wrong for the real target machine's node layout -- both can be changed
after the fact, same next-hand-off-only semantics as `chunk-size`/
`set-stop-date`/`set-chunk-delay`, never affecting a chunk already
running:

```bash
oceanicu-experiments set-data-roots-file --experiment-id NSe/CMIP6/CNRM-ESM2-1/ssp126/run01 \
    --path bb-server1_data_roots.yaml
oceanicu-experiments set-np --experiment-id NSe/CMIP6/CNRM-ESM2-1/ssp126/run01 --np 192
```

Both shown in `show`'s experiment table.

## Where a chunk was actually submitted from

Each row in `chunks` records `submitted_host` -- the hostname of
whichever machine actually issued that chunk's submission (normally the
production machine's own `sbatch` self-resubmission, but `chunk_runner.py`
can be invoked by hand for testing too, so this records reality per
chunk rather than assuming). Shown in `show`'s chunks table. Distinct
from `history`'s `user` column (which machine vs. which account) and
from `experiment_root`'s own machine-dependence (where an experiment's files live vs.
where a given chunk was submitted from -- normally the same machine, but
not guaranteed to be, e.g. if someone runs `chunk_runner.py` by hand from
a login node different from wherever `sbatch` jobs usually land).

## Run only partway, or change the target mid-experiment

Some experiments only need to run to 2050, not 2100 -- that's just
`--stop-date 2050-12-31` at `add` time, nothing special.

Changing the target while an experiment is already going (e.g. it's currently at
2035 and you decide to extend to 2050, or cut it short) works too:

```bash
oceanicu-experiments set-stop-date --experiment-id NSe/CMIP6/CNRM-ESM2-1/ssp126/run01 \
    --stop-date 2050-12-31
```

Nothing about an experiment's dates is cached anywhere -- every chunk and every
status check reads `stop_date` fresh from the registry -- so this takes
effect on the very next chunk, no other bookkeeping needed. Shrinking
`stop_date` below a date already reached just marks the experiment `complete`
towards its (revised) goal; it never deletes or rolls back chunks already
run past the new date.

## Rerun

```bash
oceanicu-experiments rerun --experiment-id NSe/CMIP6/CNRM-ESM2-1/ssp126/run01 --from-current
oceanicu-experiments rerun --experiment-id NSe/CMIP6/CNRM-ESM2-1/ssp126/run01 --from-chunk 4
oceanicu-experiments rerun --experiment-id NSe/CMIP6/CNRM-ESM2-1/ssp126/run01 --from-scratch
```

This only rewinds the *tracked history* (drops the DB record for that
chunk and everything after it) -- it never deletes files. The next
`sbatch` naturally redoes chunk N onward, loading the same restart as
before. If a chunk directory from the earlier attempt is still there,
`chunk_runner.py` archives it aside (`<dir>.attempt-<timestamp>`) rather
than overwriting it, so the old logs are still there if you need to
compare.

`--from-current` (or no flag at all) redoes the last chunk on record.
`--from-scratch` is the same primitive with chunk 0 -- drops everything,
next experiment starts at `initial_date` with no restart.

**A rerun after manually editing the driver script (a real, expected
workflow -- a chunk blows up, you fix a bug in the script, rerun) shows up
in the history log automatically**, not just as a "rerun happened" line:
every chunk records a content hash (sha256) of the script/config it
actually ran with, and the next chunk that starts compares its own hash
against the previous one, logging a `script_changed`/`config_changed`
history entry if they differ. When the chunk being redone is the experiment's
*first* one (nothing earlier to compare against), the dropped chunk's own
hash is instead embedded directly in the `rerun` event's text, so the
before/after is still fully visible -- just read from one line instead of
two. Add `--note "why"` to `rerun` to record the reason alongside it:

```bash
oceanicu-experiments rerun --experiment-id ... --from-current --note "fixed off-by-one in river forcing"
```

`oceanicu-experiments show --experiment-id ...` prints the full history (who did
what, when, including these events) as its own table, and the chunks
table shows each chunk's own script/config hash (first 12 hex chars).

**Safety check: numbered-but-misdated chunks.** The next chunk's number
(`next_chunk_index`, over all rows) and its start date (`next_chunk_start`,
only `'done'` rows) are two independent queries. If a stale non-`'done'`
row is ever left sitting at `chunk_index - 1` -- e.g. a crash that never
reached `finish_chunk`, later auto-marked `failed` as orphaned -- the two
queries can disagree: the new chunk gets the right *number* but the wrong
*date range*, e.g. a directory literally named `002_...` carrying `001_`'s
own dates. `chunk_runner.py` checks this before building the directory: it
looks up the chunk at `chunk_index - 1` and refuses (exit 2, with a
`rerun --from-chunk <n>` command to actually fix it) unless that row is
`'done'` and its `stop` matches what `next_chunk_start` just computed.

**Resuming from a different snapshot.** A restart file normally holds one
snapshot (the model state at the end of the chunk that wrote it), but
pygetm's `add_restart(interval=...)` can write several into the same file
(e.g. monthly). By default the next chunk always resumes from the *last*
one in the file -- `--restart-time` on `rerun` asks for a specific one
instead:

```bash
oceanicu-experiments rerun --experiment-id ... --from-chunk 4 --restart-time 2012-06-01T00:00:00
```

This is one-shot: the request is recorded on the experiment (`show` prints
it as `pending restart-time`) and consumed by the very next chunk that
actually starts, which clears it back to unset -- it never silently applies
to a later chunk too. A plain `rerun` with no `--restart-time` also clears
any previously-set, not-yet-consumed request. If the given time isn't
actually one of the snapshots in the restart file, the chunk fails
immediately with pygetm's own error naming the file's real span, rather
than silently resuming from the wrong point.

**Continuing an interrupted chunk from its own snapshots.** A chunk that
is killed partway (HPC maintenance, `kill`, a node failure) normally loses
everything since its start: `rerun --from-current` redoes it whole. When
the config writes restart snapshots during the chunk
(`save_restart_interval`, e.g. every model year), `--from-snapshot` keeps
the work up to the newest complete one instead:

```bash
oceanicu-experiments --queue ~/hpc_commands/queue_<you>.yaml rerun --experiment-id ... --from-snapshot [--force]
```

**Automatically, after maintenance, a node failure or `kill`:** a resubmit
(`submit-chunk`) is enough, no rerun needed. When `chunk_runner.py` starts and
finds the last chunk marked running with its SLURM job gone (or the job is
this same one, requeued by SLURM), or the last chunk failed as
`killed`/`orphaned`, it continues that chunk from its newest complete
snapshot in the same way as `--from-snapshot` below. A chunk that failed
on its own (a non-zero exit code of the model) is not resumed
automatically: investigate it and rerun it explicitly.

Each start's decisions go to `<experiment_root>/chunk_runner.log`, and the
job's `slurm-<jobid>.out` is copied into its chunk directory (at the end of
the chunk, or when the next start resumes an interrupted one).
`push_experiment_logs.sh` syncs both to bb-server1 with the getm logs.

- `--force` is needed while the experiment still shows `in_progress`, as
  after a kill that left the chunk marked `running`. It scancels the job
  first, as `kill` does.
- The rerun itself only marks the request: the queue runs without netCDF4.
  The next chunk start (`chunk_runner.py`, in the pygetm environment) reads
  the interrupted chunk's restart file. It keeps the chunk as done up to
  the newest complete snapshot, and the new chunk loads exactly that
  snapshot. The file's last record is not used blindly, since it may be
  the one being written when the job was killed.
- A snapshot is complete when every field can be read and has no more
  missing values (masked or NaN) than the first snapshot. A model that
  went NaN is therefore not resumed from its NaN state either.
- With no usable snapshot (no file, unreadable, none complete), the chunk
  is redone whole, as `--from-current` would.
- `--restart-time` picks a specific snapshot of the interrupted chunk's
  file instead of the newest.
- The chunk log lists the snapshots and, for each output file of the
  interrupted chunk, whether it is readable and the period it holds. pyGETM
  syncs every file after each record, so these normally survive the kill.
- The interrupted chunk's directory keeps its original name
  (e.g. `001_20200101_20300101`) while its registry `stop` becomes the
  snapshot date. Its output files may run past that date: the resumed
  chunk recomputes those records in its own directory
  (e.g. `002_20260101_20360101`), so drop the overlap when joining the
  chunks' output.

## Remove an experiment from the registry

```bash
oceanicu-experiments remove --experiment-id NSe/CMIP6/CNRM-ESM2-1/ssp126/run01
```

Only removes the registry/chunk-history rows -- never touches files.
Refuses if the experiment is `in_progress` unless you pass `--force` (pause it
first, normally).

## Rename an experiment, or clean out its generated files

For reusing/relocating an experiment, or clearing stale generated files
before overwriting them from a fresh remote source (e.g. `stage`-ing a
freshly-generated driver script/config/utils module in from another
machine):

```bash
# Change the id and/or move the actual directory on disk:
oceanicu-experiments rename --experiment-id OLD_ID --new-experiment-id NEW_ID
oceanicu-experiments rename --experiment-id ID --new-experiment-root /new/absolute/or/relative/path

# Remove generated*.py/generated*.yaml at the experiment's real, resolved
# experiment_root -- the exact files/location `stage` writes to, so
# `clean` then `stage` is the intended pair:
oceanicu-experiments clean --experiment-id ID
```

`rename --new-experiment-id` moves the experiment's `chunks` **and**
`history` rows to the new id too (so `show`/`list` read as if it always
ran under the new id), and logs one additional `renamed` history entry
recording the old id/root so the change itself stays visible in the
audit trail. `rename --new-experiment-root` physically `mv`s the
directory -- on **this** machine, so run it from wherever the
experiment's files actually live (it refuses if the current root can't
be found here, rather than guessing), and only updates the registry
after the move succeeds, so a failed move never leaves the registry
pointing at a location that doesn't exist. `clean` is non-recursive,
same as `stage`'s own destination -- it never touches anything else
sitting in the experiment root (logs, restart files, real NetCDF
output).

Both refuse if the experiment is `in_progress` unless you pass
`--force`, same rule as `remove`. Both work with `--dry-run` (`clean`
lists what it would remove without deleting anything; `rename` prints
what it would `mv` without moving anything) and `--queue` (for either
one, queuing defers the *entire* command -- including `clean`'s file
deletion and `rename`'s directory move -- to run later wherever the
registry actually lives, e.g. useful when you can't reach the
authoritative side directly right now).

## Dry-run any `oceanicu-experiments` command

```bash
oceanicu-experiments --dry-run chunk-size --experiment-id ... --chunk-multiplier 2
oceanicu-experiments --dry-run pause --all
oceanicu-experiments --dry-run set-stop-date --experiment-id ... --stop-date 2050-12-31
```

`--dry-run` goes before the subcommand and works with any of the direct
(non-`--queue`) commands -- it doesn't combine with `--queue` at all
(queuing never opens a registry connection in the first place, so
there's nothing for `--dry-run`'s registry-diff preview to run against).
It is a real execution, not a simulated one -- it copies the configured
registry to a timestamped file in `/tmp`, runs the actual command against
*that copy only*, and reports:

- the exact before/after diff of every changed experiment row (and chunk count,
  if that changed too)
- what `run_chunk.slurm` would **actually submit next** for the experiment(s)
  involved -- real dates, real chunk directory, real `--load-restart`/
  `--save-restart` paths, the real launch command -- by really invoking
  `chunk_runner.py --dry-run` against that same scratch copy, not by
  re-deriving the logic separately where it could drift out of sync
- where the resulting scratch DB was left, so you can inspect it further
  yourself (`sqlite3 <path>`, or `oceanicu-experiments --db <path> show ...`)

The real registry is never opened for writing. Unlike every other
command, `--dry-run` doesn't need `--db`/`OCEANICU_EXPERIMENT_DB` configured at
all -- with neither set it just starts the scratch copy completely empty
instead of copying anything, so you can try things out with zero setup.

## Testing a script/config without the registry

`chunk_runner.py` has a standalone mode with **zero database
interaction** -- nothing looked up, nothing written -- for trying a
script/config/date-range by hand before it's registered:

```bash
chunk-runner \
    --script generated_nse_cmip6.py \
    --start 2015-01-01T00:00:00 --stop 2015-02-01T00:00:00 \
    --save-restart /tmp/test_restart.nc \
    --chunk-dir /tmp/test_chunk --np 4 --launcher srun \
    --conda-env pygetm    # only needed if you haven't already `conda activate`d it
```

No `--config`: driver scripts generated by `pygetm_config.codegen`'s
`--dump-python` have their config baked in as a "literal, standalone
reproduction" (see the generated script's own docstring) -- they take no
positional arguments at all, only `--start`/`--stop`/`--dry-run`/
`--load-restart`/`--save-restart`/`--data-roots-file`. Passing a config
path used to be accepted here and silently broken every invocation
(fixed 2026-08-24) -- the driver script has no positional CLI arguments
to receive it.

Add `--dry-run` to just print the command without executing it.

## Checking a standalone experiment's status

Standalone mode has nothing to check it *through* -- no SLURM (`squeue`
doesn't exist on most machines this runs on, e.g. bb-server1), no DB row
(zero database interaction, by design). What you have
instead is the OS process itself and whatever log the driver script
writes -- both entirely local, no tooling required:

```bash
# is it still running, and for how long?
ps aux | grep <driver-script-name>          # e.g. generated_nse_cmip6.py
ps -o etime= -p <pid>

# what's it actually doing right now?
tail -f <chunk-dir>/getm-0000.log
```

`<chunk-dir>` is whatever you passed to `--chunk-dir` (or `cwd` at launch
time if you didn't set it -- standalone mode doesn't record or print it
anywhere else, so keep track of it yourself). On a multi-rank experiment each
MPI rank writes its own `getm-NNNN.log` in that same directory; rank 0's
is the one with the overall experiment log.

## Multi-user note

The DB uses SQLite's WAL mode specifically so multiple SLURM jobs across
*different* experiments can write status concurrently without corrupting
anything.

Two chunks of the *same* experiment are guarded against running concurrently --
`chunk_runner.py` refuses to start a new chunk while one is already
recorded `running` for that `experiment_id` (guards against an accidental
double-submit racing the current chunk). If that recorded chunk's SLURM
job is confirmed gone via `squeue`, or `squeue` is unavailable and the
chunk has been "running" for more than 4 days (longer than any single
chunk should ever take), it's treated as crashed/orphaned: marked
`failed` and left for a human `rerun --from-current` rather than silently
retried -- same as any other failure, never auto-continued past.

## Accidental-deletion protection

The registry doesn't live inside a git repo of its own, and SQLite has no
snapshot/undo concept beyond "the current database" -- WAL checkpointing
just folds pending writes into the main file, it isn't a backup. So
`experiment_tracking.py` keeps its own: every `OCEANICU_DB_BACKUP_EVERY_N_WRITES`
writes (default 5; set to `0` to disable), it takes a WAL-safe snapshot
via SQLite's own backup API (not a raw file copy, which can catch the
main file mid-checkpoint and miss pending WAL content) and commits it
into a small local git repo living right next to the DB:
`<db-path>.backups/`. Read-only commands (`list`, `show`, dry-run
previews, ...) never count towards the threshold -- only a connection
that actually changed something does.

This is best-effort and silent by design: a backup failure prints a
warning but never breaks the real command that triggered it, and never
retroactively resets the write counter on failure (so a transient
failure just retries at the next write instead of going quiet for a
whole N-write cycle). To recover a deleted/corrupted registry:

```bash
cd /abs/path/to/submission_registry.sqlite.backups
git log --oneline                      # find the snapshot you want
git show <sha>:submission_registry.sqlite > /abs/path/to/submission_registry.sqlite
```

The backup repo has no automatic pruning -- for a DB this small, unlimited
history is cheap; squash/prune by hand later if it ever matters.

## Reading the registry from another machine

The registry lives in exactly ONE place, the machine that runs the chunks.
There is no multi-writer sync (SQLite doesn't do that safely), so other
machines change it only through the command queue (see "Command queue"
below), and read it through bb-server1's mirror (see "Keeping bb-server1's
copy of the registry up to date").

To read that mirror from a workstation, point at it with an `ssh://` DB path:

```bash
export OCEANICU_EXPERIMENT_DB=ssh://oceanicu-relay/data/OceanICU/oceanicu_3d/experiments/submission_registry.sqlite
oceanicu-experiments list
oceanicu-experiments show --experiment-id ...
oceanicu-experiments --dry-run rerun --experiment-id ... --from-current
```

Each command fetches a consistent snapshot of that file (sqlite's backup
API on the remote host, one `ssh` call, about a second) and opens it
read-only: `list`, `show` and `--dry-run` work; a write is refused with a
pointer to `--queue`. The snapshot has no sentinel files next to it, so
`PAUSE_ALL` and `DELAY_ALL` read as absent, and a per-experiment `PAUSE`
file is only seen if it exists on the machine you're on.

`relay.env.example` is a starting point: copy it to `relay.env`
(gitignored) and source it. It also puts `running/bin` on `PATH`.

**`oceanicu-relay` is a `~/.ssh/config` `Host` alias**, so the per-machine
connection details (username, `IdentityFile`, `ProxyJump`) stay in
`~/.ssh/config` and the environment variable is the same everywhere:

```
Host oceanicu-relay
    HostName bb-server1
    User alice              # this machine's account on bb-server1
```

`ssh://user@host/...` works too.

**Filename is `submission_registry.sqlite`, deliberately not
`experiment_registry.sqlite`:** the same directory on bb-server1 also holds
ocean-post's reporting/scenario-catalog database, which already uses that
name (see `regen_hosts.yaml`'s `db:` field).

A **relative `experiment_root`** resolves against `OCEANICU_EXPERIMENT_ROOT_BASE`
on the machine you're on; if that is not set, the `--dry-run` "what
run_chunk.slurm would do next" preview says so instead of rendering.

(Until 2026-11 an `ssh://` path was a live read-write connection: every
registry call was a remote call through `experiment_tracking_server.py` on
the relay. Since the HPC applies changes from the command queue and the
bb-server1 copy is a read-only mirror, only reading was ever used; the
remote calls were removed.)

## Command queue: registering experiments with no network path to the registry

The registry's own machine can't be reached from outside AT ALL (a fully network-isolated HPC,
reachable only via a human with terminal access to it, that in turn only
ever talks to ONE other machine -- e.g. this project's own PML HPC,
which only ever interacts with bb-server1, never GitHub directly). For
that case, use a command queue instead: a plain directory of small files
that carries *requests* across the boundary via `rsync`, at every hop.
A new experiment's actual driver-script/config files travel separately
(see below) -- same `rsync`-at-every-hop principle, just a different,
independently-configured directory, since the two have very different
lifecycles (the queue goes void once applied; an experiment's files
persist for as long as the experiment does).

**This is deliberately NOT part of the `oceanicu_3d` git repo, regardless
of how `running/` itself gets onto the HPC.** `hpc_commands/` is a plain
data directory -- same category as `experiments/` itself, not source --
living at a fixed, agreed location that every machine in the chain can
reach one hop of: `bb-server1:/data/OceanICU/oceanicu_3d/experiments/
hpc_commands/`, moved via `rsync`, never git. This is true independent of
whether `running/` on the HPC is a `git pull`-able clone (confirmed
working on at least one real deployment -- don't assume no GitHub access
without checking) or rsync'd in as plain files: either way,
`hpc_commands/` stays a small, disposable relay directory, not a repo,
never a second git-tracked copy of the real (large, definitely-not-in-git)
`experiments/` output tree.

**On your own workstation**, compose commands and stage files into a
local staging directory (anywhere -- outside the git repo):

```bash
oceanicu-experiments --queue ~/hpc_commands/queue_kb.yaml add \
    --experiment-id NSe/CMIP6/CNRM-ESM2-1/ssp126/run02 --experiment-root NSe/CMIP6/CNRM-ESM2-1/ssp126/run02 \
    --script generated_nse_cmip6.py --config generated_nse_cmip6_config.yaml \
    --initial-date 2015-01-01 --stop-date 2099-12-31 --chunk-kind annual --chunk-multiplier 5 --np 192
```

No registry access needed at all -- this never touches a real DB. Any
write subcommand works this way (`add`, `set-stop-date`, `set-priority`,
`pause`, `rerun`, ...) -- `list`/`show`/`stage` don't touch a registry
and refuse to queue, since there's nothing to apply later. `--queue`
isn't an `add`-only special case; it's a flag on every write subcommand
(`_add_common` wires it up once, generically), so this works exactly the
same way for, say, `chunk-size` on an experiment that's already registered:

```bash
oceanicu-experiments --queue ~/hpc_commands/queue_kb.yaml chunk-size \
    --experiment-id NSe/CMIP6/CNRM-ESM2-1/ssp126/run02 --chunk-kind monthly --chunk-multiplier 3
```

Each call appends one entry to the same YAML file, e.g. (this one from
the `add` above):

```yaml
commands:
  - id: cmd-20260829T072716Z-46d3
    action: add
    args: {experiment_id: ..., experiment_root: ..., script: ..., ...}
    queued_at: "2026-08-29T07:27:16+00:00"
    queued_by: kb
    status: pending          # pending -> applied | failed
    applied_at: null
    note: null                # command's own stdout on success, or the error on failure
```

A fuller worked example -- three entries covering the whole lifecycle
(one applied, one that "applied" but actually hit the `set-priority`
typo gap documented further down, one still pending) -- lives in
`queue_example.yaml`,
right alongside this file. Reference/illustration only, not something to
copy into place: your own real queue file is created and appended to
automatically by `oceanicu-experiments --queue ...`, never hand-edited.

**Multiple people can queue commands from different places** (e.g. you
and someone else, both able to `rsync` into bb-server1's
`experiments/hpc_commands/`). Rather than all writing to one shared
file, **each person gets their own**, `queue_<name>.yaml` -- avoids any
risk of one person's `rsync` clobbering another's in-flight edit to the
same file.

**One name per queuing machine too, not just per person** (confirmed
2026-09-20): that per-person filename only avoids collisions on the
bb-server1<-HPC leg (merged by id there); the earlier per-person
machine<-bb-server1 rsync (e.g. the data repo's own `UPDATE` script) is
a plain, unmerged overwrite. If the same person queues from two
different machines (e.g. orca and shark) using the identical
`queue_kb.yaml`, whichever machine's sync runs last silently overwrites
the other's un-synced entries. Name it per machine instead --
`queue_<name>_<machine>.yaml` (e.g. `queue_kb_orca.yaml`,
`queue_kb_shark.yaml`) -- still matches `queue_*.yaml` everywhere it
needs to.

**A brand-new experiment also needs its actual driver script/config
physically present** at `experiment_root` before any chunk can start --
the queue entry alone only carries the DB row. `stage` writes exactly
the right files there directly (never a whole directory verbatim -- a
real generated-output folder commonly has `__pycache__/`, logs, etc.
alongside the 2-3 files an experiment actually needs) -- and, once an
experiment is actually running, real chunk output (logs, restarts,
`.nc` results) too:

```bash
oceanicu-experiments stage --experiment-root NSe/CMIP6/CNRM-ESM2-1/ssp126/run02 \
    --source-dir /wherever/you/generated/the/driver/script
    # --include defaults to generated*.py, generated*.yaml, gotm.yaml,
    # fabm*.yaml; --exclude-dir defaults to __pycache__; --exclude defaults
    # to *.nc
```

This `rsync`s (filtered by `--include`/`--exclude-dir`/`--exclude`, so
it's real rsync include/exclude syntax, not a reimplementation) directly
into the experiment's REAL, resolved location --
`resolve_experiment_root(experiment_root)`, i.e. `$OCEANICU_EXPERIMENT_ROOT_BASE/NSe/CMIP6/CNRM-ESM2-1/ssp126/run02/`
on whichever machine ran `stage` -- exactly the same path
`chunk_runner.py`/`is_paused` resolve against, on whichever machine
actually runs the chunks. `stage` is **not** a separate staging area
nested inside `hpc_commands/` -- `hpc_commands/` stays queue-YAML-only
(see the intro above), and the experiment tree it writes into has no
required relationship to it at all; the two are configured completely
independently (`--queue-dir`/`hpc_commands/`'s own location is
essentially fixed/trivial, while `OCEANICU_EXPERIMENT_ROOT_BASE` is the
one that's genuinely per-machine and configurable).

**This makes same-named generated files across different experiments a
non-issue, on purpose.** Every experiment's generated driver script is
commonly named the same thing regardless of model/scenario
(`generated_nse_cmip6.py`, same filename for CNRM-ESM2-1, GFDL-ESM4,
MPI-ESM1-2-HR alike -- see this project's own real
`experiments/NSe/CMIP6/<model>/<scenario>/<run>/` layout). `stage`'s
destination is keyed by the full, resolved `experiment_root`, not just
the filename -- so three experiments staged this way land in three
separate subdirectories, never colliding, however identical their
filenames are. Confirmed by testing: three source directories with
identically-named `generated_nse_cmip6.py`/`_config.yaml` staged for
three different `experiment_root`s produced three distinct files with
distinct contents, no overwrite.

**`--exclude` (default `*.nc`) is a belt-and-braces guard, not the
actual mechanism keeping real output data out of what gets synced
between machines.** The default `--include` list is already a whitelist
(only `generated*.py`/`generated*.yaml`/`gotm.yaml`/`fabm*.yaml` ever
match), so a stray NetCDF
output file sitting next to a driver script -- a near-certainty here,
since `stage`'s destination IS the real experiment directory, which
fills up with exactly that once the experiment is actually running --
is already excluded by the trailing catch-all regardless. `--exclude`
exists for when `--include` is later widened for some other reason
(e.g. `--include '*'` to grab everything): rsync evaluates filter rules
in order and stops at the first match, and `--exclude` is placed BEFORE
the `--include` patterns in the actual command built, so `*.nc` keeps
losing to that rule no matter how broad `--include` gets. Confirmed by
testing, including the `--include '*'` case specifically. The exact
same filter is reused by `bin/pull_experiment_files.sh` (below) for the
same reason.

**Then `rsync` your local `hpc_commands/` to bb-server1** (queue files
only -- the experiment-files tree is a completely separate sync, same
filter as `stage`'s own, shown just below):

```bash
rsync -a ~/hpc_commands/ bb-server1:/data/OceanICU/oceanicu_3d/experiments/hpc_commands/
rsync -a --include 'generated*.py' --include 'generated*.yaml' \
    --include 'gotm.yaml' --include 'fabm*.yaml' \
    --include '*/' --exclude '*' ~/experiments/ \
    bb-server1:/data/OceanICU/oceanicu_3d/experiments/
```

**From bb-server1 to the HPC**, both trees are automated, symmetric to
`push_registry_snapshot.sh` going the other direction, both run on the
HPC's **login node** specifically (the only place with outbound reach;
see "Keeping bb-server1's copy of the registry up to date"):

```bash
OCEANICU_EXPERIMENT_ROOT_BASE=/local/path/experiments \
    bin/pull_experiment_files.sh bb-server1:/data/OceanICU/oceanicu_3d/experiments
    # same generated*.py/generated*.yaml/gotm.yaml/fabm*.yaml filter as
    # `stage` itself, no
    # --delete, so nothing already present (including the registry DB and
    # real chunk output sitting in this same tree) is ever touched beyond
    # what it pulls in.

python get_commands_and_update_registry.py --db /local/path/submission_registry.sqlite \
    --queue-dir /local/path/hpc_commands/ \
    --pull-from bb-server1:/data/OceanICU/oceanicu_3d/experiments/hpc_commands
    # rsyncs bb-server1's hpc_commands/ in first (reports what changed,
    # or "up to date, nothing new"), THEN processes every queue_*.yaml
    # found there, combined and applied in queued_at order across all of
    # them, regardless of whose file an entry lives in. (--queue PATH
    # still works too, for a single exact file -- but never combined
    # with --pull-from, which syncs a whole directory.)
```

**These two run chained (`pull_experiment_files.sh && get-commands-and-
update-registry`), NOT as two independent cron lines -- this matters,
not just tidiness.** They used to be separate crons at `*/15` and hourly
respectively, which land on the exact same minute every hour (`:00`) with
no guaranteed ordering between them: a real race, since the presence-check
on a queued `add` (below) depends on the file-pull having already
happened. Chaining with `&&` makes the dependency explicit and
deterministic -- if the file-pull fails, the apply step correctly never
runs at all, rather than maybe winning the race anyway. See the actual
crontab line `setup_experiment_tracking.sh hpc` prints (further down) for
the exact chained form, including why it needs `export` statements rather
than bare `VAR=val` prefixes once more than one command is involved.

Omit `--pull-from` to fall back to the older behavior (`apply_commands.py`'s
original, before this script was renamed): apply whatever's already
local, however it got there -- a human running `rsync` by hand, for
instance, if that's ever preferred over the automated pull.

**Don't wait for the cron interval if something's urgent.** The cron
line is just this exact same command run on a schedule -- nothing about
it is special or exclusive. If a batch of commands needs to land right
away (several urgent `pause`s, a `set-stop-date` that has to beat an
already-running chunk's next resubmission, whatever), `rsync` the queue
up to bb-server1 as usual and then, from an interactive shell on the
HPC's login node, just run the same command by hand:

```bash
# on the login node, any time -- not just when cron happens to fire
# (get-commands-and-update-registry once running/bin is on PATH, see
# "Use `oceanicu-experiments`" at the top -- or the full path, same as cron uses)
get-commands-and-update-registry --db /local/path/submission_registry.sqlite \
    --queue-dir /local/path/hpc_commands/ \
    --pull-from bb-server1:/data/OceanICU/oceanicu_3d/experiments/hpc_commands

# --db/--queue-dir both fall back to an env var if omitted
# (OCEANICU_EXPERIMENT_DB/OCEANICU_HPC_COMMANDS_DIR) -- if those are
# already exported (they usually are, in an interactive login-node
# shell), the equivalent shortcut is just:
get-commands-and-update-registry --pull-from bb-server1:/data/OceanICU/oceanicu_3d/experiments/hpc_commands
```

Fine to run this even with the cron job also active -- applying is
idempotent (an already-`applied`/`failed` entry is never touched again),
so running it twice in reasonably quick succession just means the
second run reports "up to date, nothing new" / "nothing pending", no
double-apply. The one thing NOT covered by that idempotency: two
instances writing to the exact same queue file at the *literal same
instant* (this manual run landing mid-write of a cron-triggered one)
could in principle corrupt that file -- each write is "open, truncate,
write the whole thing," not an atomic rename, and nothing else backs
`hpc_commands/` up the way `push_registry_snapshot.sh` backs up the
registry. Vanishingly unlikely for a one-off manual run (write-back is
near-instant), and never a risk to the registry itself either way
(SQLite's own locking handles that) -- just don't make a habit of firing
this from two different terminals at once as a matter of course.

For each `pending` entry: an `add` first checks that `script`/`config`
are actually present at the real (resolved) `experiment_root` --
`stage` (wherever it ran) and `bin/pull_experiment_files.sh` (above) are
what put them there, not this step, which never copies anything itself,
only verifies. A missing file marks the command `failed` and never
registers a file-less experiment. Then every action replays through
`oceanicu_experiments.py`'s own CLI (reconstructed from the stored args
as real `--flag` values), so applying a queued command goes through
identical validation to running it directly. Already-`applied`/`failed`
entries are skipped, so re-running this script on a queue that hasn't
changed is always a safe no-op. The file is rewritten after *each*
command, not just at the end, so a crash partway through never loses
already-applied statuses.

**`--pull-from` merges by id, it does not overwrite (fixed 2026-09-02):**
`_pull` rsyncs the remote directory into a throwaway staging area, then
merges each staged file into this machine's own local copy keyed by
each entry's own unique `id` -- an id this machine has already resolved
(`status != pending`, from actually applying it) keeps that resolution
no matter what the upstream copy still says (upstream has no push-back
channel of its own, so its copy of an already-applied id can sit at
`pending` forever); only genuinely NEW ids get added. This is the
actual reason the `id` field exists.

This used to be a plain directory rsync (`-au`), not a merge -- every
pull would silently revert already-resolved entries back to `pending`.
Usually harmless (most actions are idempotent) except for two real
incidents that prompted this fix: `add` failing loudly on a duplicate
`experiment_id` (`IntegrityError`, noisy but not data-corrupting), and
-- the actually dangerous one, confirmed in production 2026-09-02 -- a
`submit-chunk` entry re-arming itself and firing a second, real
`sbatch` call for an experiment that was already running, a genuine
double-submission risk, not just cosmetic noise.

**Push-back (paper trail, separate from the merge fix above):** after
applying, a queue file containing ONLY the entries that actually
changed status THIS round (not this machine's whole accumulated local
copy, which also holds every entry resolved in earlier rounds) gets
written and pushed BACK to the same `--pull-from` remote directory --
under a renamed, non-`queue_*.yaml` name (e.g. `queue_kb.yaml` ->
`applied-queue_kb-20260902T120000Z.yaml`), never overwriting the live
file. Lets whoever's on bb-server1 see exactly what happened in a given
round -- what got applied/failed and its real result note -- without
logging into the HPC, and without wading through everything ever
resolved to find it. Purely additive on top of the merge fix, not a
substitute for it -- this is what let us actually diagnose the
2026-09-02 incident (the archival file showed the real "Submitted batch
job NNNNNN" applied status even though the live queue file upstream
still showed it pending).

**`get_commands_and_update_registry.py` never calls `sbatch`, for any
experiment, new or resubmitting.** Submitting a job is always a deliberate
manual action on whoever's machine actually runs SLURM -- this only
ever touches the registry's `experiments`/`history` rows. Once an experiment is
registered (and its files are in place), starting it is the same manual
`cd /path/to/running && sbatch --export=ALL,EXPERIMENT_ID=...,OCEANICU_EXPERIMENT_DB=... run_chunk.slurm` as
always; after that, self-resubmission for future chunks is unaffected
and automatic as already documented above.

`get_commands_and_update_registry.py` refuses an `ssh://` `--db`
outright -- it only ever makes sense run locally, on the machine that
actually holds the registry.

**Known gap, not introduced by this mechanism:** `set-priority`/
`set-chunk-delay`/`set-stop-date`/etc. silently succeed even for a
nonexistent `experiment_id` (the underlying `UPDATE ... WHERE experiment_id = ?` just
matches zero rows, no error) -- a typo'd `experiment_id` in a queued command
will show as `applied`, not `failed`. Worth knowing when composing
queue entries; not yet fixed.

**Every applied entry also gets a `queue_command` row in that
experiment's own `history`** (added 2026-09-03), independent of the
push-back file above and of whatever history entry the applied action
itself already writes (`priority_changed`, `chunk_started`, `removed`,
...). This is what makes "what queued commands actually touched this
experiment, and who really queued them" answerable straight from
`oceanicu-experiments show`, without cross-referencing archival
`applied-queue_*.yaml` files or SSH-ing anywhere:

```
history:
timestamp                  user  event             detail
2026-09-03T10:44:24+00:00  kb    priority_changed  -5 -> 42
2026-09-03T10:44:24+00:00  kb    queue_command     cmd-20260903T104420Z-2876 (set-priority) from queue_kb.yaml, queued_at=2026-09-03T10:44:20+00:00 -> applied: fake/notstarted/spare: priority set to 42
```

The `user` on this entry is deliberately `queued_by` from the queue
file itself -- i.e. whoever actually ran `oceanicu-experiments --queue
...` -- **not** whoever's OS account happens to run the apply step
(typically the HPC login-node cron identity). The action's own history
entry right above it (`priority_changed` etc.) still carries that
apply-time identity, unchanged -- this is a second, complementary
entry giving the real originator. This distinction caused real
confusion in production before this was added: every queue-applied
action showing the cron user's name made it look like someone else was
actively at the terminal, when most were the user's own queued
commands finally landing.

Written by `get_commands_and_update_registry.py` itself
(`rt.record_queue_command`), right after each entry's status is
decided -- covers the `add`-file-check failure path too, not just the
subprocess success/failure branches, so a refused/failed queued
command is traceable the same way a successful one is. Best-effort and
non-fatal: if this write itself fails for some reason, it prints a
`WARNING` and the actual apply result is unaffected either way.

## Keeping bb-server1's copy of the registry up to date

The command queue above covers requests flowing IN to the HPC (add an
experiment, change a setting). The other direction -- status flowing OUT, so
you can actually see progress from bb-server1/your workstation -- is a
separate mechanism, `push_registry_snapshot.sh`. It doesn't take a new
snapshot itself; it ships out whatever `experiment_tracking.py`'s own
git-backup mechanism ("Accidental-deletion protection" above) already
committed, `rsync`'d to bb-server1 with `--chmod=a-w` (read-only on
arrival, so an accidental write against that copy fails loudly instead
of silently diverging the mirror).

**On this project's actual HPC, use the login-node cron -- it's the only
mechanism that works here, not one option among several:**

```bash
*/10 * * * * OCEANICU_EXPERIMENT_DB=/path/submission_registry.sqlite /path/to/oceanicu_3d/running/bin/push_registry_snapshot.sh
```

(needs outbound reach, which the login node has and compute nodes don't).

**Same "don't wait for the interval" note as the command-queue side:**
this is just the same command on a schedule -- nothing stops you running
it by hand (`push_registry_snapshot.sh`, once `running/bin` is on `PATH`,
or the full path, same as cron uses) right after a chunk finishes if you
want bb-server1 updated immediately rather than within the next 10
minutes. Idempotent either way -- `push_registry_snapshot.sh` only ever
ships whatever the latest git-backup snapshot already is, so running it
twice in a row just re-sends (or, with `--checksum`, effectively no-ops
on) the same file.

There's also a best-effort, event-driven path built into `run_chunk.slurm`
itself -- right before each self-resubmission, it tries to `ssh` a
compute node to `$OCEANICU_LOGIN_NODE` (if that env var is set, e.g. via
`setup_experiment_tracking.sh`'s optional 4th `hpc` argument) and run
`push_registry_snapshot.sh` there. **Confirmed 2026-08-29, directly by
PML: compute nodes on this project's HPC cannot `ssh` to their own login
node at all** -- `investigations/test_compute_to_login_ssh.sbatch` was built to check
exactly this. So on THIS cluster, never set `OCEANICU_LOGIN_NODE` -- it
would just silently never fire (harmless, but pointless). The mechanism
stays in the code because it might work on a different cluster this
tooling gets deployed to someday, not because it's a live option here.

Since `$HOME`/`/work` are shared between login and compute nodes here
(confirmed 2026-08-29), any env var set once in `~/.bashrc` (via
`setup_experiment_tracking.sh`) is automatically visible on every compute node
too, via `run_chunk.slurm`'s own `source ~/.bashrc` -- no per-node setup,
no threading anything through `sbatch --export=`. That's what makes
`OCEANICU_EXPERIMENT_DB`/`OCEANICU_EXPERIMENT_ROOT_BASE`/`OCEANICU_HPC` work with a
single one-time setup call; it just doesn't help the event-driven push
specifically, since that needs actual network reach, not merely a
shared filesystem.

For a chunk finishing specifically (the moment most worth syncing
promptly): set `OCEANICU_DB_BACKUP_EVERY_N_WRITES=1` on the HPC so a
fresh snapshot commit exists after every single write, including every
`finish_chunk()` call -- otherwise the default (5) means a real snapshot
might lag a few writes behind the latest chunk completion.

**A third option, for near-immediate pushes without the compute-node-ssh
dependency:** `watch_registry_and_push.sh` -- a persistent `inotifywait`
watcher, run on the LOGIN NODE, that pushes the moment a new snapshot
commit actually exists (watches the `.backups/` snapshot file itself,
not the live registry, since that file changes exactly when there's
something new worth pushing). A persistent process on a shared login
node risks getting killed by idle/session-limit policies (the same
concern that ruled out a bare background polling loop for
`get_commands_and_update_registry.py`), so it's meant to be kept alive by its own cron
watchdog, `restart_registry_watcher.sh`, rather than started once by
hand and left unsupervised. Both live in `running/bin` (see "Use
`oceanicu-experiments`" at the top) -- handy for a one-off manual restart from
anywhere once that's on `PATH`, by their own name (e.g.
`restart_registry_watcher.sh`) from an interactive login-node shell.
**cron itself doesn't source `~/.bashrc`**, though (same caveat as the
`get_commands_and_update_registry.py` cron above), so PATH isn't
populated there unless the crontab line sets it explicitly -- the
crontab entry itself uses the full path instead:

```bash
# on the login node
0 * * * * OCEANICU_EXPERIMENT_DB=/path/submission_registry.sqlite /path/to/oceanicu_3d/running/bin/restart_registry_watcher.sh
```

The watchdog checks a pidfile (`kill -0` on the recorded PID), not
`pgrep -f` on the script name -- `pgrep -f` matches a process's *entire*
command line, and testing this during development confirmed it
false-positives on anything else that happens to mention the filename
(a wrapping shell's own echoed command text was enough to fool it).
Verified end-to-end with a stand-in process: starts when nothing's
running, is a correct no-op when the watcher is alive, and correctly
restarts with a fresh PID after the watcher is killed and its pidfile
cleaned up by its own `trap EXIT`.

This needs `inotify-tools` (`inotifywait`) installed on the login node --
a standard package, but not guaranteed present, and this project's HPC
has no root access to install one the normal way (`apt`/`yum`). It's
also available via conda-forge (confirmed 2026-08-30: `conda search -c
conda-forge inotify-tools` finds it, versions up to 3.20.2) --
installable into an existing env with no root needed at all. That env's
own `bin/` isn't on `PATH` in a cron context, though (cron doesn't
activate conda, same reason it doesn't source `~/.bashrc`), so both
scripts accept an optional override pointing at the exact binary
instead of relying on `PATH`:

```bash
OCEANICU_INOTIFYWAIT=/path/to/envs/pygetm/bin/inotifywait
```

Set once in the crontab line for `restart_registry_watcher.sh`; the
watcher it starts inherits it automatically (plain env-var inheritance,
nothing extra needed). Falls back to a bare `inotifywait` search on
`PATH` if unset -- for a system install, or an interactive shell where
the right conda env is already active.

If `inotifywait` (with or without the override) is missing entirely,
the watchdog doesn't retry every interval forever -- it logs one clear
message the first time (a sentinel file suppresses repeats) and exits
without attempting to start anything, self-healing automatically if it
becomes available later. Verified: the message prints exactly once
across repeated runs while missing, and disappears (silently, no
special handling needed) once the binary -- real or overridden -- is
found.

Run this *alongside*, not instead of, the plain cron above -- if the
watcher or `inotifywait` itself turns out not to work as expected, the
periodic push still covers you.

## Pushing getm*.log files to bb-server1

Every chunk writes its own `getm*.log` alongside the driver script, in
the experiment's own directory -- useful for a post-mortem regardless
of whether the chunk succeeded or failed, but only if it actually
reaches bb-server1 (or a workstation) rather than staying stuck on the
HPC. `push_experiment_logs.sh` (`running/bin`) rsyncs `getm*.log` files
out to bb-server1, mirroring `OCEANICU_EXPERIMENT_ROOT_BASE`'s own
`NSe/{CMEMS,WOA,CMIP6,...}/<model>/<scenario>/<run>/` structure exactly
-- the same shape `stage`/`pull_experiment_files.sh` already use for
driver scripts, just a different file pattern and the opposite
direction.

**Not** triggered from inside `run_chunk.slurm` itself, on either
success or failure -- that script runs on a **compute node**, which
cannot reach bb-server1 any more than it can `ssh` to its own login
node (confirmed 2026-08-29, see the registry-push section above). A
periodic login-node cron covers "on finish, success or failure" well
enough instead: `getm*.log` is meaningful either way, so there's no
exit-code-aware logic to get right in the job script at all --

```bash
# on the login node
*/15 * * * * OCEANICU_EXPERIMENT_ROOT_BASE=/path/experiments /path/to/oceanicu_3d/running/bin/push_experiment_logs.sh
```

Same `-u` (update) convention as `pull_experiment_files.sh`'s own use of
it -- skips anything newer on bb-server1 than here. Doesn't touch
anything else in the tree (driver scripts, real `.nc` output, restarts)
-- `--include 'getm*.log'` is a strict whitelist, same shape as every
other sync in this pipeline.

## Transferring finished chunks to bb-server1

Finished runs go to `bb-server1:/data/OceanICU/DTU/` (or
`$OCEANICU_TRANSFER_DEST`), under the same relative path as under
`OCEANICU_EXPERIMENT_ROOT_BASE`, e.g.
`DTU/NSe/CMIP6/GFDL-ESM4/ssp126/p01EM_avc/000_20100101_20150101/`. The
copy is `running/transfer.py`; it always runs on the **login node**
(compute nodes can't reach bb-server1).

- **Automatically, per chunk.** When a chunk ends with exit 0,
  `chunk_runner.py` writes a request file to
  `$OCEANICU_EXPERIMENT_ROOT_BASE/transfer_requests/` -- only if that
  folder exists, which is the on/off switch. A login-node cron runs
  `oceanicu-experiments transfer --pending-requests` every 3 hours and
  pushes exactly those chunks. A request that went through moves to
  `transfer_requests/done/`; a failed one (no space, network) stays and is
  retried next time.

  ```bash
  # on the login node
  0 */3 * * * OCEANICU_EXPERIMENT_DB=/path/submission_registry.sqlite OCEANICU_EXPERIMENT_ROOT_BASE=/path/experiments /path/to/oceanicu_3d/running/bin/oceanicu-experiments transfer --pending-requests >> /path/hpc_commands/transfer.log 2>&1
  ```

- **By hand or queued, for runs that finished earlier.**
  `oceanicu-experiments --queue ... transfer --experiment-id ID` sends
  all its `done` chunks (`--chunk N` repeatable for specific ones);
  `--path REL` sends a folder (whole, or `--chunk`). `--size-only` only
  reports the size and the free space. Applied from the queue it detaches
  and runs in the background, so the 15-minute queue cron isn't held up.

Every push sends the chunk folder whole (output, restarts, `getm*.log`,
`slurm-*.out`) plus the experiment's own `generated_*`, `fabm*.yaml`,
`gotm.yaml` and `chunk_runner.log`. `*.attempt-*` folders,
`.ices_daily_compression_tmp/` and `__pycache__/` are left out. rsync
`-rlt -u --partial`, never `--delete`; files arrive group-writable
(`--chmod=D2775,F664`).

Before copying, the size is compared with the free space at the
destination: it refuses if less than `--min-free` GB (default 500) would
be left (bb-server1's `/data` filled up completely on 2026-12-21). One
transfer at a time (`transfer_requests/.lock`). Logs are in
`transfer_requests/logs/` and copied to `DTU/_transfer_logs/`.

**Never overwritten silently.** rsync replaces a file that arrives under
the same name (`-u` only spares files that are newer at the destination),
e.g. when an experiment is rerun under the same name. So:

- Every file a transfer replaces at the destination is moved to
  `DTU/_replaced/<stamp>/<experiment path>/...` first (`--backup-dir`),
  never lost. Clean that up by hand once checked.
- Before sending, the destination is listed. A chunk folder that already
  holds files this transfer didn't put there (not in the ledger, and not
  an identical copy: same size and mtime) is refused and logged, e.g. a
  copy made by hand or an earlier version. The other chunks still go.
  `transfer --overwrite` sends it anyway (replaced files still go to
  `_replaced/`). `--pending-requests` never overwrites: such a request
  stays pending until someone decides. Experiment-level files
  (`generated_*`, `gotm.yaml`, ...) are replaced, but kept in `_replaced/`.
- No `--delete`: files only the old version had stay at the destination.

**What has been synced, and removing it here on demand.** After every
successful transfer, each sent file that is at the destination with the
same size goes into a ledger,
`transfer_requests/synced/<experiment path with / as __>.tsv` (path, size,
mtime, time of sync, destination), copied to `DTU/_transfer_logs/synced/`.
Nothing is ever removed automatically.

- `transfer --list-synced --experiment-id ID` (or `--path REL`): per
  chunk folder, what has been synced and how much of it is still here.
- `transfer --remove-synced --experiment-id ID [--chunk N] [--yes]`:
  without `--yes` only reports. It removes only files that are in the
  ledger, unchanged here since the sync (size and mtime), still at the
  destination with the same size (checked again now) and inside a chunk
  folder the registry has as `done`. Never touched: the experiment's own
  files, a running chunk, and the restart of the newest done chunk
  (needed to continue), unless the experiment is complete or
  `--include-last-restart` is given. Emptied chunk folders keep a
  `REMOVED_AFTER_SYNC.txt`. Works queued as well, e.g.
  `oceanicu-experiments --queue ... transfer --remove-synced --experiment-id ID --yes`.

`oceanicu-experiments --queue ... disk-space [--experiment-id ID]` asks
the HPC for `df`/quota (and `du -sh` per experiment). Read the answer,
and the outcome of any queued command, from orca with
`oceanicu-experiments queue-result [--action disk-space] [--id cmd-...]`.

`oceanicu-experiments --queue ... job-queue [--all]` asks the HPC for
`squeue` of the user the queue runs as. Each job is matched to its
experiment: a running job by the chunk that recorded its job id, a
pending job by its SLURM Comment, which `run_chunk.slurm` (`_submit`) and
`submit-chunk` set to the experiment id right after `sbatch`, best effort
(a failing `scontrol update` never blocks a submission). Pending jobs show
SLURM's expected start and reason. It also lists `in_progress`
experiments with no chunk running (between chunks: waiting in a pending
job, or stuck) and chunks the registry has as running whose job squeue no
longer knows. `--all` adds cpus running/pending per user, `sinfo -s`, and per node
its cores, memory, state and the reason it is down.
Never writes the registry. Jobs submitted before the label existed show
`?` as their experiment.

## What's not built yet

- **No folder scanning.** `add`/`remove` are the only way experiments enter or
  leave the registry -- nothing walks the experiments tree looking for
  new `<model>/<scenario>/<run-name>` folders to register automatically.
- A **web status page** is planned as part of `ocean-post` -- not built
  here; this registry is the data source for it whenever that's ready.
- No `--output-dir` flag on the driver scripts themselves (that would
  need a change in `pygetm-config`'s codegen, deliberately left alone) --
  `chunk_runner.py` gets the same effect today by running the driver with
  its working directory set to the chunk folder.

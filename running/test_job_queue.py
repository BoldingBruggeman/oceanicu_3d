"""job-queue: squeue matched to experiments (fake squeue on PATH, real temp registry)."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import experiment_tracking as rt  # noqa: E402

SQUEUE_MINE = (
    "17435|RUNNING|5:01:00|2-00:00:00|4|183|2026-12-25T07:45:03|(null)|scyllacpu[22-25]\n"
    "17500|PENDING|0:00|2-00:00:00|4|183|2026-12-25T22:00:00|NSe/b|Resources\n"
    "17501|PENDING|0:00|2-00:00:00|1|50|N/A|(null)|Priority\n"
)
SQUEUE_ALL = "rict|RUNNING|183\nrict|PENDING|183\nbob|RUNNING|64\n"


def _fake_bin(tmp_path: Path, squeue_rc: int = 0) -> Path:
    b = tmp_path / "bin"
    b.mkdir()
    (b / "mine.txt").write_text(SQUEUE_MINE)
    (b / "all.txt").write_text(SQUEUE_ALL)
    (b / "squeue").write_text(
        "#!/bin/bash\n"
        f"[ {squeue_rc} -ne 0 ] && {{ echo 'slurm down' >&2; exit {squeue_rc}; }}\n"
        f'case " $* " in *" -u "*) cat {b}/mine.txt ;; *) cat {b}/all.txt ;; esac\n')
    (b / "sinfo").write_text("#!/bin/bash\n"
                             "case \" $* \" in *\" -N \"*) echo 'NODELIST CPUS MEMORY STATE REASON' ;; "
                             "*) echo 'PARTITION AVAIL NODES(A/I/O/T)' ;; esac\n")
    for f in ("squeue", "sinfo"):
        (b / f).chmod(0o755)
    return b


def _registry(tmp_path: Path) -> Path:
    db = tmp_path / "registry.sqlite"
    with rt.connect(str(db)) as conn:
        for e in ("NSe/a", "NSe/b", "NSe/c"):
            rt.add_experiment(conn, experiment_id=e, experiment_root="/tmp/x", script="s.py",
                              config="c.yaml", initial_date="2020-01-01", stop_date="2030-01-01")
        rt.start_chunk(conn, experiment_id="NSe/a", chunk_index=4, start="2030-01-01", stop="2035-01-01",
                       chunk_dir="/tmp/x/4", load_restart=None, save_restart="/tmp/x/4/r.nc",
                       slurm_job_id="17435")
        rt.start_chunk(conn, experiment_id="NSe/c", chunk_index=0, start="2020-01-01", stop="2021-01-01",
                       chunk_dir="/tmp/x/0", load_restart=None, save_restart="/tmp/x/0/r.nc",
                       slurm_job_id="999")
        for e in ("NSe/b",):  # between chunks: one finished, next not started
            rt.start_chunk(conn, experiment_id=e, chunk_index=0, start="2020-01-01", stop="2021-01-01",
                           chunk_dir="/tmp/x/0", load_restart=None, save_restart="/tmp/x/0/r.nc",
                           slurm_job_id="1")
            rt.finish_chunk(conn, experiment_id=e, chunk_index=0, exit_code=0)
    return db


def _cli(tmp_path, *a, squeue_rc=0, db=None):
    b = _fake_bin(tmp_path, squeue_rc)
    env = {**os.environ, "PATH": f"{b}:{os.environ['PATH']}", "USER": "rict"}
    if db:
        env["OCEANICU_EXPERIMENT_DB"] = str(db)
    return subprocess.run([sys.executable, str(HERE / "oceanicu_experiments.py"), "job-queue", *a],
                          capture_output=True, text=True, env=env)


def test_jobs_matched_to_experiments(tmp_path):
    db = _registry(tmp_path)
    r = _cli(tmp_path, db=db)
    assert r.returncode == 0, r.stderr
    out = r.stdout
    assert "3 job(s)" in out
    line = next(ln for ln in out.splitlines() if ln.startswith("17435"))
    assert "NSe/a chunk 4 (2030-01-01 -> 2035-01-01)" in line
    line = next(ln for ln in out.splitlines() if ln.startswith("17500"))
    assert "NSe/b" in line and "2026-12-25T22:00:00" in line and "Resources" in line
    line = next(ln for ln in out.splitlines() if ln.startswith("17501"))
    assert " ? " in line and " - " in line  # unlabelled, no expected start
    assert "between chunks: NSe/b: a pending job carries its name" in out
    assert "registry says running, squeue doesn't know job 999: NSe/c chunk 0" in out
    assert "all users" not in out


def test_all_users_summary(tmp_path):
    r = _cli(tmp_path, "--all", db=_registry(tmp_path))
    assert r.returncode == 0, r.stderr
    assert "all users: cpus running / pending" in r.stdout
    rict = next(ln for ln in r.stdout.splitlines() if ln.strip().startswith("rict"))
    assert rict.split()[1:] == ["183", "183"]
    assert "PARTITION" in r.stdout and "NODELIST CPUS MEMORY STATE REASON" in r.stdout


def test_squeue_failure_is_reported(tmp_path):
    r = _cli(tmp_path, squeue_rc=1, db=_registry(tmp_path))
    assert r.returncode == 1 and "squeue failed" in r.stderr and "slurm down" in r.stderr


def test_no_squeue(tmp_path):
    env = {**os.environ, "PATH": "/nonexistent", "USER": "rict"}
    r = subprocess.run([sys.executable, str(HERE / "oceanicu_experiments.py"), "job-queue"],
                       capture_output=True, text=True, env=env)
    assert r.returncode == 1 and "squeue not found" in r.stderr


def test_registry_unreadable_still_lists_jobs(tmp_path):
    bad = tmp_path / "not_a_db.sqlite"
    bad.write_text("this is not sqlite " * 100)
    r = _cli(tmp_path, db=bad)
    assert r.returncode == 0, r.stderr
    assert "3 job(s)" in r.stdout and "registry not read" in r.stdout


def test_job_queue_is_queueable(tmp_path):
    q = tmp_path / "queue_kb.yaml"
    r = subprocess.run([sys.executable, str(HERE / "oceanicu_experiments.py"), "--queue", str(q),
                        "job-queue", "--all"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert "action: job-queue" in q.read_text() and "all: true" in q.read_text()

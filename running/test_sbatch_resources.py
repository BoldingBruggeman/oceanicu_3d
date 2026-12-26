"""sbatch asks for nodes from the experiment's np, not run_chunk.slurm's fixed 3x64 header."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import experiment_tracking as rt  # noqa: E402


@pytest.mark.parametrize("np_, want", [
    (1, ["--nodes=1", "--ntasks-per-node=1"]),
    (50, ["--nodes=1", "--ntasks-per-node=50"]),
    (125, ["--nodes=1", "--ntasks-per-node=125"]),
    (128, ["--nodes=1", "--ntasks-per-node=128"]),
    (129, ["--nodes=2", "--ntasks-per-node=65"]),
    (183, ["--nodes=2", "--ntasks-per-node=92"]),
    (384, ["--nodes=3", "--ntasks-per-node=128"]),
])
def test_resource_args(np_, want):
    assert rt.sbatch_resource_args(np_, cores_per_node=128) == want


def test_cores_per_node_from_env(monkeypatch):
    monkeypatch.setenv("OCEANICU_CORES_PER_NODE", "64")
    assert rt.sbatch_resource_args(125) == ["--nodes=2", "--ntasks-per-node=63"]


def _submit(tmp_path, np_):
    db = tmp_path / "registry.sqlite"
    with rt.connect(str(db)) as conn:
        rt.add_experiment(conn, experiment_id="NSe/a", experiment_root="/tmp/x", script="s.py",
                          config="c.yaml", initial_date="2020-01-01", stop_date="2030-01-01", np=np_)
    b = tmp_path / "bin"
    b.mkdir()
    (b / "sbatch").write_text(f'#!/bin/bash\necho "$@" > {tmp_path}/args\necho "Submitted batch job 4242"\n')
    (b / "scontrol").write_text("#!/bin/bash\nexit 0\n")
    for f in ("sbatch", "scontrol"):
        (b / f).chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    env = {**os.environ, "PATH": f"{b}:{os.environ['PATH']}", "HOME": str(home)}
    r = subprocess.run([sys.executable, str(HERE / "oceanicu_experiments.py"), "submit-chunk",
                        "--db", str(db), "--experiment-id", "NSe/a"],
                       capture_output=True, text=True, env=env)
    return r, (tmp_path / "args").read_text()


def test_submit_chunk_asks_for_one_node_at_np_125(tmp_path):
    r, args = _submit(tmp_path, 125)
    assert r.returncode == 0, r.stderr
    assert "--nodes=1 --ntasks-per-node=125 --export=ALL,EXPERIMENT_ID=NSe/a" in args
    assert "Submitted batch job 4242" in r.stdout


def test_submit_chunk_two_nodes_at_np_183(tmp_path):
    _, args = _submit(tmp_path, 183)
    assert args.startswith("--nodes=2 --ntasks-per-node=92 ")


def test_kill_pending_cancels_only_this_experiments_pending_jobs(tmp_path):
    b = tmp_path / "bin"
    b.mkdir()
    (b / "squeue").write_text("#!/bin/bash\nprintf '17442|NSe/a\\n17443|NSe/b\\n17444|(null)\\n'\n")
    (b / "scancel").write_text(f'#!/bin/bash\necho "$@" >> {tmp_path}/cancelled\n')
    for f in ("squeue", "scancel"):
        (b / f).chmod(0o755)
    env = {**os.environ, "PATH": f"{b}:{os.environ['PATH']}"}
    r = subprocess.run([sys.executable, str(HERE / "oceanicu_experiments.py"), "kill", "--pending",
                        "--db", str(tmp_path / "r.sqlite"), "--experiment-id", "NSe/a"],
                       capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "cancelled").read_text().split() == ["17442"]
    r = subprocess.run([sys.executable, str(HERE / "oceanicu_experiments.py"), "kill", "--pending",
                        "--db", str(tmp_path / "r.sqlite"), "--experiment-id", "NSe/zzz"],
                       capture_output=True, text=True, env=env)
    assert r.returncode == 0 and "nothing to cancel" in r.stdout


def _list_status(db, exp):
    r = subprocess.run([sys.executable, str(HERE / "oceanicu_experiments.py"), "list", "--db", str(db)],
                       capture_output=True, text=True)
    line = next(ln for ln in r.stdout.splitlines() if ln.startswith(exp + " "))
    return line.split()[1]


def test_list_shows_queued_between_submit_and_chunk_start(tmp_path):
    r, _ = _submit(tmp_path, 125)
    db = tmp_path / "registry.sqlite"
    assert r.returncode == 0
    assert _list_status(db, "NSe/a") == "queued"
    with rt.connect(str(db)) as conn:
        rt.start_chunk(conn, experiment_id="NSe/a", chunk_index=0, start="2020-01-01", stop="2021-01-01",
                       chunk_dir="/tmp/x/0", load_restart=None, save_restart="/tmp/x/0/r.nc",
                       slurm_job_id="4242")
    assert _list_status(db, "NSe/a") == "in_progress"
    with rt.connect(str(db)) as conn:
        rt.finish_chunk(conn, experiment_id="NSe/a", chunk_index=0, exit_code=0)
        rt.log_job_submitted(conn, "NSe/a", "4243")
    assert _list_status(db, "NSe/a") == "queued"
    with rt.connect(str(db)) as conn:
        rt.log_job_cancelled(conn, "NSe/a", "4243")
    assert _list_status(db, "NSe/a") == "in_progress"
    with rt.connect(str(db)) as conn:
        assert rt.get_experiment(conn, "NSe/a")["status"] == "in_progress"   # stored status untouched

"""Which experiment a finishing job chain picks up next (next_experiment_to_start):
not_started ones and interrupted ones waiting to continue from a snapshot, by priority.

Run with:  python3 -m pytest test_next_experiment.py -v
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import experiment_tracking as rt  # noqa: E402


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("OCEANICU_DB_BACKUP_EVERY_N_WRITES", "0")
    with rt.connect(tmp_path / "registry.sqlite") as c:
        yield c


def _add(conn, tmp_path, eid, priority=0):
    root = tmp_path / eid.replace("/", "_")
    root.mkdir()
    rt.add_experiment(conn, experiment_id=eid, experiment_root=str(root), script="s.py", config="c.yaml",
                      initial_date="2010-01-01", stop_date="2030-01-01", chunk_multiplier=5, priority=priority)
    return root


def _chunk(conn, eid, exit_code=None, index=0):
    rt.start_chunk(conn, experiment_id=eid, chunk_index=index, start="2010-01-01", stop="2015-01-01",
                   chunk_dir=f"/x/{index}", load_restart=None, save_restart=f"/x/{index}/r.nc", slurm_job_id="1")
    if exit_code is not None:
        rt.finish_chunk(conn, experiment_id=eid, chunk_index=index, exit_code=exit_code)
        rt.recompute_experiment_status(conn, eid)


def test_rerun_from_snapshot_outranks_lower_priority_not_started(conn, tmp_path):
    _add(conn, tmp_path, "A/new", priority=10)
    _add(conn, tmp_path, "B/interrupted", priority=80)
    _chunk(conn, "B/interrupted")
    rt.rerun_from(conn, "B/interrupted", force=True, from_snapshot=True, cancel_jobs=False)
    assert rt.get_experiment(conn, "B/interrupted")["status"] == "failed"
    assert rt.next_experiment_to_start(conn) == "B/interrupted"


def test_higher_priority_not_started_still_goes_first(conn, tmp_path):
    _add(conn, tmp_path, "A/new", priority=90)
    _add(conn, tmp_path, "B/interrupted", priority=80)
    _chunk(conn, "B/interrupted")
    rt.rerun_from(conn, "B/interrupted", force=True, from_snapshot=True, cancel_jobs=False)
    assert rt.next_experiment_to_start(conn) == "A/new"


def test_orphaned_chunk_is_picked_up(conn, tmp_path):
    _add(conn, tmp_path, "B/orphaned")
    _chunk(conn, "B/orphaned", exit_code=rt.EXIT_CODE_ORPHANED)
    assert rt.next_experiment_to_start(conn) == "B/orphaned"


@pytest.mark.parametrize("exit_code", [rt.EXIT_CODE_KILLED, 1, rt.EXIT_CODE_RUNNER_ERROR])
def test_plain_kill_and_model_failure_are_left_alone(conn, tmp_path, exit_code):
    _add(conn, tmp_path, "B/stopped")
    _chunk(conn, "B/stopped", exit_code=exit_code)
    assert rt.next_experiment_to_start(conn) is None


def test_paused_or_running_interrupted_experiment_is_skipped(conn, tmp_path):
    root = _add(conn, tmp_path, "B/paused")
    _chunk(conn, "B/paused", exit_code=rt.EXIT_CODE_ORPHANED)
    (root / "PAUSE").write_text("")
    _add(conn, tmp_path, "C/running")
    _chunk(conn, "C/running")
    assert rt.next_experiment_to_start(conn) is None


def test_orphaned_then_later_chunk_done_is_not_picked(conn, tmp_path):
    _add(conn, tmp_path, "B/recovered")
    _chunk(conn, "B/recovered", exit_code=rt.EXIT_CODE_ORPHANED, index=0)
    _chunk(conn, "B/recovered", exit_code=0, index=1)
    assert rt.get_experiment(conn, "B/recovered")["status"] == "in_progress"
    assert rt.next_experiment_to_start(conn) is None


def test_list_sort_upcoming_is_the_pick_up_order(conn, tmp_path):
    _add(conn, tmp_path, "A/new", priority=10)
    _add(conn, tmp_path, "B/interrupted", priority=80)
    _chunk(conn, "B/interrupted")
    rt.rerun_from(conn, "B/interrupted", force=True, from_snapshot=True, cancel_jobs=False)
    _add(conn, tmp_path, "C/killed", priority=99)
    _chunk(conn, "C/killed", exit_code=rt.EXIT_CODE_KILLED)
    _add(conn, tmp_path, "D/paused", priority=99)
    rt.set_control(conn, "D/paused", "paused")
    _add(conn, tmp_path, "E/running", priority=99)
    _chunk(conn, "E/running")
    assert [r["experiment_id"] for r in rt.list_experiments(conn, sort="upcoming")] == ["B/interrupted", "A/new"]
    assert [r["experiment_id"] for r in rt.list_experiments(conn, sort="upcoming", status="failed")] == ["B/interrupted"]
    assert rt.next_experiment_to_start(conn) == "B/interrupted"

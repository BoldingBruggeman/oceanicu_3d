"""transfer.py, the transfer/disk-space/queue-result subcommands, and the queue
applier's list flags and same-second ordering.

Run with:  python3 -m pytest test_transfer.py -v

The destination is a local folder (no host part), so real rsync runs without ssh.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import get_commands_and_update_registry as gc  # noqa: E402
import transfer as tr  # noqa: E402

REL = "NSe/CMIP6/MODEL/ssp126/p01E_avc"


@pytest.fixture
def tree(tmp_path, monkeypatch):
    base = tmp_path / "experiments"
    root = base / REL
    for chunk in ("000_20100101_20150101", "001_20150101_20200101"):
        (root / chunk).mkdir(parents=True)
        (root / chunk / "nse_3d.nc").write_bytes(b"x" * 1000)
        (root / chunk / f"restart_x_{chunk[-8:]}.nc").write_bytes(b"r" * 500)
        (root / chunk / "slurm-1.out").write_text("log")
    (root / "000_20100101_20150101.attempt-20261218T161912").mkdir()
    (root / "000_20100101_20150101.attempt-20261218T161912" / "old.nc").write_text("old")
    (root / "000_20100101_20150101" / ".ices_daily_compression_tmp").mkdir()
    (root / "000_20100101_20150101" / ".ices_daily_compression_tmp" / "t.nc").write_text("tmp")
    for name in ("generated_nse_cmip6.py", "generated_nse_cmip6_config.yaml", "fabm_ersem.yaml",
                 "gotm.yaml", "chunk_runner.log"):
        (root / name).write_text(name)
    (root / "notes.txt").write_text("not sent with chunks")
    dest = tmp_path / "DTU"
    dest.mkdir()
    monkeypatch.setenv("OCEANICU_EXPERIMENT_ROOT_BASE", str(base))
    monkeypatch.setenv("OCEANICU_TRANSFER_DEST", str(dest))
    return base, root, dest


def test_split_dest_and_size_parsing():
    assert tr.split_dest("bb-server1:/data/OceanICU/DTU") == ("bb-server1", "/data/OceanICU/DTU")
    assert tr.split_dest("/local/DTU") == (None, "/local/DTU")
    assert tr.parse_transfer_size("Total transferred file size: 2,105,010,576,221 bytes") == 2105010576221
    assert tr.parse_transfer_size("Total transferred file size: 1.234 bytes") == 1234


def test_no_request_without_switch_folder(tree):
    base, root, _ = tree
    assert tr.write_request("NSe/x", root, root / "000_20100101_20150101", 0) is None
    assert not (base / "transfer_requests").exists()


def test_request_written_and_processed(tree):
    base, root, dest = tree
    (base / "transfer_requests").mkdir()
    req = tr.write_request(REL, root, root / "000_20100101_20150101", 0)
    assert req is not None and req.suffix == ".req"
    data = json.loads(req.read_text())
    assert data["experiment_root"] == REL and data["chunk_dir"] == "000_20100101_20150101"

    assert tr.process_requests(min_free_gb=0) == 0
    out = dest / REL
    assert (out / "000_20100101_20150101" / "nse_3d.nc").stat().st_size == 1000
    assert (out / "000_20100101_20150101" / "restart_x_20150101.nc").exists()
    assert (out / "000_20100101_20150101" / "slurm-1.out").exists()
    for name in ("generated_nse_cmip6.py", "generated_nse_cmip6_config.yaml", "fabm_ersem.yaml",
                 "gotm.yaml", "chunk_runner.log"):
        assert (out / name).exists(), name
    assert not (out / "notes.txt").exists()
    assert not (out / "001_20150101_20200101").exists()  # only the requested chunk
    assert not (out / "000_20100101_20150101" / ".ices_daily_compression_tmp").exists()
    assert not list(out.glob("*.attempt-*"))
    assert not tr.pending_requests(base)
    assert (base / "transfer_requests" / "done" / req.name).exists()
    assert list((dest / tr.REMOTE_LOGS_DIRNAME).glob("*_pending.log"))


def test_refused_when_too_little_space_stays_pending(tree):
    base, root, dest = tree
    (base / "transfer_requests").mkdir()
    req = tr.write_request(REL, root, root / "000_20100101_20150101", 0)
    assert req is not None
    assert tr.process_requests(min_free_gb=1e12) == 1
    assert req.exists()
    assert not (dest / REL).exists()
    log = next((base / "transfer_requests" / "logs").glob("*_pending.log")).read_text()
    assert "refused" in log and "left pending" in log


def test_lock_refuses_second_transfer(tree):
    base, _, _ = tree
    with tr.transfer_lock(base):
        assert not tr.lock_is_free(base)
        with pytest.raises(tr.TransferError):
            with tr.transfer_lock(base):
                pass
    assert tr.lock_is_free(base)


def test_chunk_selection_by_index_and_name(tree):
    _, root, _ = tree
    assert [p.name for p in tr.chunk_dirs_matching(root, ["0"])] == ["000_20100101_20150101"]
    assert [p.name for p in tr.chunk_dirs_matching(root, ["001_20150101_20200101"])] == ["001_20150101_20200101"]
    with pytest.raises(tr.TransferError):
        tr.chunk_dirs_matching(root, ["7"])


def _cli(*a, env=None):
    return subprocess.run([sys.executable, str(HERE / "oceanicu_experiments.py"), *a],
                          capture_output=True, text=True, env={**os.environ, **(env or {})})


def test_cli_size_only_and_whole_path(tree):
    _, _, dest = tree
    r = _cli("transfer", "--path", REL, "--chunk", "1", "--size-only", "--min-free", "0")
    assert r.returncode == 0, r.stderr
    assert "to send" in r.stdout and not (dest / REL).exists()
    r = _cli("transfer", "--path", REL, "--min-free", "0")
    assert r.returncode == 0, r.stderr
    assert (dest / REL / "notes.txt").exists()  # whole folder
    assert (dest / REL / "001_20150101_20200101" / "nse_3d.nc").exists()
    assert not list((dest / REL).glob("*.attempt-*"))


def test_cli_background_when_applied_from_queue(tree):
    _, _, dest = tree
    r = _cli("transfer", "--path", REL, "--chunk", "0", "--min-free", "0", env={"OCEANICU_APPLYING_QUEUE": "1"})
    assert r.returncode == 0, r.stderr
    assert "started in the background" in r.stdout
    log = Path(r.stdout.split(" log ")[1].split(" (copied")[0])
    for _ in range(100):
        if log.exists() and "sent" in log.read_text():
            break
        import time
        time.sleep(0.1)
    assert (dest / REL / "000_20100101_20150101" / "nse_3d.nc").exists()


def test_cli_disk_space(tree):
    r = _cli("disk-space")
    assert r.returncode == 0, r.stderr
    assert "Filesystem" in r.stdout


def test_args_dict_to_cli_repeats_list_flags():
    assert gc._args_dict_to_cli({"path": "a/b", "chunk": ["0", "5"], "size_only": True, "dest": None}) == [
        "--path=a/b", "--chunk=0", "--chunk=5", "--size-only"]


def test_queue_result_reads_applied_files(tmp_path):
    d = tmp_path / "hpc_commands"
    d.mkdir()
    (d / "applied-queue_kb-20261221T083504Z.yaml").write_text(yaml.safe_dump({"commands": [
        {"id": "cmd-1", "action": "disk-space", "args": {}, "status": "applied",
         "applied_at": "2026-12-21T08:30:08+00:00", "note": "Filesystem Size\n/work 1P"},
        {"id": "cmd-2", "action": "add", "args": {"experiment_id": "NSe/x"}, "status": "failed",
         "applied_at": "2026-12-21T08:30:09+00:00", "note": "boom"},
    ]}))
    r = _cli("queue-result", "--remote", str(d))
    assert r.returncode == 0, r.stderr
    assert "cmd-2" in r.stdout and "failed" in r.stdout and "/work 1P" in r.stdout
    r = _cli("queue-result", "--remote", str(d), "--action", "disk-space")
    assert "cmd-2" not in r.stdout


def test_queue_result_is_not_queueable(tmp_path):
    q = tmp_path / "queue_kb.yaml"
    r = _cli("--queue", str(q), "queue-result")
    assert r.returncode == 1 and "nothing to queue" in r.stderr


def test_same_second_add_then_pause_applies_add_first(tmp_path, monkeypatch):
    """_queue_command prepends: the file lists pause above add, both in one second.
    The add must still be applied first, so the pause finds the experiment."""
    base = tmp_path / "experiments"
    (base / "NSe/t/x").mkdir(parents=True)
    (base / "NSe/t/x" / "s.py").write_text("")
    (base / "NSe/t/x" / "c.yaml").write_text("runtime: {calendar: standard}\n")
    monkeypatch.setenv("OCEANICU_EXPERIMENT_ROOT_BASE", str(base))
    db = tmp_path / "reg.sqlite"
    qdir = tmp_path / "q"
    qdir.mkdir()
    queue = qdir / "queue_kb.yaml"
    env = {"OCEANICU_EXPERIMENT_ROOT_BASE": str(base), "OCEANICU_DB_BACKUP_EVERY_N_WRITES": "0"}
    r = _cli("--queue", str(queue), "add", "--experiment-id", "NSe/t/x", "--experiment-root", "NSe/t/x",
             "--script", "s.py", "--config", "c.yaml", "--initial-date", "2010-01-01",
             "--stop-date", "2011-01-01", env=env)
    assert r.returncode == 0, r.stderr
    r = _cli("--queue", str(queue), "pause", "--experiment-id", "NSe/t/x", env=env)
    assert r.returncode == 0, r.stderr
    data = yaml.safe_load(queue.read_text())
    assert [c["action"] for c in data["commands"]] == ["pause", "add"]
    for c in data["commands"]:
        c["queued_at"] = "2026-12-21T07:56:08+00:00"
    queue.write_text(yaml.safe_dump(data, sort_keys=False))
    r = subprocess.run([sys.executable, str(HERE / "get_commands_and_update_registry.py"),
                        "--queue-dir", str(qdir), "--db", str(db)],
                       capture_output=True, text=True, env={**os.environ, **env})
    assert r.returncode == 0, r.stderr + r.stdout
    statuses = {c["action"]: c["status"] for c in yaml.safe_load(queue.read_text())["commands"]}
    assert statuses == {"add": "applied", "pause": "applied"}, r.stderr + r.stdout


# ----------------------------------------------------------------------
# Ledger of synced files and --remove-synced
# ----------------------------------------------------------------------

def test_ledger_written_after_transfer(tree):
    base, root, dest = tree
    (base / "transfer_requests").mkdir()
    tr.write_request(REL, root, root / "000_20100101_20150101", 0)
    assert tr.process_requests(min_free_gb=0) == 0
    rows = tr.read_ledger(REL, base)
    assert f"{REL}/000_20100101_20150101/nse_3d.nc" in rows
    assert f"{REL}/gotm.yaml" in rows
    assert not any(".ices_daily_compression_tmp" in p for p in rows)
    assert not any("001_" in p for p in rows)
    assert (dest / tr.REMOTE_LOGS_DIRNAME / "synced" / tr.ledger_path(REL, base).name).exists()
    summary = {r[0]: r for r in tr.synced_summary(REL, base)}
    assert summary["000_20100101_20150101"][1] == 3 and summary["000_20100101_20150101"][3] == 3


@pytest.fixture
def registered(tree, tmp_path, monkeypatch):
    """Chunks 0 and 1 done, chunk 2 running; everything synced."""
    import experiment_tracking as rt
    base, root, dest = tree
    (root / "s.py").write_text("")
    (root / "c.yaml").write_text("runtime: {calendar: standard}\n")
    run2 = root / "002_20200101_20250101"
    run2.mkdir()
    (run2 / "nse_3d.nc").write_bytes(b"w" * 100)
    db = tmp_path / "reg.sqlite"
    monkeypatch.setenv("OCEANICU_EXPERIMENT_DB", str(db))
    monkeypatch.setenv("OCEANICU_DB_BACKUP_EVERY_N_WRITES", "0")
    r = _cli("add", "--experiment-id", REL, "--experiment-root", REL, "--script", "s.py", "--config", "c.yaml",
             "--initial-date", "2010-01-01", "--stop-date", "2030-01-01", "--chunk-multiplier", "5")
    assert r.returncode == 0, r.stderr
    with rt.connect(str(db)) as conn:
        for i, name in enumerate(["000_20100101_20150101", "001_20150101_20200101", "002_20200101_20250101"]):
            rt.start_chunk(conn, experiment_id=REL, chunk_index=i, start=name[4:12], stop=name[13:21],
                           chunk_dir=str(root / name), load_restart=None, save_restart=str(root / name / "r.nc"))
            if i < 2:
                rt.finish_chunk(conn, experiment_id=REL, chunk_index=i, exit_code=0)
    assert tr.transfer_experiment(REL, whole=True, min_free_gb=0, base=base) == 0
    return base, root, dest


def test_list_synced_cli(registered):
    r = _cli("transfer", "--list-synced", "--experiment-id", REL)
    assert r.returncode == 0, r.stderr
    assert "000_20100101_20150101" in r.stdout and "total" in r.stdout


def test_remove_synced_dry_run_then_yes(registered):
    base, root, dest = registered
    c0, c1, c2 = (root / n for n in ("000_20100101_20150101", "001_20150101_20200101", "002_20200101_20250101"))
    (c0 / "nse_3d.nc").write_bytes(b"y" * 1000)            # changed since the sync (same size, new mtime)
    os.utime(c0 / "nse_3d.nc", (1, 1))
    (dest / REL / "001_20150101_20200101" / "slurm-1.out").unlink()  # gone at the destination

    r = _cli("transfer", "--remove-synced", "--experiment-id", REL)
    assert r.returncode == 0, r.stderr
    assert "would remove" in r.stdout
    assert (c0 / "restart_x_20150101.nc").exists()  # nothing removed without --yes

    r = _cli("transfer", "--remove-synced", "--experiment-id", REL, "--yes")
    assert r.returncode == 0, r.stderr
    assert not (c0 / "restart_x_20150101.nc").exists()
    assert not (c0 / "slurm-1.out").exists()
    assert (c0 / "nse_3d.nc").exists()                      # changed since the sync
    assert (c0 / tr.REMOVED_MARKER).exists()
    assert not (c1 / "nse_3d.nc").exists()
    assert (c1 / "restart_x_20200101.nc").exists()          # newest done chunk's restart
    assert (c1 / "slurm-1.out").exists()                    # not identical at the destination
    assert (c2 / "nse_3d.nc").exists()                      # running chunk
    for name in ("gotm.yaml", "generated_nse_cmip6.py", "s.py", "notes.txt"):
        assert (root / name).exists(), name                 # experiment files
    assert (dest / REL / "000_20100101_20150101" / "restart_x_20150101.nc").exists()


def test_remove_synced_needs_experiment_id(registered):
    r = _cli("transfer", "--remove-synced", "--path", REL)
    assert r.returncode == 1 and "needs --experiment-id" in r.stderr


# ----------------------------------------------------------------------
# Never overwrite silently (Ricardo, 2026-12-21)
# ----------------------------------------------------------------------

def _foreign_copy(dest, name="000_20100101_20150101"):
    d = dest / REL / name
    d.mkdir(parents=True)
    (d / "nse_3d.nc").write_bytes(b"OLD" * 10)   # an earlier version, not from this transfer
    (d / "only_old.nc").write_text("old")
    os.utime(d / "nse_3d.nc", (1, 1))
    return d


def test_chunk_with_foreign_files_is_refused(tree):
    base, root, dest = tree
    d = _foreign_copy(dest)
    rc = tr.transfer_experiment(REL, chunks=["0", "1"], min_free_gb=0, base=base)
    assert rc == 2
    assert (d / "nse_3d.nc").read_bytes() == b"OLD" * 10          # untouched
    assert (dest / REL / "001_20150101_20200101" / "nse_3d.nc").exists()  # the other chunk went
    rows = tr.read_ledger(REL, base)
    assert not any("000_" in p for p in rows)


def test_request_with_foreign_chunk_stays_pending(tree):
    base, root, dest = tree
    _foreign_copy(dest)
    (base / "transfer_requests").mkdir()
    req = tr.write_request(REL, root, root / "000_20100101_20150101", 0)
    assert req is not None
    assert tr.process_requests(min_free_gb=0) == 1
    assert req.exists()


def test_overwrite_keeps_replaced_files(tree):
    base, root, dest = tree
    d = _foreign_copy(dest)
    rc = tr.transfer_experiment(REL, chunks=["0"], min_free_gb=0, base=base, overwrite=True)
    assert rc == 0
    assert (d / "nse_3d.nc").stat().st_size == 1000
    kept = list((dest / tr.REPLACED_DIRNAME).glob(f"*/{REL}/000_20100101_20150101/nse_3d.nc"))
    assert len(kept) == 1 and kept[0].read_bytes() == b"OLD" * 10
    assert (d / "only_old.nc").exists()                            # never --delete


def test_own_earlier_transfer_is_not_foreign(tree):
    """A rerun of a chunk this tool sent before replaces it without --overwrite,
    and the old file is kept in _replaced/."""
    base, root, dest = tree
    assert tr.transfer_experiment(REL, chunks=["0"], min_free_gb=0, base=base) == 0
    f = root / "000_20100101_20150101" / "nse_3d.nc"
    f.write_bytes(b"z" * 1000)
    os.utime(f, (2_000_000_000, 2_000_000_000))
    assert tr.transfer_experiment(REL, chunks=["0"], min_free_gb=0, base=base) == 0
    assert (dest / REL / "000_20100101_20150101" / "nse_3d.nc").read_bytes() == b"z" * 1000
    assert list((dest / tr.REPLACED_DIRNAME).glob(f"*/{REL}/000_20100101_20150101/nse_3d.nc"))


def test_identical_existing_copy_is_not_foreign(tree):
    base, root, dest = tree
    src = root / "000_20100101_20150101"
    (dest / REL).mkdir(parents=True)
    subprocess.run(["rsync", "-a", "--exclude", ".ices_daily_compression_tmp/", f"{src}/",
                    f"{dest / REL / src.name}/"], check=True)
    assert tr.transfer_experiment(REL, chunks=["0"], min_free_gb=0, base=base) == 0


def test_cli_overwrite_flag(tree):
    base, root, dest = tree
    _foreign_copy(dest)
    r = _cli("transfer", "--path", REL, "--chunk", "0", "--min-free", "0")
    assert r.returncode == 1 and "--overwrite" in r.stdout  # the only chunk asked for was refused
    r = _cli("transfer", "--path", REL, "--chunk", "0", "--min-free", "0", "--overwrite")
    assert r.returncode == 0, r.stderr


def test_two_queued_transfers_run_one_after_another(tree):
    """The second detached transfer waits for the first one's lock instead of failing."""
    import time
    base, _, dest = tree
    env = {"OCEANICU_APPLYING_QUEUE": "1"}
    with tr.transfer_lock(base):  # a transfer (e.g. the cron) is busy
        r1 = _cli("transfer", "--path", REL, "--chunk", "0", "--min-free", "0", env=env)
        r2 = _cli("transfer", "--path", REL, "--chunk", "1", "--min-free", "0", env=env)
        assert r1.returncode == 0 and r2.returncode == 0, r1.stderr + r2.stderr
        time.sleep(0.5)
        assert not (dest / REL / "000_20100101_20150101").exists()
    for _ in range(100):
        if (dest / REL / "000_20100101_20150101" / "nse_3d.nc").exists() and \
                (dest / REL / "001_20150101_20200101" / "nse_3d.nc").exists():
            break
        time.sleep(0.1)
    assert (dest / REL / "000_20100101_20150101" / "nse_3d.nc").exists()
    assert (dest / REL / "001_20150101_20200101" / "nse_3d.nc").exists()

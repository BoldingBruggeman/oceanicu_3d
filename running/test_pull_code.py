"""pull-code also pulls the ocean-post checkout behind the installed ocean_post package.

Run with:  python3 -m pytest test_pull_code.py -v
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import oceanicu_experiments as oe  # noqa: E402


def _git(*a, cwd):
    subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True,
                   env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@t", "PATH": "/usr/bin:/bin", "HOME": str(cwd)})


@pytest.fixture
def ocean_post(tmp_path):
    """A bare 'origin' with branch claude one commit ahead of a clone of it."""
    origin, clone = tmp_path / "origin.git", tmp_path / "ocean-post"
    seed = tmp_path / "seed"
    seed.mkdir()
    _git("init", "-q", "-b", "claude", cwd=seed)
    (seed / "a.txt").write_text("1")
    _git("add", "a.txt", cwd=seed); _git("commit", "-qm", "one", cwd=seed)
    _git("clone", "-q", "--bare", str(seed), str(origin), cwd=tmp_path)
    _git("clone", "-q", "-b", "claude", str(origin), str(clone), cwd=tmp_path)
    (seed / "a.txt").write_text("2")
    _git("commit", "-qam", "two", cwd=seed); _git("push", "-q", str(origin), "claude", cwd=seed)
    return clone


def test_pulls_ocean_post_on_claude(ocean_post, monkeypatch, capsys):
    monkeypatch.setattr(oe, "_ocean_post_checkout", lambda *a: (ocean_post, ""))
    assert oe._pull_ocean_post() == 0
    assert (ocean_post / "a.txt").read_text() == "2"
    assert f"ocean-post ({ocean_post})" in capsys.readouterr().out


def test_other_branch_is_left_alone(ocean_post, monkeypatch, capsys):
    _git("switch", "-qc", "mbw-rename", cwd=ocean_post)
    monkeypatch.setattr(oe, "_ocean_post_checkout", lambda *a: (ocean_post, ""))
    assert oe._pull_ocean_post() == 0
    assert (ocean_post / "a.txt").read_text() == "1"
    assert "on branch 'mbw-rename', not claude" in capsys.readouterr().out


def test_no_checkout_found_is_reported_not_failed(monkeypatch, capsys):
    monkeypatch.setattr(oe, "_ocean_post_checkout", lambda *a: (None, "ocean_post is not importable"))
    assert oe._pull_ocean_post() == 0
    assert "ocean-post: not pulled -- ocean_post is not importable" in capsys.readouterr().out


def test_finds_editable_checkout(tmp_path, monkeypatch):
    (tmp_path / "op" / ".git").mkdir(parents=True)
    (tmp_path / "op" / "lib").mkdir()

    class R:
        returncode, stdout = 0, f"{tmp_path / 'op' / 'lib'}\n"
    monkeypatch.setattr(oe, "OCEAN_POST_DIR_FILE", tmp_path / "none.local")
    monkeypatch.delenv("OCEANICU_OCEAN_POST_DIR", raising=False)
    monkeypatch.setattr(oe.subprocess, "run", lambda *a, **k: R())
    assert oe._ocean_post_checkout() == (tmp_path / "op", "")


def test_explicit_dir_is_saved_and_reused(tmp_path, monkeypatch):
    (tmp_path / "op" / ".git").mkdir(parents=True)
    (tmp_path / "op" / "lib").mkdir()
    saved = tmp_path / "ocean_post_dir.local"
    monkeypatch.setattr(oe, "OCEAN_POST_DIR_FILE", saved)
    assert oe._ocean_post_checkout(str(tmp_path / "op" / "lib")) == (tmp_path / "op", "")
    assert saved.read_text().strip() == str(tmp_path / "op")

    def no_probe(*a, **k):
        raise AssertionError("must not probe when a path is saved")
    monkeypatch.setattr(oe.subprocess, "run", no_probe)
    assert oe._ocean_post_checkout() == (tmp_path / "op", "")


def test_no_conda_on_path_is_named(tmp_path, monkeypatch):
    monkeypatch.setattr(oe, "OCEAN_POST_DIR_FILE", tmp_path / "none.local")
    monkeypatch.delenv("OCEANICU_OCEAN_POST_DIR", raising=False)

    def run(cmd, **k):
        if cmd[0] == "conda":
            raise FileNotFoundError(cmd[0])

        class R:
            returncode, stdout = 1, ""
        return R()
    monkeypatch.setattr(oe.subprocess, "run", run)
    root, why = oe._ocean_post_checkout()
    assert root is None and "conda not found on PATH" in why and "--ocean-post-dir" in why


def test_local_commit_fails_instead_of_merging(ocean_post, monkeypatch, capsys):
    (ocean_post / "b.txt").write_text("local")
    _git("add", "b.txt", cwd=ocean_post); _git("commit", "-qm", "local", cwd=ocean_post)
    monkeypatch.setattr(oe, "_ocean_post_checkout", lambda *a: (ocean_post, ""))
    assert oe._pull_ocean_post() == 1
    assert (ocean_post / "a.txt").read_text() == "1"
    assert "ocean-post git pull" in capsys.readouterr().err

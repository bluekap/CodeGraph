import subprocess
from pathlib import Path

import pytest

from codegraph.analyzer.cache_manager import CacheManager

DATA = {"nodes": [], "edges": [], "metrics": {}}


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "user.name", "Test User")
    git(root, "config", "user.email", "test@example.com")
    git(root, "config", "commit.gpgsign", "false")
    (root / "app.py").write_text("print('v1')\n", encoding="utf-8")
    git(root, "add", "app.py")
    git(root, "commit", "-q", "-m", "init")
    return root


def saved(repo: Path, **kwargs) -> CacheManager:
    mgr = CacheManager(str(repo), **kwargs)
    mgr.save_cache(DATA)
    return mgr


def test_valid_after_save_on_clean_tree(repo):
    mgr = saved(repo)
    assert mgr.is_cache_valid()
    assert mgr.load_cache() == DATA
    # A fresh manager (new process) sees the same thing.
    assert CacheManager(str(repo)).is_cache_valid()


def test_invalid_after_modifying_tracked_file(repo):
    mgr = saved(repo)
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    assert not mgr.is_cache_valid()
    assert mgr.load_cache() is None


def test_invalid_after_modifying_already_modified_file(repo):
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    mgr = saved(repo)
    assert mgr.is_cache_valid()
    # Same file, still "M" in git status, but different content.
    (repo / "app.py").write_text("print('v3')\n", encoding="utf-8")
    assert not mgr.is_cache_valid()


def test_invalid_after_modifying_staged_file_again(repo):
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    git(repo, "add", "app.py")
    mgr = saved(repo)
    assert mgr.is_cache_valid()
    (repo / "app.py").write_text("print('v3')\n", encoding="utf-8")
    git(repo, "add", "app.py")
    assert not mgr.is_cache_valid()


def test_invalid_after_changing_untracked_file_content(repo):
    (repo / "new_module.py").write_text("A = 1\n", encoding="utf-8")
    mgr = saved(repo)
    assert mgr.is_cache_valid()
    (repo / "new_module.py").write_text("A = 2\n", encoding="utf-8")
    assert not mgr.is_cache_valid()


def test_invalid_after_adding_untracked_file_in_new_dir(repo):
    mgr = saved(repo)
    (repo / "pkg").mkdir()
    (repo / "pkg" / "mod.py").write_text("B = 1\n", encoding="utf-8")
    assert not mgr.is_cache_valid()


def test_default_output_dir_inside_repo_does_not_invalidate(repo):
    mgr = saved(repo)
    assert mgr.agents_dir == repo / ".agents" / "codegraph"
    assert mgr.cache_file.exists()
    # Writing more artifacts into the output dir must not invalidate the cache.
    (mgr.agents_dir / "overview.md").write_text("# Overview\n", encoding="utf-8")
    assert mgr.is_cache_valid()
    # Saving again (cache.json now exists and is untracked) stays valid too.
    mgr.save_cache(DATA)
    assert mgr.is_cache_valid()


def test_custom_output_dir_inside_repo_does_not_invalidate(repo):
    out = repo / "docs" / "codegraph out"
    mgr = saved(repo, output_dir=str(out))
    assert mgr.is_cache_valid()
    (out / "architecture.md").write_text("# Arch\n", encoding="utf-8")
    assert mgr.is_cache_valid()
    # Other untracked files next to the output dir are still tracked by the fingerprint.
    (repo / "docs" / "other.md").write_text("x\n", encoding="utf-8")
    assert not mgr.is_cache_valid()


def test_output_dir_outside_repo(repo, tmp_path):
    mgr = saved(repo, output_dir=str(tmp_path / "elsewhere"))
    assert mgr.is_cache_valid()
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    assert not mgr.is_cache_valid()


def test_invalid_after_new_commit(repo):
    mgr = saved(repo)
    (repo / "other.py").write_text("C = 1\n", encoding="utf-8")
    git(repo, "add", "other.py")
    git(repo, "commit", "-q", "-m", "second")
    assert not mgr.is_cache_valid()


def test_touch_without_content_change_stays_valid(repo):
    mgr = saved(repo)
    (repo / "app.py").write_text("print('v1')\n", encoding="utf-8")
    assert mgr.is_cache_valid()


def test_repo_without_commits_does_not_crash(tmp_path):
    root = tmp_path / "empty"
    root.mkdir()
    git(root, "init", "-q")
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    mgr = saved(root)
    assert mgr.get_current_commit_hash() is None
    assert mgr.get_working_tree_fingerprint() is not None
    assert not mgr.is_cache_valid()


def test_non_git_directory(tmp_path):
    root = tmp_path / "plain"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    mgr = saved(root)
    assert mgr.get_current_commit_hash() is None
    assert mgr.get_working_tree_fingerprint() is None
    assert not mgr.is_cache_valid()
    assert mgr.load_cache() is None

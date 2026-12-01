import os
import json
import subprocess
import hashlib
import stat
from pathlib import Path
from typing import Dict, List, Optional

# Untracked files larger than this are fingerprinted by size+mtime instead of content.
MAX_UNTRACKED_HASH_BYTES = 5 * 1024 * 1024


class CacheManager:
    """Manages the .agents cache and artifact storage"""
    CACHE_SCHEMA_VERSION = "3"
    
    def __init__(self, repo_path: str, output_dir: Optional[str] = None):
        self.repo_path = Path(repo_path)
        self.agents_dir = Path(output_dir) if output_dir else self.repo_path / ".agents" / "codegraph"
        self.cache_file = self.agents_dir / "cache.json"
        
        # Create directory if it doesn't exist
        os.makedirs(self.agents_dir, exist_ok=True)
        
    def get_current_commit_hash(self) -> Optional[str]:
        """Get the current git commit hash of the repository"""
        try:
            result = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=self.repo_path,
                capture_output=True,
                text=True,
                check=True
            )
            return result.stdout.strip()
        except (subprocess.CalledProcessError, FileNotFoundError):
            return None

    def _output_dir_exclude_pathspecs(self) -> List[str]:
        """Pathspecs excluding the cache's own output dir when it lives inside the repo.

        Without this, writing cache.json (and the artifacts) would itself change the
        working tree fingerprint and immediately invalidate the cache.
        """
        try:
            rel = self.agents_dir.resolve().relative_to(self.repo_path.resolve())
        except (ValueError, OSError):
            return []  # output dir is outside the repo; nothing to exclude
        rel_posix = rel.as_posix()
        if rel_posix in ("", "."):
            return []  # output dir is the repo root itself; cannot exclude everything
        return [f":(exclude,literal){rel_posix}"]

    def _run_git(self, args: List[str]) -> bytes:
        """Run a git command in the repo and return raw stdout (raises on failure)."""
        result = subprocess.run(
            ["git", *args],
            cwd=self.repo_path,
            capture_output=True,
            check=True,
        )
        return result.stdout

    @staticmethod
    def _hash_untracked_file(path: Path) -> bytes:
        """Return a content digest for an untracked file (size+mtime for huge/unreadable)."""
        try:
            st = os.lstat(path)
        except OSError:
            return b"missing"
        if stat.S_ISLNK(st.st_mode):
            try:
                return b"link:" + os.fsencode(os.readlink(path))
            except OSError:
                return b"link-unreadable"
        if not stat.S_ISREG(st.st_mode):
            return b"special"
        if st.st_size > MAX_UNTRACKED_HASH_BYTES:
            return f"meta:{st.st_size}:{st.st_mtime_ns}".encode()
        try:
            h = hashlib.sha256()
            with open(path, "rb") as f:
                for chunk in iter(lambda: f.read(1024 * 1024), b""):
                    h.update(chunk)
            return b"sha256:" + h.hexdigest().encode()
        except OSError:
            return f"meta:{st.st_size}:{st.st_mtime_ns}".encode()

    def get_working_tree_fingerprint(self) -> Optional[str]:
        """Fingerprint uncommitted changes so cache can be invalidated before commit.

        Covers the content of staged/unstaged changes to tracked files and the content
        of untracked (non-ignored) files, not just which files are dirty. The cache's
        own output directory is excluded when it lives inside the repository.
        """
        pathspec = ["--", ".", *self._output_dir_exclude_pathspecs()]
        diff_opts = ["--binary", "--no-color", "--no-ext-diff", "--no-textconv"]
        h = hashlib.sha256()

        def section(name: str, payload: bytes) -> None:
            # Length-prefix each section so boundaries are unambiguous.
            h.update(name.encode() + b"\0" + str(len(payload)).encode() + b"\0")
            h.update(payload)

        try:
            section("status", self._run_git(
                ["status", "--porcelain=v1", "-z", "--untracked-files=all", *pathspec]
            ))

            has_head = subprocess.run(
                ["git", "rev-parse", "--verify", "--quiet", "HEAD"],
                cwd=self.repo_path,
                capture_output=True,
            ).returncode == 0
            if has_head:
                section("diff-head", self._run_git(["diff", "HEAD", *diff_opts, *pathspec]))
            else:
                # Unborn branch: hash staged and unstaged changes separately.
                section("diff-cached", self._run_git(["diff", "--cached", *diff_opts, *pathspec]))
                section("diff-worktree", self._run_git(["diff", *diff_opts, *pathspec]))

            untracked = self._run_git(
                ["ls-files", "--others", "--exclude-standard", "-z", *pathspec]
            )
            for raw in sorted(p for p in untracked.split(b"\0") if p):
                file_path = self.repo_path / os.fsdecode(raw)
                section("untracked", raw + b"\0" + self._hash_untracked_file(file_path))

            return h.hexdigest()
        except (subprocess.CalledProcessError, FileNotFoundError, OSError):
            return None
            
    def is_cache_valid(self) -> bool:
        """Check if cache matches commit, worktree state, and schema version."""
        if not self.cache_file.exists():
            return False
            
        current_hash = self.get_current_commit_hash()
        current_tree = self.get_working_tree_fingerprint()
        if not current_hash:
            return False
            
        try:
            with open(self.cache_file, "r") as f:
                data = json.load(f)
                return (
                    data.get("schema_version") == self.CACHE_SCHEMA_VERSION
                    and data.get("commit_hash") == current_hash
                    and data.get("working_tree_fingerprint") == current_tree
                )
        except (json.JSONDecodeError, IOError):
            return False
            
    def load_cache(self) -> Optional[Dict]:
        """Load the analysis data from cache"""
        if not self.is_cache_valid():
            return None
            
        try:
            with open(self.cache_file, "r") as f:
                return json.load(f).get("data")
        except (json.JSONDecodeError, IOError):
            return None
            
    def save_cache(self, data: Dict):
        """Save analysis data to cache with the current commit hash"""
        current_hash = self.get_current_commit_hash()
        current_tree = self.get_working_tree_fingerprint()
        
        cache_data = {
            "schema_version": self.CACHE_SCHEMA_VERSION,
            "commit_hash": current_hash,
            "working_tree_fingerprint": current_tree,
            "data": data
        }
        
        try:
            with open(self.cache_file, "w") as f:
                json.dump(cache_data, f, indent=2)
        except IOError as e:
            print(f"Error saving cache: {e}")

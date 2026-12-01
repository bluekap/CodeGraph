"""
Git repository handler for cloning and analyzing repositories
"""
import os
import re
import tempfile
import shutil
import stat
from fnmatch import fnmatchcase
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Iterable, List, Optional, Sequence, Tuple
from git import Repo, GitCommandError

from codegraph.analyzer.dependency_parser import DependencyParser

DEFAULT_SOURCE_SUFFIXES = frozenset(DependencyParser.SOURCE_SUFFIXES)

# Directory names (whole path segments) never descended into.
EXCLUDED_DIR_NAMES = frozenset({
    '__pycache__', '.git', '.hg', '.svn', 'venv', 'env', '.venv', '.env',
    'node_modules', 'bower_components', 'build', 'dist', '.pytest_cache',
    '.tox', '.nox', '.mypy_cache', '.ruff_cache', '.eggs', 'site-packages',
    '.next', '.nuxt', '.svelte-kit', '.turbo', '.cache', 'coverage', '.agents',
})
EXCLUDED_DIR_SUFFIXES = ('.egg-info',)

# Directory names treated as test directories (only when tests are excluded).
TEST_DIR_NAMES = frozenset({'tests', 'test', '__tests__'})

_TEST_FILE_RE = re.compile(
    r"""^(
        test_.+\.py              # test_foo.py
      | .+_test\.py              # foo_test.py
      | conftest\.py
      | .+\.test\.[cm]?[jt]sx?   # foo.test.js / .ts / .jsx / .tsx / .mjs ...
      | .+\.spec\.[^.]+          # foo.spec.*
    )$""",
    re.VERBOSE,
)

_GENERATED_SEGMENTS = frozenset({'generated', '__generated__', 'vendor', 'third_party'})


def is_excluded_dir(name: str) -> bool:
    """Whether a single directory name should be skipped during discovery."""
    return name in EXCLUDED_DIR_NAMES or name.endswith(EXCLUDED_DIR_SUFFIXES)


def is_test_file(filename: str) -> bool:
    """Whether a file *name* (not path) looks like a test file."""
    return bool(_TEST_FILE_RE.match(filename))


def is_generated_file(rel_path: str) -> bool:
    """Heuristic for generated/vendored files; used only to de-prioritise under a cap."""
    parts = rel_path.split("/")
    name = parts[-1]
    if any(part in _GENERATED_SEGMENTS for part in parts[:-1]):
        return True
    return (
        ".min." in name
        or ".generated." in name
        or name.endswith(("_pb2.py", "_pb2_grpc.py", ".d.ts"))
    )


@lru_cache(maxsize=256)
def _glob_to_regex(pattern: str) -> "re.Pattern[str]":
    """Translate a glob with ``**`` support into an anchored regex over POSIX paths."""
    out = []
    i, n = 0, len(pattern)
    while i < n:
        c = pattern[i]
        if c == "*":
            if pattern.startswith("**", i):
                i += 2
                if i < n and pattern[i] == "/":
                    i += 1
                    out.append("(?:.*/)?")  # zero or more directories
                else:
                    out.append(".*")
                continue
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "[":
            j = pattern.find("]", i + 2 if pattern[i + 1:i + 2] in ("!", "]") else i + 1)
            if j == -1:
                out.append(re.escape(c))
            else:
                body = pattern[i + 1:j]
                if body.startswith("!"):
                    body = "^" + body[1:]
                out.append("[" + body.replace("\\", "\\\\").replace("[", "\\[") + "]")
                i = j
        else:
            out.append(re.escape(c))
        i += 1
    return re.compile("".join(out) + r"\Z")


def path_matches_glob(rel_path: str, pattern: str) -> bool:
    """
    Match a repo-relative POSIX path against a glob.

    - ``*``/``?``/``[...]`` never cross ``/``; ``**`` matches any number of
      directories (so ``src/**/*`` matches ``src/a.py`` and ``src/x/y/z.py``).
    - A pattern without ``/`` (e.g. ``*.tsx`` or ``generated``) matches any
      single path segment, like ``.gitignore``.
    - A pattern with ``/`` is anchored at the repo root and also matches when
      it names a parent directory (``src/ui`` or ``src/ui/`` covers
      ``src/ui/app.tsx``).
    """
    pattern = pattern.strip().replace("\\", "/")
    while pattern.startswith("./"):
        pattern = pattern[2:]
    pattern = pattern.lstrip("/")
    if not pattern:
        return False
    if pattern.endswith("/"):
        pattern = pattern.rstrip("/") + "/**"
    rel_path = rel_path.replace("\\", "/")
    parts = rel_path.split("/")

    if "/" not in pattern and "**" not in pattern:
        return any(fnmatchcase(part, pattern) for part in parts)

    regex = _glob_to_regex(pattern)
    if regex.match(rel_path):
        return True
    # Pattern naming a directory covers everything below it.
    for idx in range(1, len(parts)):
        if regex.match("/".join(parts[:idx])):
            return True
    return False


class GitHandler:
    """Handle Git repository operations"""
    
    def __init__(self):
        self.temp_dir: Optional[Path] = None
        self.repo: Optional[Repo] = None
        self.total_files_discovered: int = 0
    
    def clone_repository(self, repo_url: str) -> Path:
        """
        Clone a GitHub repository to a temporary directory
        
        Args:
            repo_url: GitHub repository URL
            
        Returns:
            Path to cloned repository
            
        Raises:
            ValueError: If repo_url is invalid
            GitCommandError: If cloning fails
        """
        # Create temporary directory
        self.temp_dir = Path(tempfile.mkdtemp(prefix="codegraph_"))
        
        try:
            # Clone the repository
            print(f"Cloning {repo_url}...")
            self.repo = Repo.clone_from(repo_url, self.temp_dir, depth=1)
            print(f"Repository cloned to {self.temp_dir}")
            return self.temp_dir
        except GitCommandError as e:
            self.cleanup()
            raise ValueError(f"Failed to clone repository: {str(e)}")
    
    def get_source_files(
        self,
        max_files: Optional[int] = None,
        include_tests: bool = False,
        pattern: str = "*",
        include: Optional[Sequence[str]] = None,
        exclude: Optional[Sequence[str]] = None,
        suffixes: Optional[Iterable[str]] = DEFAULT_SOURCE_SUFFIXES,
    ) -> List[Path]:
        """
        Discover source files in the repository.

        All eligible files are collected first, then (if ``max_files`` caps the
        result) prioritised deterministically: non-generated files first, then
        shallower paths, then alphabetical by repo-relative POSIX path. The
        returned list is sorted by repo-relative path.

        After the call, ``self.total_files_discovered`` holds the number of
        eligible files before the cap was applied.

        Args:
            max_files: Maximum number of files to return (None or <= 0 = unlimited)
            include_tests: Whether to include test files/directories
            pattern: Legacy glob every file must match (default ``*`` = all)
            include: Globs; when given, a file must match at least one
            exclude: Globs; a file matching any of them is dropped
            suffixes: Allowed file suffixes (None = any suffix)

        Returns:
            List of source file paths
        """
        if not self.temp_dir:
            raise ValueError("No repository cloned")

        root = Path(self.temp_dir)
        allowed_suffixes = {sfx.lower() for sfx in suffixes} if suffixes is not None else None
        include = [p for p in (include or []) if p]
        exclude = [p for p in (exclude or []) if p]

        eligible: List[Tuple[Path, str]] = []
        for dirpath, dirnames, filenames in os.walk(root):
            # Prune excluded directories in place (segment match, not substring).
            dirnames[:] = sorted(
                d for d in dirnames
                if not is_excluded_dir(d) and (include_tests or d not in TEST_DIR_NAMES)
            )
            rel_dir = Path(dirpath).relative_to(root).as_posix()
            for filename in sorted(filenames):
                rel_path = filename if rel_dir == "." else f"{rel_dir}/{filename}"
                if allowed_suffixes is not None and PurePosixPath(filename).suffix.lower() not in allowed_suffixes:
                    continue
                if not include_tests and is_test_file(filename):
                    continue
                if pattern and pattern not in ("*", "**", "**/*") and not path_matches_glob(rel_path, pattern):
                    continue
                if include and not any(path_matches_glob(rel_path, inc) for inc in include):
                    continue
                if exclude and any(path_matches_glob(rel_path, exc) for exc in exclude):
                    continue
                full_path = Path(dirpath) / filename
                try:
                    if not full_path.is_file() or full_path.stat().st_size == 0:
                        continue
                except OSError:
                    continue
                eligible.append((full_path, rel_path))

        self.total_files_discovered = len(eligible)

        if max_files is not None and max_files > 0 and len(eligible) > max_files:
            eligible.sort(key=lambda item: (is_generated_file(item[1]), item[1].count("/"), item[1]))
            eligible = eligible[:max_files]

        eligible.sort(key=lambda item: item[1])
        return [full_path for full_path, _ in eligible]

    def get_python_files(self, max_files: Optional[int] = None, include_tests: bool = False, pattern: str = "*.py") -> List[Path]:
        """Backward-compatible alias for older callers."""
        return self.get_source_files(max_files=max_files, include_tests=include_tests, pattern=pattern)
    
    def get_file_content(self, file_path: Path) -> str:
        """
        Read file content safely
        
        Args:
            file_path: Path to file
            
        Returns:
            File content as string
        """
        try:
            return file_path.read_text(encoding='utf-8')
        except UnicodeDecodeError:
            # Try with different encoding
            return file_path.read_text(encoding='latin-1')
        except Exception as e:
            print(f"Error reading {file_path}: {e}")
            return ""
    
    def get_relative_path(self, file_path: Path) -> str:
        """
        Get relative path from repository root
        
        Args:
            file_path: Absolute file path
            
        Returns:
            Relative path string
        """
        if not self.temp_dir:
            return str(file_path)
        
        try:
            return str(file_path.relative_to(self.temp_dir))
        except ValueError:
            return str(file_path)
    
    def get_repo_name(self, repo_url: str) -> str:
        """
        Extract repository name from URL
        
        Args:
            repo_url: GitHub repository URL
            
        Returns:
            Repository name (e.g., 'flask' from 'https://github.com/pallets/flask')
        """
        # Remove .git suffix if present
        url = repo_url.rstrip('.git')
        # Extract last part
        return url.rstrip('/').split('/')[-1]
    
    def cleanup(self):
        """Clean up temporary directory"""
        if self.temp_dir and self.temp_dir.exists():
            def onerror(func, path, exc_info):
                """
                Error handler for ``shutil.rmtree``.

                If the error is due to an access error (read only file)
                it attempts to add write permission and then retries.

                If the error is for another reason it re-raises the error.

                Usage : ``shutil.rmtree(path, onerror=onerror)``
                """
                if not os.access(path, os.W_OK):
                    # Is the error an access error ?
                    os.chmod(path, stat.S_IWUSR)
                    func(path)
                else:
                    raise

            try:
                shutil.rmtree(self.temp_dir, onerror=onerror)
                print(f"Cleaned up {self.temp_dir}")
            except Exception as e:
                print(f"Error cleaning up: {e}")
    
    def __enter__(self):
        """Context manager entry"""
        return self
    
    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit with cleanup"""
        self.cleanup()

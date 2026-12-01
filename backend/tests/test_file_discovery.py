import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from codegraph.__main__ import main, run, split_patterns
from codegraph.analyzer.artifact_generator import ArtifactGenerator
from codegraph.analyzer.git_handler import (
    GitHandler,
    is_test_file,
    path_matches_glob,
)
from codegraph.models.schemas import RepositoryMetrics


def write(root: Path, rel: str, content: str = "x = 1\n") -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


class DiscoveryTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.handler = GitHandler()
        self.handler.temp_dir = self.root

    def tearDown(self):
        self._tmp.cleanup()

    def discover(self, **kwargs):
        files = self.handler.get_source_files(**kwargs)
        return [p.relative_to(self.root).as_posix() for p in files]


class SegmentExclusionTests(DiscoveryTestCase):
    def test_substring_lookalikes_are_kept(self):
        for rel in [
            "environment.py",
            "builder.py",
            "latest_config.py",
            "src/envoy/x.py",
            "src/rebuild/y.py",
            "distance.py",
            "contest.py",
            "testing_utils.py",
            "src/attestation/z.py",
        ]:
            write(self.root, rel)
        self.assertEqual(
            self.discover(),
            sorted([
                "builder.py",
                "contest.py",
                "distance.py",
                "environment.py",
                "latest_config.py",
                "src/attestation/z.py",
                "src/envoy/x.py",
                "src/rebuild/y.py",
                "testing_utils.py",
            ]),
        )

    def test_excluded_directories_are_whole_segments(self):
        for rel in [
            "env/lib.py",
            "venv/lib.py",
            ".venv/lib.py",
            "node_modules/pkg/index.js",
            "build/out.py",
            "dist/bundle.js",
            "src/__pycache__/m.py",
            ".tox/x.py",
            "pkg.egg-info/x.py",
            "keep/me.py",
        ]:
            write(self.root, rel)
        self.assertEqual(self.discover(), ["keep/me.py"])

    def test_repo_root_named_like_excluded_dir_is_not_excluded(self):
        nested_root = self.root / "build" / "env"
        write(nested_root, "app.py")
        self.handler.temp_dir = nested_root
        files = self.handler.get_source_files()
        self.assertEqual([p.name for p in files], ["app.py"])

    def test_test_files_and_dirs_excluded_by_default(self):
        for rel in [
            "tests/helpers.py",
            "test/a.py",
            "web/__tests__/a.js",
            "pkg/test_foo.py",
            "pkg/foo_test.py",
            "web/a.test.tsx",
            "web/b.test.js",
            "web/c.spec.ts",
            "pkg/foo.py",
            "web/a.tsx",
        ]:
            write(self.root, rel)
        self.assertEqual(self.discover(), ["pkg/foo.py", "web/a.tsx"])
        self.assertEqual(len(self.discover(include_tests=True)), 10)

    def test_is_test_file_names(self):
        for name in ["test_a.py", "a_test.py", "a.test.ts", "a.test.jsx", "a.spec.js", "a.spec.tsx"]:
            self.assertTrue(is_test_file(name), name)
        for name in ["latest_config.py", "testing.py", "contest.py", "attest.py", "spec.py", "a.py"]:
            self.assertFalse(is_test_file(name), name)

    def test_only_supported_suffixes_and_non_empty_files(self):
        write(self.root, "README.md", "# hi\n")
        write(self.root, "styles.css", "a{}\n")
        write(self.root, "data.json", "{}\n")
        write(self.root, "empty.py", "")
        write(self.root, "a.py")
        write(self.root, "b.vue")
        write(self.root, "c.mjs")
        self.assertEqual(self.discover(), ["a.py", "b.vue", "c.mjs"])


class OrderingAndTruncationTests(DiscoveryTestCase):
    def setUp(self):
        super().setUp()
        for rel in [
            "z.py",
            "a.py",
            "src/m.py",
            "src/deep/nested/k.py",
            "src/generated/gen.py",
            "web/app.min.js",
        ]:
            write(self.root, rel)

    def test_unlimited_by_default_and_sorted(self):
        result = self.discover()
        self.assertEqual(result, sorted(result))
        self.assertEqual(len(result), 6)
        self.assertEqual(self.handler.total_files_discovered, 6)
        self.assertEqual(self.discover(max_files=0), result)
        self.assertEqual(self.discover(max_files=None), result)

    def test_cap_prefers_shallow_non_generated_and_counts_total(self):
        self.assertEqual(self.discover(max_files=3), ["a.py", "src/m.py", "z.py"])
        self.assertEqual(self.handler.total_files_discovered, 6)
        self.assertEqual(
            self.discover(max_files=4),
            ["a.py", "src/deep/nested/k.py", "src/m.py", "z.py"],
        )

    def test_cap_is_deterministic(self):
        self.assertEqual(self.discover(max_files=2), self.discover(max_files=2))


class GlobTests(DiscoveryTestCase):
    def test_path_matches_glob(self):
        cases = [
            ("src/a.py", "src/**/*", True),
            ("src/x/y/z.py", "src/**/*", True),
            ("srcx/a.py", "src/**/*", False),
            ("lib/src/a.py", "src/**/*", False),
            ("ui/a/b.tsx", "ui/**/*.tsx", True),
            ("ui/b.tsx", "ui/**/*.tsx", True),
            ("ui/b.ts", "ui/**/*.tsx", False),
            ("app.py", "**/*.py", True),
            ("deep/er/app.py", "*.py", True),
            ("src/ui/app.tsx", "src/ui", True),
            ("src/ui/app.tsx", "./src/ui/", True),
            ("src/uix/app.tsx", "src/ui", False),
            ("a/generated/x.py", "generated", True),
            ("src/a.py", "src/*.py", True),
            ("src/b/a.py", "src/*.py", False),
        ]
        for path, pattern, expected in cases:
            self.assertEqual(path_matches_glob(path, pattern), expected, (path, pattern))

    def test_include_and_exclude(self):
        for rel in ["src/a.py", "src/x/y/z.py", "ui/c/d.tsx", "ui/e.ts", "scripts/s.py", "src/legacy/old.py"]:
            write(self.root, rel)
        self.assertEqual(self.discover(include=["src/**/*"]), ["src/a.py", "src/legacy/old.py", "src/x/y/z.py"])
        self.assertEqual(
            self.discover(include=["src/**/*", "ui/**/*.tsx"], exclude=["src/legacy/**"]),
            ["src/a.py", "src/x/y/z.py", "ui/c/d.tsx"],
        )
        self.assertEqual(self.discover(exclude=["*.py"]), ["ui/c/d.tsx", "ui/e.ts"])
        self.assertEqual(self.handler.total_files_discovered, 2)

    def test_split_patterns(self):
        self.assertEqual(split_patterns(["src/**/*, ui/**/*.tsx", "lib"]), ["src/**/*", "ui/**/*.tsx", "lib"])
        self.assertEqual(split_patterns(None), [])


class ContextTruncationTests(unittest.TestCase):
    def test_schema_defaults_load_old_metrics(self):
        old = {"total_files": 1, "total_loc": 2, "avg_complexity": 1.0, "max_complexity": 1.0,
               "languages": {}, "most_connected": []}
        metrics = RepositoryMetrics(**old)
        self.assertFalse(metrics.truncated)
        self.assertIsNone(metrics.total_files_discovered)

    def test_context_mentions_truncation(self):
        with tempfile.TemporaryDirectory() as tmp:
            gen = ArtifactGenerator(tmp)
            metrics = {"total_files": 5, "total_loc": 10, "avg_complexity": 1.0, "languages": {},
                       "most_connected": [], "truncated": True, "files_analyzed": 5,
                       "total_files_discovered": 12}
            gen.generate_context({"nodes": [], "edges": [], "metrics": metrics})
            text = (Path(tmp) / "context.md").read_text()
            self.assertIn("Files analyzed: 5 of 12 (truncated by --max-files)", text)

            metrics["truncated"] = False
            gen.generate_context({"nodes": [], "edges": [], "metrics": metrics})
            self.assertNotIn("truncated", (Path(tmp) / "context.md").read_text())


def git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd, check=True, capture_output=True,
    )


class CliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def quiet_run(self, argv):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return run(argv)

    def make_repo(self) -> Path:
        repo = self.tmp / "repo"
        write(repo, "app.py", "import util\n")
        write(repo, "util.py", "def f():\n    return 1\n")
        write(repo, "pkg/deep.py", "X = 1\n")
        git(repo, "init", "-q")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "init")
        return repo

    def test_missing_repo_exits_non_zero(self):
        self.assertEqual(self.quiet_run(["analyze", str(self.tmp / "nope")]), 1)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                main(["analyze", str(self.tmp / "nope")])
        self.assertEqual(ctx.exception.code, 1)

    def test_analysis_failure_exits_non_zero(self):
        # Not a git repo -> clone fails -> analysis error.
        write(self.tmp, "plain/a.py")
        out = self.tmp / "out"
        self.assertEqual(self.quiet_run(["analyze", str(self.tmp / "plain"), "--output-dir", str(out)]), 1)

    def test_validate_exit_codes_and_output_dir(self):
        repo = self.make_repo()
        out = self.tmp / "out"
        self.assertEqual(self.quiet_run(["validate", str(repo), "--output-dir", str(out)]), 1)
        self.assertEqual(self.quiet_run(["analyze", str(repo), "--output-dir", str(out)]), 0)
        self.assertEqual(self.quiet_run(["validate", str(repo), "--output-dir", str(out)]), 0)
        export_path = self.tmp / "export.json"
        self.assertEqual(
            self.quiet_run(["export", str(repo), "--output-dir", str(out), "--out", str(export_path)]), 0
        )
        self.assertIn("analysis_options", json.loads(export_path.read_text()))

    def test_truncation_reported_and_options_invalidate_cache(self):
        repo = self.make_repo()
        out = self.tmp / "out"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            code = run(["analyze", str(repo), "--output-dir", str(out), "--max-files", "2"])
        self.assertEqual(code, 0)
        self.assertIn("Warning: analyzed 2 of 3", buf.getvalue())
        context = (out / "context.md").read_text()
        self.assertIn("Files analyzed: 2 of 3 (truncated by --max-files)", context)

        cache = json.loads((out / "cache.json").read_text())["data"]
        self.assertEqual(cache["metrics"]["total_files_discovered"], 3)
        self.assertEqual(sorted(n["path"] for n in cache["nodes"]), ["app.py", "util.py"])

        # Different filter options must not reuse the cache.
        self.assertEqual(self.quiet_run(["analyze", str(repo), "--output-dir", str(out), "--files", "pkg/**/*"]), 0)
        cache = json.loads((out / "cache.json").read_text())["data"]
        self.assertEqual([n["path"] for n in cache["nodes"]], ["pkg/deep.py"])
        self.assertEqual(cache["analysis_options"]["include"], ["pkg/**/*"])
        self.assertFalse(cache["metrics"]["truncated"])
        self.assertNotIn("truncated", (out / "context.md").read_text())


if __name__ == "__main__":
    unittest.main()

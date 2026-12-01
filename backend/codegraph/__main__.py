#!/usr/bin/env python3
import argparse
import sys
import json
import asyncio
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

# Add backend directory to sys.path so we can import app
sys.path.insert(0, str(Path(__file__).resolve().parent))

from codegraph.analyzer.repository_analyzer import RepositoryAnalyzer
from codegraph.analyzer.cache_manager import CacheManager
from codegraph.analyzer.artifact_generator import ArtifactGenerator

def resolve_output_dir(repo_path_obj: Path, output_dir: str = None) -> Path:
    """Resolve output directory from optional user input."""
    if not output_dir:
        return repo_path_obj / ".agents" / "codegraph"
    raw_path = Path(output_dir).expanduser()
    if raw_path.is_absolute():
        return raw_path
    return repo_path_obj / raw_path


def split_patterns(values: Optional[Sequence[str]]) -> List[str]:
    """Flatten repeatable and/or comma-separated glob arguments."""
    patterns: List[str] = []
    for value in values or []:
        for part in value.split(","):
            part = part.strip()
            if part:
                patterns.append(part)
    return patterns


def build_analysis_options(
    include: Optional[Sequence[str]] = None,
    exclude: Optional[Sequence[str]] = None,
    max_files: Optional[int] = None,
) -> Dict[str, Any]:
    """Normalised discovery options; stored in the cache and compared on reuse."""
    return {
        "include": sorted(set(include or [])),
        "exclude": sorted(set(exclude or [])),
        "max_files": max_files if max_files and max_files > 0 else None,
    }


def warn_if_truncated(data: Dict[str, Any]) -> None:
    metrics = data.get("metrics", {}) or {}
    if metrics.get("truncated"):
        print(
            f"⚠️  Warning: analyzed {metrics.get('files_analyzed')} of "
            f"{metrics.get('total_files_discovered')} eligible files "
            f"(truncated by --max-files {metrics.get('max_files')}). "
            "Re-run without --max-files (or with --max-files 0) to analyze everything."
        )


async def run_analysis(
    repo_path: str,
    repo_path_obj: Path,
    options: Dict[str, Any],
) -> Dict[str, Any]:
    analyzer = RepositoryAnalyzer()
    nodes, edges, metrics = await analyzer.analyze_repository(
        repo_url=str(repo_path_obj) if not repo_path.startswith("http") else repo_path,
        max_files=options["max_files"],
        include=options["include"],
        exclude=options["exclude"],
    )
    return {
        "nodes": [n.model_dump() for n in nodes],
        "edges": [e.model_dump() for e in edges],
        "metrics": metrics.model_dump(),
        "analysis_options": options,
    }


async def analyze_repo(
    repo_path: str,
    force: bool = False,
    max_files: Optional[int] = None,
    include: Optional[Sequence[str]] = None,
    exclude: Optional[Sequence[str]] = None,
    output_dir: str = None,
) -> int:
    """Analyze the repository, use cache if available and not forced. Returns an exit code."""
    repo_path_obj = Path(repo_path).resolve()

    if not repo_path_obj.exists() and not repo_path.startswith("http"):
        print(f"Error: Repository path {repo_path} does not exist.")
        return 1

    options = build_analysis_options(include, exclude, max_files)
    try:
        resolved_output_dir = resolve_output_dir(repo_path_obj, output_dir)
        cache_mgr = CacheManager(str(repo_path_obj), output_dir=str(resolved_output_dir))
        generator = ArtifactGenerator(str(resolved_output_dir))

        if not force and cache_mgr.is_cache_valid():
            data = cache_mgr.load_cache()
            # Reuse the cache only if it was produced with the same discovery options.
            if data and data.get("analysis_options") == options:
                print("✅ Cache is valid. Loading from cache...")
                print("📝 Generating artifacts from cached data...")
                generator.generate_all(data)
                warn_if_truncated(data)
                print(f"✨ Success! Artifacts generated in {cache_mgr.agents_dir}")
                return 0
            print("ℹ️  Cached analysis used different --files/--exclude/--max-files options; re-analyzing.")

        print("🔍 Analyzing repository (this may take a moment)...")
        data = await run_analysis(repo_path, repo_path_obj, options)

        print("💾 Saving to cache...")
        cache_mgr.save_cache(data)

        print("📝 Generating artifacts...")
        generator.generate_all(data)

        warn_if_truncated(data)
        print(f"✨ Success! Artifacts generated in {cache_mgr.agents_dir}")
        return 0

    except Exception as e:
        print(f"❌ Analysis failed: {e}", file=sys.stderr)
        import traceback
        traceback.print_exc()
        return 1


async def export_repo(repo_path: str, format_type: str, out_path: str = None, output_dir: str = None) -> int:
    """Export the analysis data in a specific format. Returns an exit code."""
    repo_path_obj = Path(repo_path).resolve()
    if not repo_path_obj.exists() and not repo_path.startswith("http"):
        print(f"Error: Repository path {repo_path} does not exist.", file=sys.stderr)
        return 1

    try:
        resolved_output_dir = resolve_output_dir(repo_path_obj, output_dir)
        cache_mgr = CacheManager(str(repo_path_obj), output_dir=str(resolved_output_dir))

        # Try to load from cache first
        data = cache_mgr.load_cache()
        if not data:
            print("🔍 No valid cache found. Analyzing first...", file=sys.stderr)
            data = await run_analysis(repo_path, repo_path_obj, build_analysis_options())
            cache_mgr.save_cache(data)

        output = ""
        if format_type == "json":
            output = json.dumps(data, indent=2)
        elif format_type == "markdown":
            output = f"# Export for {repo_path}\nTotal Files: {data['metrics']['total_files']}\nTotal LOC: {data['metrics']['total_loc']}"
        elif format_type == "mermaid":
            content = ["graph TD;"]
            for edge in data.get("edges", []):
                source = edge.get("source", "").replace("/", "_").replace(".", "_")
                target = edge.get("target", "").replace("/", "_").replace(".", "_")
                content.append(f'    {source} --> {target};')
            output = "\n".join(content)

        if out_path:
            with open(out_path, "w") as f:
                f.write(output)
            print(f"✨ Exported to {out_path}")
        else:
            print(output)
        return 0
    except Exception as e:
        print(f"❌ Export failed: {e}", file=sys.stderr)
        return 1


def validate_repo(repo_path: str, output_dir: str = None) -> int:
    """Return 0 when the cache is valid, 1 when it is stale or missing."""
    repo_path_obj = Path(repo_path).resolve()
    if not repo_path_obj.exists():
        print(f"Error: Repository path {repo_path} does not exist.", file=sys.stderr)
        return 1
    cache_mgr = CacheManager(
        str(repo_path_obj),
        output_dir=str(resolve_output_dir(repo_path_obj, output_dir)),
    )
    if cache_mgr.is_cache_valid():
        print("✅ Cache is valid and up to date with the current git commit.")
        return 0
    print("❌ Cache is stale or missing. Run 'analyze' to regenerate.")
    return 1


OUTPUT_DIR_HELP = "Directory for generated artifacts/cache. Relative paths are resolved from repo root."


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="CodeGraph - AI Agent Skill for Codebase Analysis")
    subparsers = parser.add_subparsers(dest="command", help="Command to run")

    # analyze command
    analyze_parser = subparsers.add_parser("analyze", help="Analyze repository and generate artifacts")
    analyze_parser.add_argument("repo", help="Path to local repository or GitHub URL")
    analyze_parser.add_argument("--force", action="store_true", help="Force regeneration, ignoring cache")
    analyze_parser.add_argument(
        "--files",
        action="append",
        metavar="GLOB",
        help=(
            "Only analyze files matching this glob (repo-relative POSIX path, '**' supported, "
            "e.g. 'src/**/*' or 'ui/**/*.tsx'). Repeatable and/or comma-separated."
        ),
    )
    analyze_parser.add_argument(
        "--exclude",
        action="append",
        metavar="GLOB",
        help="Skip files matching this glob (same syntax as --files). Repeatable and/or comma-separated.",
    )
    analyze_parser.add_argument(
        "--max-files",
        type=int,
        default=0,
        help="Maximum files to analyze (default 0 = unlimited). When capped, shallower, non-generated files win.",
    )
    analyze_parser.add_argument("--output-dir", help=OUTPUT_DIR_HELP)

    # validate command
    validate_parser = subparsers.add_parser(
        "validate", help="Check if the cache is still valid (exit code 1 if stale or missing)"
    )
    validate_parser.add_argument("repo", help="Path to local repository")
    validate_parser.add_argument("--output-dir", help=OUTPUT_DIR_HELP)

    # export command
    export_parser = subparsers.add_parser("export", help="Export analysis in specific format")
    export_parser.add_argument("repo", help="Path to local repository")
    export_parser.add_argument("--format", choices=["json", "markdown", "mermaid"], default="json", help="Format to export")
    export_parser.add_argument("--out", help="Output file path")
    export_parser.add_argument("--output-dir", help=OUTPUT_DIR_HELP)
    return parser


def run(argv: Optional[Sequence[str]] = None) -> int:
    """Parse arguments, run the command and return its exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "analyze":
        return asyncio.run(analyze_repo(
            args.repo,
            force=args.force,
            max_files=args.max_files,
            include=split_patterns(args.files),
            exclude=split_patterns(args.exclude),
            output_dir=args.output_dir,
        ))
    if args.command == "validate":
        return validate_repo(args.repo, args.output_dir)
    if args.command == "export":
        return asyncio.run(export_repo(args.repo, args.format, args.out, args.output_dir))
    parser.print_help()
    return 2


def main(argv: Optional[Sequence[str]] = None):
    sys.exit(run(argv))


if __name__ == "__main__":
    main()

"""Report raw-data completeness against the league catalog.

This is a gate (A2): it tells us when a refresh produced a partial raw
dataset *before* we compare row counts or publish. A league is incomplete
when it has no season directories, a catalog-declared season is absent, or a
collected season is missing required files (results.json / teams.json).
Pass --strict (the workflow does) to exit non-zero when anything is missing.
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

from db_common import RAW_DIR

ROOT_DIR = Path(__file__).resolve().parents[2]
DEFAULT_CATALOG = RAW_DIR / "league_teams.json"
SEASON_RE = re.compile(r"^(19|20)[0-9]{2}(-[0-9]{4})?$")
REQUIRED_FILES = ("results.json", "teams.json")
OPTIONAL_FILES = ("table_classic.json", "table_luck.json", "table_goals.json")


def load_catalog(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def season_dirs(raw_dir: Path, league: str) -> list[str]:
    base = raw_dir / league
    if not base.exists():
        return []
    return sorted(
        p.name for p in base.iterdir()
        if p.is_dir() and SEASON_RE.fullmatch(p.name)
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", default=str(DEFAULT_CATALOG))
    parser.add_argument("--raw-dir", default=str(RAW_DIR))
    parser.add_argument("--output", default="logs/collection_report.json")
    parser.add_argument("--strict", action="store_true",
                        help="exit 1 when any league with teams is missing or has no seasons")
    args = parser.parse_args(argv)

    raw_dir = Path(args.raw_dir)
    catalog = load_catalog(Path(args.catalog))
    leagues = []
    missing_leagues = []
    incomplete = []
    for slug, meta in sorted(catalog.items()):
        teams = int((meta or {}).get("teams", 0) or 0)
        if teams <= 0:
            continue
        dirs = season_dirs(raw_dir, slug)
        missing_files = []
        for season in dirs:
            for name in REQUIRED_FILES:
                if not (raw_dir / slug / season / name).exists():
                    missing_files.append(f"{slug}/{season}/{name}")
        declared = [str(s) for s in (meta.get("seasons") or [])]
        missing_declared = [s for s in declared if s not in dirs]
        entry = {
            "league": slug,
            "teams": teams,
            "seasons": dirs,
            "season_count": len(dirs),
            "missing_declared_seasons": missing_declared,
            "missing_required_files": missing_files,
        }
        leagues.append(entry)
        if not dirs:
            missing_leagues.append(slug)
        if missing_files or missing_declared:
            incomplete.append(slug)

    report = {
        "expected_leagues": len(leagues),
        "leagues_with_data": sum(1 for l in leagues if l["season_count"] > 0),
        "missing_leagues": missing_leagues,
        "incomplete_leagues": incomplete,
        "missing_declared_season_count": sum(len(l["missing_declared_seasons"]) for l in leagues),
        "missing_required_file_count": sum(len(l["missing_required_files"]) for l in leagues),
        "leagues": leagues,
    }
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    print(
        f"collection completeness: {report['leagues_with_data']}/{report['expected_leagues']} leagues have raw seasons"
    )
    if missing_leagues:
        print(f"  missing leagues ({len(missing_leagues)}): {', '.join(missing_leagues[:20])}" + (" ..." if len(missing_leagues) > 20 else ""))
    if report["missing_declared_season_count"]:
        print(f"  missing declared seasons: {report['missing_declared_season_count']}")
    if report["missing_required_file_count"]:
        print(f"  missing required files: {report['missing_required_file_count']}")
    if not missing_leagues and not report["missing_declared_season_count"] and not report["missing_required_file_count"]:
        print("  declared seasons and required files present for all leagues")

    if args.strict and (missing_leagues or report["missing_declared_season_count"] or report["missing_required_file_count"]):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

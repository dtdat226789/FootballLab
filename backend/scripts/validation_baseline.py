"""Track per-league validation findings and gate refresh on regressions.

The raw-data validator exits non-zero whenever it finds errors, but the
repository carries a known backlog of historical data-quality findings. The
refresh pipeline therefore compares each run against the previous baseline and
only blocks publication when a league got worse or a report was unusable. With
no baseline (a clean CI checkout) the counts are recorded but not treated as a
new regression.

When --known-issues is provided (a committed JSON file of accepted issue
signatures), the known set is authoritative for *errors*: unknown signatures
block publication (also on a clean CI checkout, which has no count baseline),
and a count increase fully explained by known signatures does not block. This
avoids false blocks for accepted upstream defects while still blocking
genuinely new findings. A known (code, league) defect in a season with no
known entry yet (new backfill/rollover season) is recorded, not blocking.
Missing/unreadable per-league reports always block.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, TypeAlias

Counts: TypeAlias = tuple[int, int] | None


def read_tally(path: Path) -> dict[str, Counts]:
    """Read the `league errors warnings` lines written by the refresh loop."""
    current: dict[str, Counts] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) != 3:
            continue
        league, errors, warnings = parts
        if "-" in (errors, warnings):
            current[league] = None
        else:
            current[league] = (int(errors), int(warnings))
    return current


def read_baseline(path: Path) -> dict[str, Counts]:
    """Read the previous baseline; a missing or corrupt file means 'no baseline'."""
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8")).get("counts", {})
    except (OSError, ValueError, AttributeError, TypeError):
        return {}
    baseline: dict[str, Counts] = {}
    for league, value in raw.items():
        if isinstance(value, (list, tuple)) and len(value) == 2:
            baseline[league] = (int(value[0]), int(value[1]))
        else:
            baseline[league] = None
    return baseline


def compare(current: dict[str, Counts], baseline: dict[str, Counts]) -> dict:
    """Summarise the run and decide whether it should block publication."""
    scored = {league: counts for league, counts in current.items() if counts is not None}
    missing = sorted(league for league, counts in current.items() if counts is None)
    total_errors = sum(counts[0] for counts in scored.values())
    total_warnings = sum(counts[1] for counts in scored.values())

    worsened = [
        {"league": league, "before": baseline[league][0], "after": counts[0]}
        for league, counts in sorted(scored.items())
        if baseline.get(league) is not None and counts[0] > baseline[league][0]  # type: ignore[index]
    ]
    improved = [
        league
        for league, counts in sorted(scored.items())
        if baseline.get(league) is not None and counts[0] < baseline[league][0]  # type: ignore[index]
    ]
    # A league appearing for the first time with errors is a regression only
    # once a baseline exists; the very first run records the known backlog.
    untracked = (
        [league for league, counts in sorted(scored.items()) if league not in baseline and counts[0] > 0]
        if baseline
        else []
    )

    reasons: list[str] = []
    if worsened:
        reasons.append(
            "error count increased for " + ", ".join(item["league"] for item in worsened)
        )
    if untracked:
        reasons.append("new leagues with errors: " + ", ".join(untracked))
    if missing:
        reasons.append("no usable report for " + ", ".join(missing))

    return {
        "totals": {"errors": total_errors, "warnings": total_warnings},
        "scored": len(scored),
        "requested": len(current),
        "worsened": worsened,
        "improved": improved,
        "untracked": untracked,
        "missing": missing,
        "blocking": bool(reasons),
        "reasons": reasons,
    }


def write_baseline(path: Path, current: dict[str, Counts], result: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "counts": {league: list(counts) if counts is not None else None for league, counts in current.items()},
        "totals": result["totals"],
    }
    path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")


def write_status(path: Path, result: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, indent=2, sort_keys=True), encoding="utf-8")


def issue_signature(issue: dict[str, Any]) -> tuple:
    """Stable identity for a validation finding (ignore message/examples text)."""
    details = issue.get("details") or {}
    match_id = details.get("match_id")
    if match_id is None:
        examples = issue.get("examples") or []
        if examples and isinstance(examples[0], dict):
            match_id = examples[0].get("match_id")
    # normalise so 275917 and "275917" compare equal
    if match_id is not None:
        match_id = str(match_id)
    return (
        issue.get("code"),
        issue.get("league"),
        issue.get("season"),
        match_id,
        issue.get("file"),
    )


def load_report_signatures(report_dir: Path) -> dict[str, list[dict[str, Any]]]:
    """Load per-issue signatures from by-league validation reports."""
    out: dict[str, list[dict[str, Any]]] = {}
    if not report_dir.exists():
        return out
    for path in sorted(report_dir.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            out[path.stem] = [{"code": "REPORT_UNREADABLE", "league": path.stem, "season": None, "file": str(path)}]
            continue
        issues = []
        for issue in data.get("issues", []):
            if issue.get("severity") != "ERROR":
                continue
            sig = issue_signature(issue)
            issues.append({
                "code": sig[0], "league": sig[1], "season": sig[2],
                "match_id": sig[3], "file": sig[4],
            })
        out[path.stem] = issues
    return out


def load_known_issues(path: Path | None) -> tuple[set[tuple], dict]:
    if path is None or not path.exists():
        return set(), {"present": False, "path": str(path) if path else None, "count": 0}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return set(), {"present": False, "path": str(path), "count": 0, "error": "unreadable"}
    entries = data.get("issues", data) if isinstance(data, dict) else data
    sigs: set[tuple] = set()
    for item in entries if isinstance(entries, list) else []:
        if not isinstance(item, dict):
            continue
        sigs.add((
            item.get("code"), item.get("league"), item.get("season"),
            str(item["match_id"]) if item.get("match_id") is not None else None,
            item.get("file"),
        ))
    return sigs, {"present": True, "path": str(path), "count": len(sigs)}


def compare_signatures(
    current: dict[str, list[dict[str, Any]]],
    known: set[tuple],
) -> dict:
    # A4 exception: a known (code, league) defect in a season that has no known
    # entry yet (e.g. a newly backfilled/rolled-over season) is recorded, not
    # blocking. A new code for the league, or a new match in an already-known
    # season, still blocks so genuinely new upstream breakage is caught.
    known_code_seasons: dict[tuple, set] = {}
    for code, league, season, _match_id, _file in known:
        known_code_seasons.setdefault((code, league), set()).add(season)
    unknown: list[dict[str, Any]] = []
    known_seen: list[dict[str, Any]] = []
    forgiven_new_season: list[dict[str, Any]] = []
    for league in sorted(current):
        for issue in current[league]:
            sig = (issue["code"], issue["league"], issue["season"], issue["match_id"], issue["file"])
            if sig in known:
                known_seen.append(issue)
            elif (
                issue.get("season") is not None
                and (issue["code"], issue["league"]) in known_code_seasons
                and issue["season"] not in known_code_seasons[(issue["code"], issue["league"])]
            ):
                forgiven_new_season.append(issue)
            else:
                unknown.append(issue)
    reasons: list[str] = []
    if unknown:
        # group for a readable message
        by_league: dict[str, int] = {}
        for i in unknown:
            k = str(i.get("league") or "?")
            by_league[k] = by_league.get(k, 0) + 1
        summary = ", ".join(f"{lg}({n})" for lg, n in sorted(by_league.items()))
        reasons.append(f"unknown validation errors: {summary}")
    return {
        "mode": "signature",
        "unknown_errors": unknown,
        "known_errors": len(known_seen),
        "forgiven_new_season_errors": forgiven_new_season,
        "forgiven_new_season_count": len(forgiven_new_season),
        "unknown_count": len(unknown),
        "blocking": bool(reasons),
        "reasons": reasons,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tally", required=True, metavar="PATH")
    parser.add_argument("--baseline", required=True, metavar="PATH")
    parser.add_argument("--status", required=True, metavar="PATH")
    parser.add_argument("--report-dir", metavar="DIR", help="by-league validation report directory")
    parser.add_argument("--known-issues", metavar="PATH", help="committed accepted issue signatures JSON")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    current = read_tally(Path(args.tally))
    baseline = read_baseline(Path(args.baseline))
    result = compare(current, baseline)

    totals = result["totals"]
    print(
        f"  leagues requested: {result['requested']}  scored: {result['scored']}  "
        f"errors: {totals['errors']}  warnings: {totals['warnings']}"
    )
    if not baseline:
        print("  no baseline yet; recording this run's counts for future comparison")
    else:
        for item in result["worsened"]:
            print(f"    WORSE {item['league']}: {item['before']} -> {item['after']}")
        if result["improved"]:
            print(f"  note: error count decreased for {len(result['improved'])} league(s)")
        if not result["worsened"] and not result["improved"] and not result["untracked"]:
            print("  error counts unchanged since the last run")
    for reason in result["reasons"]:
        print(f"  BLOCKING: {reason}")

    # Signature gate (A4): when a known-issues file is present it is
    # authoritative for errors. Unknown signatures block even with no count
    # baseline (clean CI), and a count regression whose every error signature
    # is known-accepted does not block. Missing reports still block below.
    report_dir = Path(args.report_dir) if args.report_dir else Path(args.tally).resolve().parents[1] / "validation" / "by-league"
    known_issues_path = Path(args.known_issues) if args.known_issues else None
    known_sigs, known_meta = load_known_issues(known_issues_path)
    signature_result = None
    if known_meta["present"]:
        report_sigs = load_report_signatures(report_dir)
        signature_result = compare_signatures(report_sigs, known_sigs)
        signature_result["known_issues"] = known_meta
        result["signature_check"] = signature_result
        print(
            f"  signature check: {signature_result['unknown_count']} unknown error(s), "
            f"{signature_result['known_errors']} known-accepted, "
            f"{signature_result.get('forgiven_new_season_count', 0)} known-code-in-new-season (recorded, non-blocking)"
        )
        for issue in signature_result.get("forgiven_new_season_errors", [])[:20]:
            print(
                f"    NEW-SEASON-KNOWN-CODE {issue.get('code')} league={issue.get('league')} "
                f"season={issue.get('season')} match_id={issue.get('match_id')}"
            )
        for issue in signature_result["unknown_errors"][:20]:
            print(
                f"    UNKNOWN {issue.get('code')} league={issue.get('league')} "
                f"season={issue.get('season')} match_id={issue.get('match_id')}"
            )
        missing_reports = bool(result.get("missing"))
        if signature_result["blocking"]:
            result["blocking"] = True
            result["reasons"] = result["reasons"] + [
                f"signature check: {r}" for r in signature_result["reasons"]
            ]
        elif missing_reports:
            print("  signature check passed but per-league reports are missing; still blocking")
        else:
            if result["blocking"]:
                print("  count regression is fully explained by known/accepted issues; not blocking")
            result["blocking"] = False
            result["reasons"] = []
    else:
        result["signature_check"] = {"mode": "count_only", "known_issues": known_meta}

    if result["blocking"]:
        print("  baseline not updated because this run is blocked")
    else:
        write_baseline(Path(args.baseline), current, result)
        print(f"  baseline written to {args.baseline}")
    write_status(Path(args.status), result)
    return 0


if __name__ == "__main__":
    sys.exit(main())

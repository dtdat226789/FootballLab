"""Snapshot table row counts and detect data loss between two snapshots."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from db_common import get_conn

TABLES = (
    "countries",
    "goal_timing",
    "league_seasons",
    "leagues",
    "match_predictions",
    "matches",
    "projections",
    "raw_payloads",
    "seasons",
    "standings",
    "team_aliases",
    "team_league_seasons",
    "team_seasons",
    "teams",
    "track_accuracy",
    "track_daily",
    "track_market_stats",
    "track_picks",
    "track_record",
    "track_summary",
)

# Core tables must never shrink: a drop means structurally incomplete data.
# Tail/derived tables may shrink (warn + publish) so a long-tail source hiccup
# does not freeze the whole site.
CORE_TABLES = {
    "countries",
    "league_seasons",
    "leagues",
    "match_predictions",
    "matches",
    "seasons",
    "standings",
    "team_aliases",
    "team_league_seasons",
    "team_seasons",
    "teams",
}
TAIL_TABLES = {t for t in TABLES if t not in CORE_TABLES}


def snapshot_counts(conn) -> dict[str, int]:
    counts: dict[str, int] = {}
    with conn.cursor() as cur:
        for table in TABLES:
            cur.execute("SELECT to_regclass(%s)", (table,))
            if cur.fetchone()[0] is None:
                continue
            cur.execute(f'SELECT count(*) FROM "{table}"')
            counts[table] = int(cur.fetchone()[0])
    return counts


def compare_counts(before: dict[str, int], after: dict[str, int]) -> list[dict[str, object]]:
    issues: list[dict[str, object]] = []
    for table in sorted(set(before) | set(after)):
        previous = int(before.get(table, 0))
        current = int(after.get(table, 0))
        delta = current - previous
        if delta < 0:
            kind = "core" if table in CORE_TABLES else "tail"
            issues.append({
                "table": table,
                "before": previous,
                "after": current,
                "delta": delta,
                "kind": kind,
            })
    return issues


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--snapshot", metavar="PATH", help="write current table counts to PATH")
    mode.add_argument("--before", metavar="PATH", help="snapshot taken before a destructive change")
    parser.add_argument("--after", metavar="PATH", help="snapshot taken after the change")
    args = parser.parse_args(argv)
    if args.before and not args.after:
        parser.error("--before requires --after")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.snapshot:
        conn = get_conn()
        try:
            payload = {"counts": snapshot_counts(conn)}
        finally:
            conn.close()
        Path(args.snapshot).write_text(
            json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8"
        )
        print(f"row counts written to {args.snapshot}")
        return 0

    before = json.loads(Path(args.before).read_text(encoding="utf-8"))["counts"]
    after = json.loads(Path(args.after).read_text(encoding="utf-8"))["counts"]
    issues = compare_counts(before, after)
    core = [i for i in issues if i["kind"] == "core"]
    tail = [i for i in issues if i["kind"] == "tail"]
    for issue in tail:
        print(
            f"WARN ROW LOSS (tail, non-blocking) {issue['table']}: "
            f"{issue['before']} -> {issue['after']} (delta {issue['delta']})"
        )
    for issue in core:
        print(
            f"DATA LOSS (core) {issue['table']}: "
            f"{issue['before']} -> {issue['after']} (delta {issue['delta']})"
        )
    if core:
        print(f"publish blocked: {len(core)} core table(s) lost rows; {len(tail)} tail warning(s)")
        return 1
    if tail:
        print(
            f"row counts acceptable: {len(tail)} tail table(s) lost rows "
            f"(non-blocking), core tables preserved across {len(before)} table(s)"
        )
        return 0
    print(f"row counts preserved across {len(before)} table(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Tests for the raw-data completeness gate (check_collection.py)."""
from __future__ import annotations

import json

from scripts import check_collection as cc


def _catalog(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _season(raw: cc.Path, league: str, season: str, *, results=True, teams=True):
    d = raw / league / season
    d.mkdir(parents=True, exist_ok=True)
    if results:
        (d / "results.json").write_text("{}", encoding="utf-8")
    if teams:
        (d / "teams.json").write_text("{}", encoding="utf-8")
    return d


def test_complete_collection_passes_strict(tmp_path):
    catalog = tmp_path / "league_teams.json"
    _catalog(catalog, {"premier": {"teams": 20, "seasons": ["2026-2027"]}})
    raw = tmp_path / "raw"
    _season(raw, "premier", "2026-2027")
    out = tmp_path / "report.json"
    assert cc.main(["--strict", "--catalog", str(catalog), "--raw-dir", str(raw), "--output", str(out)]) == 0
    report = json.loads(out.read_text())
    assert report["leagues_with_data"] == 1
    assert report["missing_declared_season_count"] == 0


def test_missing_league_and_file_fail_strict(tmp_path):
    catalog = tmp_path / "league_teams.json"
    _catalog(catalog, {
        "premier": {"teams": 20, "seasons": ["2026-2027"]},
        "spain1": {"teams": 20, "seasons": ["2025-2026"]},
    })
    raw = tmp_path / "raw"
    _season(raw, "premier", "2026-2027", teams=False)
    out = tmp_path / "report.json"
    assert cc.main(["--strict", "--catalog", str(catalog), "--raw-dir", str(raw), "--output", str(out)]) == 1
    report = json.loads(out.read_text())
    assert report["missing_leagues"] == ["spain1"]
    assert report["missing_required_file_count"] == 1


def test_missing_declared_season_fails_strict(tmp_path):
    catalog = tmp_path / "league_teams.json"
    _catalog(catalog, {"premier": {"teams": 20, "seasons": ["2026-2027", "2025-2026"]}})
    raw = tmp_path / "raw"
    _season(raw, "premier", "2026-2027")
    out = tmp_path / "report.json"
    assert cc.main(["--strict", "--catalog", str(catalog), "--raw-dir", str(raw), "--output", str(out)]) == 1
    report = json.loads(out.read_text())
    assert report["missing_declared_season_count"] == 1
    assert report["leagues"][0]["missing_declared_seasons"] == ["2025-2026"]

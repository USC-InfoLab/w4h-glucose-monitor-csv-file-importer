"""Sanity check: this importer refuses files from other devices and accepts its own.

The Select importer dialog suggests an importer from the `detect` / `detect_headers`
patterns in contribution.yaml; this importer must still refuse files that are not its
format (mapping.check_recognized). The last test keeps those patterns in step with
the fixtures, using the same matching rules as w4h-app src/utils/importerDetect.js.
"""

import fnmatch
import re
from pathlib import Path

import pytest
import yaml

from w4h_glucose_monitor_csv_file_importer.mapping import UnrecognizedFilesError, plan_directory, plan_files

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"

# Header rows (plus one synthetic row) from the other file importers' formats.
FOREIGN = {'fitbit': ('heartrate_seconds_merged.csv', 'Id,Time,Value\n1503960366,4/12/2016 7:21:00 AM,97\n'), 'embrace': ('1-1-P001_2026-10-08_eda.csv', 'timestamp_unix,timestamp_iso,participant_full_id,eda_scl_usiemens,missing_value_reason\n1728360000000,2026-10-08T00:00:00.000Z,p1,0.12,\n'), 'e4': ('hr.csv', 'id,datetime,HR\nS1,2020-01-01 00:00:00,70\n')}


def test_own_fixtures_are_recognized(capsys):
    plan_directory(FIXTURES)
    assert "WARNING" not in capsys.readouterr().out


@pytest.mark.parametrize("kind", sorted(FOREIGN))
def test_other_device_files_are_refused(tmp_path, kind):
    name, text = FOREIGN[kind]
    path = tmp_path / name
    path.write_text(text)
    with pytest.raises(UnrecognizedFilesError, match="Nothing was loaded"):
        plan_files([path])


def test_mixed_files_load_with_a_warning(tmp_path, capsys):
    name, text = next(iter(FOREIGN.values()))
    stray = tmp_path / name
    stray.write_text(text)
    own = sorted(p for p in FIXTURES.rglob("*.csv"))[:1]
    manifest = plan_files([*own, stray])
    assert len(manifest["signals"]) == 2
    assert "WARNING: 1 file(s)" in capsys.readouterr().out


def test_override_allows_unrecognized(tmp_path, monkeypatch):
    name, text = next(iter(FOREIGN.values()))
    path = tmp_path / name
    path.write_text(text)
    monkeypatch.setenv("W4H_ALLOW_UNRECOGNIZED", "1")
    assert plan_files([path])["signals"]


def _canon(h):
    return re.sub(r"[^a-z0-9]+", "", re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", str(h)).lower())


def _matches(rel, headers, spec):
    rel = rel.replace("\\", "/").lower()
    base = rel.rsplit("/", 1)[-1]
    for hint in spec.get("detect") or []:
        h = str(hint).lower()
        if h.endswith("/") and f"/{h}" in f"/{rel}":
            return True
        if ("*" in h and fnmatch.fnmatch(base, h)) or base == h:
            return True
    have = {_canon(h) for h in headers}
    return any(
        all(_canon(c) in have for c in s.split(",") if c.strip())
        for s in spec.get("detect_headers") or []
    )


def test_contribution_yaml_patterns_match_fixtures():
    doc = yaml.safe_load((ROOT / "contribution.yaml").read_text())
    spec = next(i for i in doc["inputs"] if i.get("type") == "files")
    for path in [*FIXTURES.rglob("*.csv"), *FIXTURES.rglob("*.txt")]:
        rel = str(path.relative_to(FIXTURES))
        first = path.read_text(encoding="utf-8-sig").splitlines()
        line = max(first[:40], key=lambda row: max(row.count(d) for d in ",\t;"))
        delim = max(",\t;", key=line.count)
        headers = line.split(delim)
        assert _matches(rel, headers, spec), f"{rel} is not matched by detect/detect_headers in contribution.yaml"

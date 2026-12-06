"""Build a GeoMTS mapping manifest from local CSV profiles — no API call.

Same rules as the Fitbit file importer: filename-stem slug; an id-like column
is the subject; a timestamp column is the time axis; a date + bare time-of-day
combine; remaining numeric columns are values. Headers that are not SQL
identifiers are renamed (Clarity / Libre titles contain spaces and units).
The CSV header is kept on each column as ``source``.
"""

import os
import re
from pathlib import Path

from .catalog import apply_catalog
from .config import VENDOR
from .profile import profile_csv
from .shapes import (
    NOT_SUBJECT,
    NOT_VALUES,
    PREFERRED_COLUMNS,
    SUBJECT_CANON,
    canonicalize_header,
    matched_shape,
)

_SUBJECT_RE = re.compile(r"\b(id|subject|participant|patient)([_-]?id)?\b", re.I)
_NUMERIC = {"integer", "bigint", "double precision", "numeric"}
_LAT_RE = re.compile(r"^(lat|latitude)$", re.I)
_LON_RE = re.compile(r"^(lon|lng|long|longitude)$", re.I)
_DATE_NAME_RE = re.compile(r"^date$", re.I)
_TIME_NAME_RE = re.compile(r"^(time|timestamp)$", re.I)
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TIME_CANON = {"timestamp", "datetime"}
_SKIP_DIRS = {"fixtures", "data", "e4", "tests", "csv", "raw", "dataset", "tmp"}


def slug_from_filename(name: str) -> str:
    """Signal slug from the file stem. Must be a SQL identifier (csv-batch uses it as a table name)."""
    stem = re.sub(r"\.[^./]+$", "", str(name or "")).lower()
    stem = re.sub(r"[_-]?merged$", "", stem)
    stem = re.sub(r"[^a-z0-9]+", "_", stem).strip("_")
    if stem[:1].isdigit():
        stem = f"s_{stem}"
    return stem or "signal"


def sql_column_name(header: str) -> str:
    canon = canonicalize_header(header)
    if canon in PREFERRED_COLUMNS:
        return PREFERRED_COLUMNS[canon]
    stripped = str(header or "").strip()
    if _IDENT_RE.match(stripped):
        return stripped
    name = re.sub(r"[^A-Za-z0-9]+", "_", stripped).strip("_").lower()
    name = re.sub(r"_+", "_", name)
    if not name or name[0].isdigit():
        name = f"c_{name}" if name else "col"
    return name[:63]


def _is_subject_header(header: str) -> bool:
    canon = canonicalize_header(header)
    if canon in NOT_SUBJECT or canon.startswith("patient"):
        return False
    if canon in SUBJECT_CANON:
        return True
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", header)
    spaced = re.sub(r"[_-]+", " ", spaced)
    return bool(_SUBJECT_RE.search(spaced))


def subject_label(csv_path: Path, data_dir: Path) -> str:
    """Wearer id for a one-person export that has no subject column.

    Uses the nearest parent folder that is not a device/layout directory
    (``P02/E4/ACC.csv`` → ``P02``). A flat file uses its stem.
    """
    path = Path(csv_path)
    try:
        rel = path.resolve().relative_to(Path(data_dir).resolve())
    except ValueError:
        rel = Path(path.name)
    for part in reversed(rel.parts[:-1]):
        if part.lower() not in _SKIP_DIRS and not part.startswith("."):
            return part
    return path.stem


def build_signal(profile: dict) -> dict:
    # First occurrence of each physical name wins.
    columns, seen = [], set()
    for header, type_ in zip(profile["headers"], profile["inferred_types"]):
        name = sql_column_name(header)
        if name in seen:
            name = f"{name}_2"
        seen.add(name)
        columns.append({"name": name, "source": header, "type": type_, "description": ""})
    names = [c["name"] for c in columns]
    type_of = {c["name"]: c["type"] for c in columns}
    canon_of = {c["name"]: canonicalize_header(c["source"]) for c in columns}

    subject = None
    for canon in SUBJECT_CANON:
        subject = next((c["name"] for c in columns if canon_of[c["name"]] == canon), None)
        if subject:
            break
    if subject is None:
        subject = next((c["name"] for c in columns if _is_subject_header(c["source"])), None)
    injected = False
    if subject is None:
        subject = "subject_id"
        if subject in seen:
            subject = "subject_id_2"
        columns.append({
            "name": subject,
            "type": "text",
            "description": "",
            "injected": True,
        })
        names.append(subject)
        type_of[subject] = "text"
        canon_of[subject] = "subjectid"
        injected = True
    type_of[subject] = "text"
    next(c for c in columns if c["name"] == subject)["type"] = "text"

    date_typed = [h for h in names if type_of[h] == "date"]
    ts_typed = [h for h in names if type_of[h] == "timestamp"]
    date_col = next((h for h in names if _DATE_NAME_RE.match(h)), None) or (
        date_typed[0] if len(date_typed) == 1 else None
    )
    time_col = next(
        (h for h in names if h != date_col and _TIME_NAME_RE.match(h) and type_of[h] != "timestamp"),
        None,
    )
    full_ts = ts_typed[0] if len(ts_typed) == 1 else None

    time = None
    if date_col and time_col:
        time = {"combine": [date_col, time_col]}
        next(c for c in columns if c["name"] == time_col)["type"] = "text"
    elif full_ts:
        time = {"column": full_ts}
    elif date_col:
        time = {"column": date_col}
    elif time is None:
        named = next((h for h in names if canon_of.get(h) in _TIME_CANON), None)
        if named:
            time = {"column": named}
    time_cols = time.get("combine") or [time["column"]] if time else []

    lat = next((h for h in names if _LAT_RE.match(h)), None)
    lon = next((h for h in names if _LON_RE.match(h)), None)
    geo = {"lat": lat, "lon": lon} if lat and lon else None

    used = {subject, *time_cols, *([lat, lon] if geo else [])} - {None}
    values = (
        []
        if time is None
        else [
            {"source": c["name"], "name": c["name"], "type": c["type"], "description": ""}
            for c in columns
            if c["name"] not in used
            and c["type"] in _NUMERIC
            and canon_of.get(c["name"]) not in NOT_VALUES
        ]
    )

    slug = slug_from_filename(profile["name"])
    mapping = {"signal_type": slug, "subject": subject, "time": time, "values": values}
    if geo:
        mapping["geo"] = geo
    signal = {
        "slug": slug,
        "file": profile["name"],
        "delimiter": profile.get("delimiter", ","),
        "description": "",
        "columns": columns,
        "geomts_mapping": mapping,
        "dedupe_columns": [c for c in [subject, *time_cols] if c],
    }
    if injected:
        signal["subject_from_file"] = True
    shape = matched_shape(profile["headers"])
    if shape:
        signal["matched_shape"] = shape
    return signal


DEVICE_LABEL = "glucose monitor"
EXPECTED_FILES = "a Dexcom Clarity or FreeStyle Libre CSV or .txt export"
TABLE_SUFFIXES = {".csv", ".txt", ".tsv"}
SIDECAR_SUFFIXES = {".txt", ".tsv"}


class UnrecognizedFilesError(ValueError):
    """None of the files look like this importer's format: nothing is loaded."""


def check_recognized(manifest: dict) -> list[str]:
    """Sanity check that the files are glucose monitor files before anything is loaded.

    A file is recognized when it matches one of this importer's known shapes.
    If none is, refuse (the wrong importer was probably chosen). If only some are,
    warn and list the others; they get the generic mapping.
    Set W4H_ALLOW_UNRECOGNIZED=1 to load unrecognized files anyway (CLI only).
    """
    unknown = [sig["file"] for sig in manifest.get("signals", []) if not (bool(sig.get("matched_shape")))]
    if not unknown:
        return []
    if os.environ.get("W4H_ALLOW_UNRECOGNIZED", "").strip() in ("1", "true", "yes"):
        return unknown
    shown = ", ".join(unknown[:5]) + (f" and {len(unknown) - 5} more" if len(unknown) > 5 else "")
    if len(unknown) == len(manifest.get("signals", [])):
        raise UnrecognizedFilesError(
            f"None of these files look like {DEVICE_LABEL} files (expected {EXPECTED_FILES}). "
            f"Nothing was loaded. Check that you chose the right importer. Files: {shown}"
        )
    print(
        f"WARNING: {len(unknown)} file(s) do not look like {DEVICE_LABEL} files and get a generic mapping: {shown}",
        flush=True,
    )
    return unknown


def _attach_sidecars(signals: list[dict]) -> list[dict]:
    """Libre .txt/.tsv is the same historic-glucose series as the CSV: one table.

    Duplicate rows are dropped on ingest by dedupe_columns (serial + timestamp).
    """
    primaries, sidecars = [], []
    for sig in signals:
        sig["files"] = [sig["file"]]
        ext = Path(sig["file"]).suffix.lower()
        (sidecars if ext in SIDECAR_SUFFIXES else primaries).append(sig)
    by_shape = {s.get("matched_shape"): s for s in primaries if s.get("matched_shape")}
    leftover = []
    for sig in sidecars:
        host = by_shape.get(sig.get("matched_shape"))
        if host:
            if sig["file"] not in host["files"]:
                host["files"].append(sig["file"])
            print(
                f"NOTE: {sig['file']} loads into {host['slug']} with {host['file']} "
                f"(same {sig.get('matched_shape')} layout; duplicate rows are skipped)",
                flush=True,
            )
        else:
            leftover.append(sig)
    return primaries + leftover


def build_manifest(profiles: list[dict]) -> dict:
    signals, counts = [], {}
    for profile in profiles:
        sig = build_signal(profile)
        counts[sig["slug"]] = counts.get(sig["slug"], 0) + 1
        if counts[sig["slug"]] > 1:
            sig["slug"] = f"{sig['slug']}_{counts[sig['slug']]}"
            sig["geomts_mapping"]["signal_type"] = sig["slug"]
        signals.append(sig)
    signals = _attach_sidecars(signals)
    manifest = {"vendor": VENDOR, "format": "csv", "version": "1.0.0", "signals": signals}
    apply_catalog(manifest)
    check_recognized(manifest)
    return manifest


def _list_table_files(data_dir: Path) -> list[Path]:
    files = []
    for ext in TABLE_SUFFIXES:
        files.extend(Path(data_dir).glob(f"*{ext}"))
    return sorted({p.resolve() for p in files if p.is_file()}, key=lambda p: p.name.lower())


def plan_files(csv_files: list[Path]) -> dict:
    """Profile the given CSV/TXT/TSV files and return a draft manifest (nothing written)."""
    paths = [Path(p) for p in csv_files]
    missing = [str(p) for p in paths if not p.is_file()]
    if missing:
        raise FileNotFoundError("Glucose file(s) not found:\n  " + "\n  ".join(missing))
    if not paths:
        raise FileNotFoundError("No .csv or .txt files to plan")
    profiles = []
    skipped = []
    for path in paths:
        profile = profile_csv(path)
        if not profile["headers"]:
            skipped.append(path.name)
            continue
        sidecar = path.suffix.lower() in SIDECAR_SUFFIXES
        if sidecar and not matched_shape(profile["headers"]):
            skipped.append(path.name)
            continue
        profiles.append(profile)
    if skipped:
        shown = ", ".join(skipped[:5]) + (f" and {len(skipped) - 5} more" if len(skipped) > 5 else "")
        print(f"WARNING: skipped {len(skipped)} file(s) that are not glucose tables: {shown}", flush=True)
    if not profiles:
        raise FileNotFoundError("No glucose CSV or .txt tables in the given files")
    return build_manifest(profiles)


def plan_directory(data_dir: Path) -> dict:
    """Profile glucose CSV and .txt tables in data_dir."""
    files = _list_table_files(data_dir)
    if not files:
        raise FileNotFoundError(f"No .csv or .txt files found in {data_dir}")
    return plan_files(files)

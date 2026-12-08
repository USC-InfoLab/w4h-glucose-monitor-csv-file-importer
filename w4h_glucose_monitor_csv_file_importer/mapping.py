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
    is_generic_glucose_column,
    matched_shape,
)

_SUBJECT_RE = re.compile(r"\b(id|subject|participant|patient)([_-]?id)?\b", re.I)
_NUMERIC = {"integer", "bigint", "double precision", "numeric"}
_LAT_RE = re.compile(r"^(lat|latitude)$", re.I)
_LON_RE = re.compile(r"^(lon|lng|long|longitude)$", re.I)
_DATE_NAME_RE = re.compile(r"^date$", re.I)
_TIME_NAME_RE = re.compile(r"^(time|timestamp)$", re.I)
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TIME_CANON = {
    "timestamp", "datetime", "devicetimestamp", "displaytime", "systemtime", "readingtime", "localtime",
    "eventtime", "recordedtime", "timeofreading",
}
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
    # Several files in one table (one export per participant): a device serial is not
    # the participant. Take the subject from each file's folder or name instead.
    excluded_subjects = {"serialnumber"} if profile.get("files") else set()
    subject_canon = [c for c in SUBJECT_CANON if c not in excluded_subjects]
    for canon in subject_canon:
        subject = next((c["name"] for c in columns if canon_of[c["name"]] == canon), None)
        if subject:
            break
    if subject is None:
        subject = next(
            (
                c["name"]
                for c in columns
                if _is_subject_header(c["source"]) and canon_of[c["name"]] not in excluded_subjects
            ),
            None,
        )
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
        # Path relative to the data folder (a dropped folder keeps its subfolders); slug stays from the name.
        "file": profile.get("file") or profile["name"],
        "delimiter": profile.get("delimiter", ","),
        "description": "",
        "columns": columns,
        "geomts_mapping": mapping,
        "dedupe_columns": [c for c in [subject, *time_cols] if c],
    }
    if injected:
        signal["subject_from_file"] = True
    shape = matched_shape(profile["headers"])
    if not shape and time is not None and any(
        is_generic_glucose_column(c["source"]) for c in columns if c["name"] in {v["source"] for v in values}
    ):
        # Not a Dexcom/Libre export, but a time column plus a numeric glucose column.
        shape = "generic_glucose"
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
            f"None of these files look like {DEVICE_LABEL} files (expected {EXPECTED_FILES}, "
            "or a table with a time column and a numeric column named for glucose). "
            f"Nothing was loaded. Check that you chose the right importer. Files: {shown}. "
            f"Columns found: {_layouts_found(manifest)}"
        )
    print(
        f"WARNING: {len(unknown)} file(s) do not look like {DEVICE_LABEL} files and get a generic mapping: {shown}",
        flush=True,
    )
    return unknown


def _layouts_found(manifest: dict, limit: int = 3) -> str:
    """Distinct column-name layouts of unrecognized signals (names only, never values)."""
    layouts = []
    for sig in manifest.get("signals", []):
        if sig.get("matched_shape"):
            continue
        names = [c.get("source") or c["name"] for c in sig.get("columns", []) if not c.get("injected")]
        if names not in layouts:
            layouts.append(names)
    shown = "; ".join("[" + ", ".join(names) + "]" for names in layouts[:limit])
    more = f" and {len(layouts) - limit} other layout(s)" if len(layouts) > limit else ""
    return (shown or "[no header row]") + more


_TYPE_RANK = {"integer": 0, "bigint": 1, "double precision": 2, "numeric": 2}


def _widen(a: str, b: str) -> str:
    """One type that fits both files' values for the same column."""
    if a == b:
        return a
    if a in _TYPE_RANK and b in _TYPE_RANK:
        return a if _TYPE_RANK[a] >= _TYPE_RANK[b] else b
    if {a, b} == {"date", "timestamp"}:
        return "timestamp"
    return "text"


def _group_profiles(profiles: list[dict]) -> list[dict]:
    """Merge files that share a header layout into one profile (one table).

    A study folder usually has one export per participant (``SBS039/…csv``); they
    belong in one table with the subject taken from each file's folder or name.
    Types are widened across files, ignoring columns that were empty in a file.
    """
    groups: dict[tuple, list[dict]] = {}
    for prof in profiles:
        key = (Path(prof.get("file") or prof["name"]).suffix.lower(), tuple(sorted(canonicalize_header(h) for h in prof["headers"])))
        groups.setdefault(key, []).append(prof)
    merged = []
    for members in groups.values():
        if len(members) == 1:
            merged.append(members[0])
            continue
        first = members[0]
        index_of = [{canonicalize_header(h): i for i, h in enumerate(m["headers"])} for m in members]
        types = []
        for header in first["headers"]:
            canon = canonicalize_header(header)
            seen = []
            for m, idx in zip(members, index_of):
                i = idx[canon]
                has = m.get("has_values", [True] * len(m["headers"]))
                if has[i]:
                    seen.append(m["inferred_types"][i])
            t = seen[0] if seen else "text"
            for other in seen[1:]:
                t = _widen(t, other)
            types.append(t)
        shape = matched_shape(first["headers"])
        label = shape or "glucose"
        merged.append({
            **first,
            "name": f"{label}.csv",
            "file": first.get("file") or first["name"],
            "files": [m.get("file") or m["name"] for m in members],
            "inferred_types": types,
            "has_values": [True] * len(types),
        })
        print(f"NOTE: {len(members)} files share one column layout and load into one table ({label})", flush=True)
    return merged


def _attach_sidecars(signals: list[dict]) -> list[dict]:
    """Libre .txt/.tsv is the same historic-glucose series as the CSV: one table.

    Duplicate rows are dropped on ingest by dedupe_columns (serial + timestamp).
    """
    primaries, sidecars = [], []
    for sig in signals:
        sig.setdefault("files", [sig["file"]])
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
    for profile in _group_profiles(profiles):
        sig = build_signal(profile)
        if profile.get("files"):
            sig["files"] = list(profile["files"])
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
    """Table files in data_dir and its subfolders (an in-app folder drop keeps the folder layout).

    Skips hidden files and folders and macOS zip leftovers (``__MACOSX``).
    """
    root = Path(data_dir).resolve()
    files = []
    for ext in TABLE_SUFFIXES:
        for path in root.rglob(f"*{ext}"):
            rel = path.relative_to(root).parts
            if any(part.startswith(".") or part == "__MACOSX" for part in rel):
                continue
            files.append(path)
    return sorted({p.resolve() for p in files if p.is_file()}, key=lambda p: (p.name.lower(), str(p).lower()))


def plan_files(csv_files: list[Path], base_dir: Path | None = None) -> dict:
    """Profile the given CSV/TXT/TSV files and return a draft manifest (nothing written).

    With base_dir, each signal's ``file`` is the path relative to it, so files in subfolders load.
    """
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
        if base_dir is not None:
            try:
                profile["file"] = path.resolve().relative_to(Path(base_dir).resolve()).as_posix()
            except ValueError:
                pass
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
        raise FileNotFoundError(f"No .csv or .txt files found in {data_dir} or its subfolders")
    return plan_files(files, base_dir=data_dir)

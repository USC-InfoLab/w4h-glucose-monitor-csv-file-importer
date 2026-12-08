"""Local CSV profiling: delimiter, header cleanup and per-column type inference.

Ported from w4h-app's csvProfile.js (buildFileProfile/inferType) so the module owns
its own profiling. Only headers and inferred types are ever needed to build a
mapping — never row values.
"""

import csv
import re
from pathlib import Path

DELIMITERS = [",", "\t", ";"]
PREVIEW_ROWS = 20
# Tolerates a few blanks/typos in real-world CSVs: a type wins when this share of
# the non-empty sample matches it (most specific first).
TYPE_MATCH_THRESHOLD = 0.95
INT4_MAX = 2147483647

# Real Fitbit exports (Fitabase/Kaggle) use US dates: "3/25/2016", "3/12/2016 12:00:00 AM".
_US_DATE_RE = re.compile(r"^\d{1,2}/\d{1,2}/\d{4}$")
_US_DATETIME_RE = re.compile(r"^\d{1,2}/\d{1,2}/\d{4}\s+\d{1,2}:\d{2}(:\d{2})?\s*(AM|PM)?$", re.I)
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ISO_DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2})?")
_INT_RE = re.compile(r"^-?\d+$")
_FLOAT_RE = re.compile(r"^-?\d+(\.\d+)?([eE][+-]?\d+)?$")
_TIME_RE = re.compile(r"^\d{2}:\d{2}(:\d{2})?$")

# Output type names are the ingest endpoint's PG_TYPE_MAP keys, so nothing needs
# normalising later ("time" of day is text; full datetimes are "timestamp").
_TYPE_CANDIDATES = [
    ("integer", lambda v: bool(_INT_RE.match(v))),
    ("double precision", lambda v: bool(_FLOAT_RE.match(v))),
    ("boolean", lambda v: v.lower() in ("true", "false", "t", "f")),
    ("date", lambda v: bool(_ISO_DATE_RE.match(v) or _US_DATE_RE.match(v))),
    ("timestamp", lambda v: bool(_ISO_DATETIME_RE.match(v) or _US_DATETIME_RE.match(v))),
    ("text", lambda v: bool(_TIME_RE.match(v))),  # bare time-of-day, kept as text (ADR-008)
]


def infer_type(values: list[str]) -> str:
    non_empty = [v.strip() for v in values if v is not None and v.strip() != ""]
    if not non_empty:
        return "text"
    for type_name, test in _TYPE_CANDIDATES:
        if sum(1 for v in non_empty if test(v)) / len(non_empty) >= TYPE_MATCH_THRESHOLD:
            # A real Fitbit user id (10 digits) or logId (13-digit epoch ms) overflows int4.
            if type_name == "integer" and any(
                abs(int(v)) > INT4_MAX for v in non_empty if _INT_RE.match(v)
            ):
                return "bigint"
            return type_name
    return "text"


def detect_delimiter(sample: str) -> str:
    """Pick comma, tab, or semicolon from the line with the most separators."""
    best, best_n = ",", -1
    for line in str(sample or "").splitlines()[:40]:
        for d in DELIMITERS:
            n = line.count(d)
            if n > best_n:
                best, best_n = d, n
    return best


def profile_csv(path: Path) -> dict:
    """Header, delimiter and inferred types from the first PREVIEW_ROWS data rows."""
    with Path(path).open(newline="", encoding="utf-8-sig") as f:
        sample = "".join(f.readline() for _ in range(40))
        delimiter = detect_delimiter(sample)
        f.seek(0)
        from .shapes import keep_row, read_header
        reader = csv.reader(f, delimiter=delimiter)
        headers, rows = read_header(reader)
        # Clarity preamble rows are not glucose readings; infer types from rows we will import.
        preview = []
        for row in rows:
            if keep_row(headers, row):
                preview.append(row)
            if len(preview) >= PREVIEW_ROWS:
                break
    inferred = [
        infer_type([row[i] if i < len(row) else "" for row in preview]) for i in range(len(headers))
    ]
    has_values = [
        any(i < len(row) and str(row[i]).strip() for row in preview) for i in range(len(headers))
    ]
    return {
        "name": Path(path).name,
        "delimiter": delimiter,
        "headers": headers,
        "inferred_types": inferred,
        # Per column: any non-empty value in the preview (an empty column's "text" type is a guess).
        "has_values": has_values,
    }

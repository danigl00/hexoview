"""Write the marks out as analysis-ready CSV.

all_annotations.csv   one row per mark, every recording. Rebuilt in full from
                      the database each time, so it is never half-updated.
recordings.csv        one row per imported recording, including the ones with
                      no marks -- the denominator, if you need one.
<recording>.csv       the same columns for a single recording.

Clock columns are wall-clock time in the reporting timezone. The offset is
added in UTC and only then converted, so a recording that crosses the spring or
autumn change still lands on the right wall time.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

from .data import to_local
from .store import Store

COLUMNS = [
    "recording",
    "patient_id",
    "filename",
    "path",
    "recording_start",
    "onset_s",
    "offset_s",
    "duration_s",
    "onset_clock",
    "offset_clock",
    "note",
    "annotation_id",
    "created_at",
]

RECORDING_COLUMNS = [
    "recording",
    "patient_id",
    "filename",
    "path",
    "recording_start",
    "recording_duration_s",
    "sfreq",
    "n_annotations",
    "status",
    "saved_at",
    "last_opened_at",
]


def _clock(start_iso: str, offset_s: float) -> str:
    """Wall-clock timestamp as 'YYYY-MM-DD HH:MM:SS' in the reporting timezone."""
    if not start_iso:
        return ""
    try:
        start = datetime.fromisoformat(start_iso)
    except ValueError:
        return ""
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    instant = start + timedelta(seconds=float(offset_s))
    return to_local(instant).strftime("%Y-%m-%d %H:%M:%S")


def _stamp(iso: str) -> str:
    """Reformat a stored ISO timestamp in the reporting timezone."""
    if not iso:
        return ""
    try:
        return to_local(datetime.fromisoformat(iso)).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return iso


def safe_name(text: str) -> str:
    """A filename that Windows will accept."""
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(text)).strip("_") or "recording"


def _rows(store: Store, recording_id: str | None = None) -> list[dict]:
    recordings = {r["recording_id"]: r for r in store.recordings()}
    anns = (
        store.annotations(recording_id)
        if recording_id
        else store.all_annotations()
    )
    out = []
    for a in anns:
        rid = a.get("recording_id", recording_id)
        rec = recordings.get(rid, {})
        start_iso = rec.get("start_datetime", "") or ""
        out.append(
            {
                "recording": rid,
                "patient_id": rec.get("patient_id", ""),
                "filename": rec.get("filename", ""),
                "path": rec.get("path", ""),
                "recording_start": _stamp(start_iso),
                "onset_s": round(float(a["onset_s"]), 3),
                "offset_s": round(float(a["offset_s"]), 3),
                "duration_s": round(float(a["offset_s"]) - float(a["onset_s"]), 3),
                "onset_clock": _clock(start_iso, a["onset_s"]),
                "offset_clock": _clock(start_iso, a["offset_s"]),
                "note": a["note"] or "",
                "annotation_id": a["id"],
                "created_at": _stamp(a["created_at"]),
            }
        )
    return out


def _frame(rows: list[dict]) -> pd.DataFrame:
    df = pd.DataFrame(rows, columns=COLUMNS)
    if len(df):
        df = df.sort_values(["patient_id", "recording", "onset_s"], ignore_index=True)
    return df


def export_recording(db_path: Path, recording_id: str, out_dir: Path) -> Path:
    """Write one recording's marks. The file is written even if there are none."""
    store = Store(db_path)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{safe_name(recording_id)}_annotations.csv"
    _frame(_rows(store, recording_id)).to_csv(path, index=False)
    return path


def _recording_row(r: dict, counts: dict) -> dict:
    """One row of recordings.csv from a store recording dict."""
    return {
        "recording": r["recording_id"],
        "patient_id": r["patient_id"],
        "filename": r["filename"],
        "path": r["path"],
        "recording_start": _stamp(r["start_datetime"] or ""),
        "recording_duration_s": (
            round(float(r["duration_s"]), 3) if r["duration_s"] else ""
        ),
        "sfreq": r["sfreq"] or "",
        "n_annotations": counts.get(r["recording_id"], 0),
        "status": r.get("status") or "not_started",
        "saved_at": _stamp(r.get("saved_at") or ""),
        "last_opened_at": _stamp(r["last_opened_at"] or ""),
    }


def _write_pair(
    store: Store, out_dir: Path, ann_name: str, rec_name: str,
    include: set[str] | None,
) -> dict[str, Path]:
    """Write an annotations + recordings CSV pair, optionally limited to a set
    of recording ids. `include=None` means every recording."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    ann_rows = [
        row for row in _rows(store)
        if include is None or row["recording"] in include
    ]
    counts = store.counts()
    rec_rows = [
        _recording_row(r, counts)
        for r in store.recordings()
        if include is None or r["recording_id"] in include
    ]

    annotations = _frame(ann_rows)
    recordings = pd.DataFrame(rec_rows, columns=RECORDING_COLUMNS)

    paths = {
        "annotations": out_dir / ann_name,
        "recordings": out_dir / rec_name,
    }
    annotations.to_csv(paths["annotations"], index=False)
    recordings.to_csv(paths["recordings"], index=False)
    return paths


def export_selection(
    db_path: Path, recording_ids, out_dir: Path, label: str = "selection"
) -> dict[str, Path]:
    """Write a filtered CSV pair for a chosen set of recordings.

    Named after the selection (e.g. annotations_reviewed.csv) so a filtered
    export never overwrites the full all_annotations.csv the app keeps current.
    """
    store = Store(db_path)
    include = {str(r) for r in recording_ids}
    tag = safe_name(label)
    return _write_pair(
        store, out_dir,
        ann_name=f"annotations_{tag}.csv",
        rec_name=f"recordings_{tag}.csv",
        include=include,
    )


def export_all(db_path: Path, out_dir: Path) -> dict[str, Path]:
    """Rebuild the two study-wide files (every recording) from the database."""
    store = Store(db_path)
    return _write_pair(
        store, out_dir,
        ann_name="all_annotations.csv",
        rec_name="recordings.csv",
        include=None,
    )
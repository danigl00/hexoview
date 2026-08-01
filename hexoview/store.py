"""SQLite store for imported recordings and their event marks.

One database for the whole team. A recording is identified by its **filename**
(without the .edf), so re-importing the same file -- or the same file after the
folder or drive letter has changed -- finds the marks that were made on it
before.

Two files with the same name in different folders would otherwise be treated as
one recording, which would silently merge two patients' marks. The importer
detects that and gives the second one a suffixed id; see importer.py.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS recordings (
    recording_id   TEXT PRIMARY KEY,   -- filename without .edf
    filename       TEXT NOT NULL,
    path           TEXT NOT NULL,      -- last known location on disk
    patient_id     TEXT DEFAULT '',
    start_datetime TEXT DEFAULT '',    -- EDF meas_date, UTC iso
    duration_s     REAL,
    sfreq          REAL,
    imported_at    TEXT NOT NULL,
    last_opened_at TEXT,
    status         TEXT NOT NULL DEFAULT 'not_started',  -- not_started|in_progress|saved
    saved_at       TEXT
);

CREATE TABLE IF NOT EXISTS annotations (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    recording_id TEXT NOT NULL,
    onset_s      REAL NOT NULL,
    offset_s     REAL NOT NULL,
    note         TEXT DEFAULT '',
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ann ON annotations (recording_id);
CREATE INDEX IF NOT EXISTS idx_rec_path ON recordings (path);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.conn.commit()

    def _migrate(self):
        """Add columns introduced after a database was first created."""
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(recordings)")}
        if "status" not in cols:
            self.conn.execute(
                "ALTER TABLE recordings ADD COLUMN status TEXT NOT NULL "
                "DEFAULT 'not_started'"
            )
        if "saved_at" not in cols:
            self.conn.execute("ALTER TABLE recordings ADD COLUMN saved_at TEXT")

    # -- recordings ----------------------------------------------------------
    def add_recording(
        self, recording_id: str, filename: str, path: str, patient_id: str = "",
        start_datetime: str = "", duration_s=None, sfreq=None,
    ):
        """Register a recording, or refresh what is known about one.

        Re-importing a file that has moved updates its stored location and
        leaves every existing mark attached to it.
        """
        self.conn.execute(
            """INSERT INTO recordings
               (recording_id, filename, path, patient_id, start_datetime,
                duration_s, sfreq, imported_at)
               VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(recording_id) DO UPDATE SET
                 filename=excluded.filename,
                 path=excluded.path,
                 patient_id=CASE WHEN excluded.patient_id != ''
                                 THEN excluded.patient_id
                                 ELSE recordings.patient_id END,
                 start_datetime=CASE WHEN excluded.start_datetime != ''
                                     THEN excluded.start_datetime
                                     ELSE recordings.start_datetime END,
                 duration_s=COALESCE(excluded.duration_s, recordings.duration_s),
                 sfreq=COALESCE(excluded.sfreq, recordings.sfreq)""",
            (
                recording_id, filename, path, patient_id, start_datetime,
                duration_s, sfreq, _now(),
            ),
        )
        self.conn.commit()

    def recording(self, recording_id: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM recordings WHERE recording_id = ?", (recording_id,)
        ).fetchone()
        return dict(row) if row else None

    def recordings(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM recordings ORDER BY patient_id, recording_id"
        ).fetchall()
        return [dict(r) for r in rows]

    def id_for_path(self, path: str) -> str | None:
        """The id a file on disk was imported under, if it already was."""
        row = self.conn.execute(
            "SELECT recording_id FROM recordings WHERE path = ? COLLATE NOCASE",
            (str(path),),
        ).fetchone()
        return row["recording_id"] if row else None

    def touch_opened(self, recording_id: str):
        """Record that a recording was opened, and move it out of 'not_started'.

        Opening is what turns a fresh recording into 'in_progress'. A recording
        already marked 'saved' stays 'saved' until it is edited again.
        """
        self.conn.execute(
            """UPDATE recordings
                  SET last_opened_at = ?,
                      status = CASE WHEN status = 'not_started'
                                    THEN 'in_progress' ELSE status END
                WHERE recording_id = ?""",
            (_now(), recording_id),
        )
        self.conn.commit()

    def set_status(self, recording_id: str, status: str):
        """Set the review status. 'saved' also stamps the time."""
        saved_at = _now() if status == "saved" else None
        self.conn.execute(
            """UPDATE recordings
                  SET status = ?,
                      saved_at = CASE WHEN ? IS NOT NULL THEN ? ELSE saved_at END
                WHERE recording_id = ?""",
            (status, saved_at, saved_at, recording_id),
        )
        self.conn.commit()

    def status_of(self, recording_id: str) -> str:
        row = self.conn.execute(
            "SELECT status FROM recordings WHERE recording_id = ?", (recording_id,)
        ).fetchone()
        return (row["status"] if row else "not_started") or "not_started"

    def mark_in_progress(self, recording_id: str):
        """A fresh edit re-opens a saved recording as in-progress."""
        self.conn.execute(
            """UPDATE recordings SET status = 'in_progress'
                WHERE recording_id = ? AND status = 'saved'""",
            (recording_id,),
        )
        self.conn.commit()

    def remove_recording(self, recording_id: str) -> bool:
        """Drop a recording from the list. Refuses if it carries any marks."""
        if self.count(recording_id):
            return False
        self.conn.execute(
            "DELETE FROM recordings WHERE recording_id = ?", (recording_id,)
        )
        self.conn.commit()
        return True

    # -- annotations ---------------------------------------------------------
    def add_annotation(
        self, recording_id: str, onset_s: float, offset_s: float, note: str = ""
    ) -> int:
        onset_s, offset_s = sorted((float(onset_s), float(offset_s)))
        cur = self.conn.execute(
            """INSERT INTO annotations
               (recording_id, onset_s, offset_s, note, created_at, updated_at)
               VALUES (?,?,?,?,?,?)""",
            (recording_id, onset_s, offset_s, note, _now(), _now()),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def update_annotation(self, ann_id: int, onset_s=None, offset_s=None, note=None):
        row = self.conn.execute(
            "SELECT * FROM annotations WHERE id=?", (ann_id,)
        ).fetchone()
        if row is None:
            return
        onset = float(row["onset_s"] if onset_s is None else onset_s)
        offset = float(row["offset_s"] if offset_s is None else offset_s)
        onset, offset = sorted((onset, offset))
        self.conn.execute(
            "UPDATE annotations SET onset_s=?, offset_s=?, note=?, updated_at=? WHERE id=?",
            (onset, offset, row["note"] if note is None else note, _now(), ann_id),
        )
        self.conn.commit()

    def delete_annotation(self, ann_id: int):
        self.conn.execute("DELETE FROM annotations WHERE id=?", (ann_id,))
        self.conn.commit()

    def annotations(self, recording_id: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM annotations WHERE recording_id=? ORDER BY onset_s",
            (recording_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def all_annotations(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM annotations ORDER BY recording_id, onset_s"
        ).fetchall()
        return [dict(r) for r in rows]

    def count(self, recording_id: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM annotations WHERE recording_id = ?",
            (recording_id,),
        ).fetchone()
        return int(row["n"])

    def counts(self) -> dict[str, int]:
        rows = self.conn.execute(
            "SELECT recording_id, COUNT(*) AS n FROM annotations GROUP BY recording_id"
        ).fetchall()
        return {r["recording_id"]: int(r["n"]) for r in rows}
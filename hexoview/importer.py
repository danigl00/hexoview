"""Turning what you picked in the file browser into rows in the database.

You can select any mix of folders and single .edf files. Folders are searched
all the way down, so pointing at a patient folder or at the whole Hexoskin
drive both work.
"""

from __future__ import annotations

from pathlib import Path

from .data import read_header

# Folder names that describe the file format rather than the patient, so the
# patient number is the folder above them: ...\P042\EDF\night1.edf -> P042
_FORMAT_DIRS = {"edf", "edfs", "export", "exports", "data", "recordings", "raw"}

# EDF writes 'X' in a header field that was left blank
_EMPTY_IDS = {"", "x", "unknown", "none", "n/a", "na"}


def find_edfs(paths) -> list[Path]:
    """Every .edf under the given files and folders, de-duplicated and sorted."""
    found: dict[str, Path] = {}
    for raw in paths:
        p = Path(raw).expanduser()
        try:
            if p.is_dir():
                for f in p.rglob("*"):
                    if f.suffix.lower() == ".edf" and f.is_file():
                        found[str(f.resolve()).lower()] = f.resolve()
            elif p.is_file() and p.suffix.lower() == ".edf":
                found[str(p.resolve()).lower()] = p.resolve()
        except OSError:
            continue  # unreadable folder on a network share
    return sorted(found.values(), key=lambda f: (str(f.parent).lower(), f.name.lower()))


def patient_from_path(path: Path) -> str:
    """Patient number guessed from the folder layout, used when the EDF header
    does not carry one: I:\\...\\Hexoskin\\<p_num>\\EDF\\file.edf -> <p_num>."""
    parent = path.parent
    if parent.name.lower() in _FORMAT_DIRS and parent.parent.name:
        return parent.parent.name
    return parent.name


def resolve_patient(header_id: str, path: Path) -> str:
    """The patient id from the EDF header, falling back to the folder name."""
    header_id = (header_id or "").strip()
    if header_id.lower() in _EMPTY_IDS:
        return patient_from_path(path)
    return header_id


def _unique_id(store, path: Path) -> tuple[str, bool]:
    """The id to file this recording under, and whether the name was taken.

    Normally the filename. If a *different* file has already claimed that name,
    the folder it sits in is appended so the two never share a set of marks.
    """
    stem = path.stem
    existing = store.recording(stem)
    if existing is None or str(existing["path"]).lower() == str(path).lower():
        return stem, False

    candidate = f"{stem}__{patient_from_path(path)}"
    n = 2
    while True:
        other = store.recording(candidate)
        if other is None or str(other["path"]).lower() == str(path).lower():
            return candidate, True
        candidate = f"{stem}__{patient_from_path(path)}_{n}"
        n += 1


def import_paths(store, paths, progress=None) -> dict:
    """Read the header of every EDF found and register it.

    `progress(done, total, name)` is called as it goes, so the dashboard can
    say where it is. Returns a summary for the import log.
    """
    files = find_edfs(paths)
    summary = {
        "added": [], "updated": [], "renamed": [], "failed": [],
        "total": len(files),
    }

    for i, path in enumerate(files, start=1):
        if progress:
            progress(i, len(files), path.name)

        known_id = store.id_for_path(str(path))
        try:
            header = read_header(path)
        except Exception as exc:
            summary["failed"].append((path.name, str(exc)))
            continue

        if known_id:
            rid, renamed = known_id, False
        else:
            rid, renamed = _unique_id(store, path)

        store.add_recording(
            recording_id=rid,
            filename=path.name,
            path=str(path),
            patient_id=resolve_patient(header["patient_id"], path),
            start_datetime=header["start_datetime"],
            duration_s=header["duration_s"],
            sfreq=header["sfreq"],
        )
        (summary["updated"] if known_id else summary["added"]).append(rid)
        if renamed:
            summary["renamed"].append((path.name, rid))

    return summary


def summary_text(summary: dict) -> str:
    """The import log, as markdown."""
    if not summary["total"]:
        return "No .edf files in what you picked. Choose a folder or a file and try again."

    lines = [
        f"**{len(summary['added'])}** new recording(s) added, "
        f"**{len(summary['updated'])}** already imported (refreshed, marks kept)."
    ]
    if summary["updated"]:
        preview = ", ".join(f"`{r}`" for r in summary["updated"][:8])
        more = "" if len(summary["updated"]) <= 8 else f" …and {len(summary['updated']) - 8} more"
        lines.append(f"\nAlready imported: {preview}{more}")
    if summary["renamed"]:
        lines.append(
            "\nTwo files share a name, so the folder was added to tell them apart:"
        )
        lines += [f"- `{name}` &rarr; `{rid}`" for name, rid in summary["renamed"]]
    if summary["failed"]:
        lines.append(f"\n**{len(summary['failed'])}** file(s) could not be read:")
        lines += [f"- `{name}`: {err}" for name, err in summary["failed"][:10]]
        if len(summary["failed"]) > 10:
            lines.append(f"- ...and {len(summary['failed']) - 10} more")
    return "\n".join(lines)
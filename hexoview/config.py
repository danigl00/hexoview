"""Where the viewer keeps its database, cache and exports, and where it looks
for recordings.

The `hexoview run` command sets the storage paths for you. The one setting you
are likely to change is `path_placeholder`: point it at wherever your Hexoskin
recordings live, e.g. a mapped network drive.
"""

from __future__ import annotations

import os
from pathlib import Path

# ---------------------------------------------------------------------------
# Point this at the folder that holds your recordings. It does two things:
#   * the file browser opens here, so the recordings are one click away;
#   * it is offered as the suggested path on the import screen, with a button
#     that fills it into the box for you.
#
# A mapped drive letter (I:\...) or a UNC path (\\server\share\...) both work.
# Leave it as the generic placeholder if you would rather always browse or
# paste by hand. Override at runtime with --start-dir or HEXOVIEW_START_DIR.
# ---------------------------------------------------------------------------
PATH_PLACEHOLDER = Path("path/to/Hexoskin/recordings")


def _path(env: str, default: str) -> Path:
    return Path(os.environ.get(env, default)).expanduser()


def _is_real_dir(text: str) -> bool:
    """True only for a placeholder that has been pointed at a real folder."""
    try:
        return bool(text) and Path(text).expanduser().is_dir()
    except OSError:
        return False


class Config:
    def __init__(self):
        self.db_path = _path("HEXOVIEW_DB", "./data/annotations.sqlite")
        self.cache_dir = _path("HEXOVIEW_CACHE", "./data/cache")
        self.export_dir = _path("HEXOVIEW_EXPORT", "./export")

        # The suggested recordings location, shown on the import screen and used
        # to autofill the path box. Kept as a string so an unmapped drive can
        # still be *suggested* even when it is not reachable right now.
        self.path_placeholder = os.environ.get(
            "HEXOVIEW_START_DIR", PATH_PLACEHOLDER
        )

        # Where the file browser actually opens. If the placeholder points at a
        # real folder, open there; otherwise fall back to home so the browser is
        # never empty.
        self.start_dir = (
            Path(self.path_placeholder).expanduser()
            if _is_real_dir(self.path_placeholder)
            else Path.home()
        )

    def __repr__(self):
        return (
            f"Config(db={self.db_path}, cache={self.cache_dir}, "
            f"export={self.export_dir}, placeholder={self.path_placeholder!r}, "
            f"start_dir={self.start_dir})"
        )


config = Config()
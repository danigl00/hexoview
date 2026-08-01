"""Hexoskin recording viewer.

Launch with:  hexoview run

Open the dashboard, import a folder or a single .edf, and mark events. Marks
are written to the database as you make them and mirrored into export/.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import panel as pn
from bokeh.events import SelectionGeometry, Tap
from bokeh.models import (
    BoxSelectTool,
    ColumnDataSource,
    CustomJS,
    CustomJSTickFormatter,
    PrintfTickFormatter,
    Range1d,
    WheelZoomTool,
)
from bokeh.plotting import figure

from . import CHANNELS, EXPORT_TIMEZONE
from .config import config
from .data import Recording, to_local
from .importer import import_paths, summary_text
from .store import Store

pn.extension("tabulator", notifications=True, sizing_mode="stretch_width")

TRACE = "#16181d"
MARK = "#e8871a"
WINDOW = "#3d5a80"
GRID = "#dfe2e8"

WINDOW_CHOICES = {
    "10 s": 10, "30 s": 30, "1 min": 60, "2 min": 120, "5 min": 300,
    "10 min": 600, "30 min": 1800, "1 h": 3600,
}
PLOT_HEIGHT = 150        # only used when Fit to window is switched off
MIN_LANE = 56
MAX_LANE = 560
AXIS_STRIP = 38          # the time axis lives in its own strip below the lanes


def hms(seconds: float) -> str:
    """Elapsed seconds as HH:MM:SS."""
    seconds = max(float(seconds), 0.0)
    h, rem = divmod(int(seconds), 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


SI_PREFIXES = {"n", "u", "µ", "μ", "m", "c", "d", "k", "M"}
BASE_UNITS = {"V", "A", "g", "s", "m", "Ohm", "ohm", "Hz", "T", "W", "Pa"}


def base_unit(unit: str) -> str:
    """Drop the SI prefix from an EDF physical dimension.

    MNE rescales EDF signals to SI base units when it reads them, so a channel
    the header calls 'uV' arrives as volts. Keeping the header's prefix would
    label a nanovolt reading 'nuV'.
    """
    unit = (unit or "").strip()
    if len(unit) > 1 and unit[0] in SI_PREFIXES and unit[1:] in BASE_UNITS:
        return unit[1:]
    return unit


def eng(value: float, unit: str = "") -> str:
    """Compact number with an SI prefix, e.g. 1.2 mV."""
    value = float(value)
    if not np.isfinite(value) or value == 0:
        return f"0 {unit}".strip()
    prefixes = [(1e-9, "n"), (1e-6, "µ"), (1e-3, "m"), (1, ""), (1e3, "k")]
    scale, prefix = prefixes[0]
    for factor, name in prefixes:
        if abs(value) >= factor:
            scale, prefix = factor, name
    shown = value / scale
    digits = 0 if abs(shown) >= 100 else (1 if abs(shown) >= 10 else 2)
    return f"{shown:.{digits}f} {prefix}{unit}".strip()


def clock_of(start, seconds: float) -> str:
    """Time of day at `seconds` into a recording that began at `start`.

    Time of day only; the date is on the recording header above the plot, where
    it does not have to be re-read on every page.
    """
    from datetime import timedelta

    if start is None:
        return hms(seconds)
    return to_local(start + timedelta(seconds=float(seconds))).strftime("%H:%M:%S")


def stamp(moment) -> str:
    """Full date and time of an instant, in the reporting timezone."""
    if moment is None:
        return "unknown"
    return to_local(moment).strftime("%Y-%m-%d %H:%M:%S")


class ViewerApp:
    def __init__(
        self, store: Store, cache_dir: Path, export_dir: Path | None = None,
        start_dir: Path | None = None, path_placeholder: str = "",
    ):
        self.store = store
        self.cache_dir = Path(cache_dir)
        self.export_dir = Path(export_dir) if export_dir else Path("export")
        self.start_dir = Path(start_dir) if start_dir else Path.home()
        # what to suggest and autofill; may name a drive that is not mapped yet
        self.path_placeholder = str(path_placeholder or "")

        # a drive that is not mapped on this machine would otherwise open an
        # empty browser with nothing to explain it
        self.start_dir_missing = not self.start_dir.is_dir()
        if self.start_dir_missing:
            self.start_dir = Path.home()

        # Panel's FileSelector opens at `directory` and lets you navigate up to
        # (but not above) `root_directory`. So we open *at the recordings
        # folder* -- a small, fast listing, no drilling down through the whole
        # drive -- while still allowing navigation up to the top of the drive if
        # another folder is ever needed. This replaces an earlier approach that
        # opened at the drive root, which made reaching the recordings slow over
        # a network share.
        self.browser_root = self._drive_root(self.start_dir)

        self.rec: Recording | None = None
        self.label: str | None = None
        self.t0 = 0.0
        self.window = 60.0
        self.gains = [1.0] * len(CHANNELS)
        self._export_warned = False

        self._build_import()
        self._build_viewer()

        first = self.viewer if self.store.recordings() else self.import_card
        self.layout = pn.Column(first, sizing_mode="stretch_both")
        if self.store.recordings():
            self.refresh_worklist()

    # ------------------------------------------------------------ small utils
    @staticmethod
    def _drive_root(path: Path) -> str:
        """The top of the drive a path sits on, so the browser can reach every
        folder on it. `I:\\a\\b` -> `I:\\`; `\\\\srv\\share\\x` -> `\\\\srv\\share\\`;
        `/mnt/x/y` -> `/`. Recognises Windows paths even when this runs on Linux,
        so the check is correct wherever the server happens to be."""
        from pathlib import PureWindowsPath

        text = str(path)
        # a drive letter or a UNC share: read it with Windows rules explicitly
        if (len(text) >= 2 and text[1] == ":") or text.startswith("\\\\"):
            anchor = PureWindowsPath(text).anchor
            if anchor:
                return anchor
        try:
            return path.anchor or str(path)
        except Exception:
            return text

    def _notify(self, kind: str, message: str, duration: int = 4000):
        """Toast, when there is a browser session to show it in."""
        try:
            getattr(pn.state.notifications, kind)(message, duration=duration)
        except Exception:
            print(f"[{kind}] {message}")

    # ----------------------------------------------------------------- import
    def _build_import(self):
        # Open on the recordings folder itself so the first listing is small and
        # quick; root_directory is the drive top, the ceiling you can navigate
        # up to. refresh_period is left unset so the browser never re-lists a
        # network share on a timer.
        self.file_browser = pn.widgets.FileSelector(
            directory=str(self.start_dir),
            root_directory=self.browser_root,
            file_pattern="*.edf",
            height=360,
            name="",
        )

        # A real placeholder is worth suggesting and autofilling; the generic
        # "path/to/..." default is not, so hide the suggestion in that case.
        self.has_suggestion = self._looks_like_a_location(self.path_placeholder)

        self.path_input = pn.widgets.TextInput(
            name="Or paste a folder or file path",
            placeholder=self.path_placeholder or "e.g. a folder or a single .edf",
            sizing_mode="stretch_width",
        )
        self.autofill_btn = pn.widgets.Button(
            name="Use suggested path", width=170, visible=self.has_suggestion
        )
        self.autofill_btn.on_click(self._use_suggested_path)

        self.import_btn = pn.widgets.Button(
            name="Import recordings", button_type="primary", width=200
        )
        self.import_btn.on_click(self._do_import)
        self.import_msg = pn.pane.Markdown("", sizing_mode="stretch_width")
        self.to_viewer_btn = pn.widgets.Button(
            name="Go to the viewer", width=200, visible=False
        )
        self.to_viewer_btn.on_click(lambda e: self._show_viewer())

        if self.start_dir_missing and self.has_suggestion:
            note = (
                f"\n\nThe suggested folder (`{self.path_placeholder}`) is not "
                "reachable from this computer right now, so the browser opened in "
                "your home folder instead. Reconnect the drive, or paste a path "
                "below."
            )
        elif self.has_suggestion:
            note = (
                f"\n\nYour recordings folder is set to `{self.path_placeholder}`. "
                "The browser opened there; **Use suggested path** fills it into "
                "the box below."
            )
        else:
            note = (
                "\n\nTip: set your recordings folder once in `hexoview/config.py` "
                "(`PATH_PLACEHOLDER`) and it will open here every time."
            )

        # How Panel's browser navigates trips people up: a single click only
        # selects a folder, it does not open it.
        nav_hint = pn.pane.Markdown(
            "**To open a folder, double-click it** (a single click only selects "
            "it). Use `⬆` in the bar above the list to go up a level, or type a "
            "path in the address bar and press `⬇`. To import, either select "
            "`.edf` files and move them across with the arrows, or just select a "
            "folder and press **Import recordings** below.",
            styles={"font-size": "12px", "color": "#4a4f57"},
            sizing_mode="stretch_width",
        )

        # A reference list of what is already in the database, so it is obvious
        # which recordings have been imported before (re-importing them is
        # harmless — it just refreshes their location and keeps their marks).
        self.imported_table = pn.widgets.Tabulator(
            self._imported_frame(),
            show_index=False, height=200, layout="fit_columns", disabled=True,
            titles={
                "recording": "recording", "patient": "patient",
                "status": "status", "marks": "marks",
            },
        )
        self.imported_panel = pn.Card(
            self.imported_table,
            title="Already imported (0)",
            collapsed=True,
            sizing_mode="stretch_width",
        )

        self.import_card = pn.Column(
            pn.pane.Markdown("## Hexoskin recording viewer"),
            pn.pane.Markdown(
                "Pick the folders or `.edf` files you want to work on and import "
                "them. Folders are searched all the way down, so a patient folder "
                "or the whole drive both work. Files you have imported before keep "
                "the marks you made on them." + note
            ),
            self.file_browser,
            nav_hint,
            pn.Row(self.path_input, self.autofill_btn, sizing_mode="stretch_width"),
            pn.Row(self.import_btn, self.to_viewer_btn),
            self.import_msg,
            self.imported_panel,
            sizing_mode="stretch_width",
            margin=(10, 20),
        )
        self._refresh_imported_panel()

    @staticmethod
    def _looks_like_a_location(text: str) -> bool:
        """Whether a placeholder is a real path worth suggesting, rather than the
        generic 'path/to/...' default shipped in config."""
        text = (text or "").strip()
        if not text:
            return False
        low = text.lower().replace("\\", "/")
        if low.startswith("path/to/"):
            return False
        # a drive letter, a UNC share, an absolute posix path, or a ~ home path
        return (
            (len(text) >= 2 and text[1] == ":")
            or text.startswith("\\\\")
            or text.startswith("/")
            or text.startswith("~")
        )

    def _imported_frame(self):
        """Table of everything currently in the database, for the import screen."""
        counts = self.store.counts()
        rows = [
            {
                "recording": r["recording_id"],
                "patient": r["patient_id"] or "?",
                "status": self._STATUS_TAG.get(
                    r.get("status") or "not_started", "not started"
                ),
                "marks": counts.get(r["recording_id"], 0),
            }
            for r in self.store.recordings()
        ]
        return pd.DataFrame(
            rows, columns=["recording", "patient", "status", "marks"]
        )

    def _refresh_imported_panel(self):
        """Keep the 'Already imported' reference list current."""
        if not hasattr(self, "imported_panel"):
            return
        df = self._imported_frame()
        self.imported_table.value = df
        self.imported_panel.title = f"Already imported ({len(df)})"

    def _use_suggested_path(self, _):
        """Fill the suggested recordings path into the box, ready to import."""
        self.path_input.value = self.path_placeholder
        self._notify("info", "Suggested path filled in. Press Import recordings.",
                     duration=3000)

    def _do_import(self, _):
        picked = list(self.file_browser.value or [])
        typed = (self.path_input.value or "").strip().strip('"')
        if typed:
            picked.append(typed)
        if not picked:
            self.import_msg.object = (
                "Nothing selected yet. Choose a folder or a file in the browser, "
                "or paste a path."
            )
            return

        self.import_btn.loading = True
        self.import_btn.name = "Reading headers…"
        try:
            summary = import_paths(self.store, picked)
            msg = summary_text(summary)
            if self._uncached_count(summary):
                msg += (
                    "\n\nThe first time each recording is opened it is prepared "
                    "for fast scrolling, which takes a minute or two for a full "
                    "night; every open after that is instant. To do this up front "
                    "for everything, run `uv run hexoview precache` in a terminal."
                )
            self.import_msg.object = msg
            self.refresh_worklist()
            self._refresh_imported_panel()
            self._export_all_quiet()
            if self.store.recordings():
                self.to_viewer_btn.visible = True
                if summary["added"] or summary["updated"]:
                    self._show_viewer()
        except Exception as exc:
            self.import_msg.object = f"Import failed: `{exc}`"
        finally:
            self.import_btn.loading = False
            self.import_btn.name = "Import recordings"

    def _cache_for(self, recording_id: str) -> Path:
        """A cache folder unique to one recording.

        `data.py` names its .npy after the EDF's filename, so two different
        files both called `night1.edf` would otherwise share one cache and the
        second would show the first one's signal. Giving each recording its own
        folder, keyed by the id the importer already made unique, keeps them
        apart.
        """
        return self.cache_dir / recording_id

    def _uncached_count(self, summary: dict) -> int:
        """How many just-imported recordings still need their cache built."""
        n = 0
        for rid in summary.get("added", []) + summary.get("updated", []):
            rec = self.store.recording(rid)
            if not rec:
                continue
            stem = Path(rec["path"]).stem
            if not (self._cache_for(rid) / f"{stem}.npy").exists():
                n += 1
        return n

    def _show_import(self, _=None):
        self.to_viewer_btn.visible = bool(self.store.recordings())
        self._refresh_imported_panel()
        self.layout[:] = [self.import_card]

    def _show_viewer(self):
        self.refresh_worklist()
        self.layout[:] = [self.viewer]

    # ----------------------------------------------------------------- viewer
    def _build_viewer(self):
        self.worklist = pn.widgets.Select(name="Recording", options={}, width=260)
        self.status_filter = pn.widgets.Select(
            name="Show", width=260,
            options={
                "All": "all",
                "Not started": "not_started",
                "In progress": "in_progress",
                "Saved": "saved",
                "Not saved (started, unsaved)": "unsaved",
            },
            value="all",
        )
        self.status_filter.param.watch(lambda e: self.refresh_worklist(), "value")
        self.load_btn = pn.widgets.Button(
            name="Open recording", button_type="primary", width=260
        )
        self.import_more_btn = pn.widgets.Button(name="Import more…", width=126)
        self.forget_btn = pn.widgets.Button(name="Remove from list", width=126)
        self.status_md = pn.pane.Markdown("No recording open.", width=260)
        self.load_btn.on_click(self._load_selected)
        self.import_more_btn.on_click(self._show_import)
        self.forget_btn.on_click(self._forget_selected)

        self.info = pn.pane.HTML("", sizing_mode="stretch_width", height=44)

        self.win_select = pn.widgets.Select(
            name="Page length", options=list(WINDOW_CHOICES), value="1 min", width=110
        )
        self.win_select.param.watch(self._on_window_change, "value")

        self.pos_slider = pn.widgets.FloatSlider(
            name="Position", start=0, end=1, value=0, step=1, format="0.0",
            show_value=False,
        )
        self.pos_slider.param.watch(self._on_slider, "value_throttled")

        self.btn_back = pn.widgets.Button(
            name="◀ page", width=80, css_classes=["kb-prev"]
        )
        self.btn_fwd = pn.widgets.Button(
            name="page ▶", width=80, css_classes=["kb-next"]
        )
        self.btn_back.on_click(lambda e: self._step(-1.0))
        self.btn_fwd.on_click(lambda e: self._step(1.0))
        self.btn_back_s = pn.widgets.Button(name="◀", width=44, css_classes=["kb-prevs"])
        self.btn_fwd_s = pn.widgets.Button(name="▶", width=44, css_classes=["kb-nexts"])
        self.btn_back_s.on_click(lambda e: self._step(-0.2))
        self.btn_fwd_s.on_click(lambda e: self._step(0.2))

        self.clock = pn.pane.HTML("", width=230)

        self.fit_window = pn.widgets.Checkbox(name="Fit to window", value=True)
        self.fit_window.param.watch(self._on_fit_toggle, "value")
        self.lane_height = pn.widgets.IntSlider(
            name="Lane height", start=MIN_LANE, end=MAX_LANE, step=10,
            value=PLOT_HEIGHT, width=140, disabled=True,
        )
        self.lane_height.param.watch(self._on_lane_height, "value_throttled")

        self.autocenter = pn.widgets.Checkbox(name="Auto-centre", value=True)
        self.autocenter.param.watch(self._on_autocenter_toggle, "value")

        self.reset_scale_btn = pn.widgets.Button(name="Reset scale", width=100)
        self.reset_scale_btn.on_click(self._reset_scale)

        self.mark_btn = pn.widgets.Button(
            name="Mark whole page as event", button_type="warning", width=210
        )
        self.mark_btn.on_click(lambda e: self._add_mark(self.t0, self.t0 + self.window))

        # Save markings: records this recording as reviewed/'saved' without it
        # meaning anything more than "I am done with this one for now". Marks are
        # already in the database the moment they are made; this is the status
        # flag, so the worklist can tell saved from in-progress.
        self.save_btn = pn.widgets.Button(
            name="Save markings", button_type="success", width=260, disabled=True
        )
        self.save_btn.on_click(self._save_markings)
        self.reopen_btn = pn.widgets.Button(
            name="Reopen for editing", width=260, visible=False
        )
        self.reopen_btn.on_click(self._reopen)
        self.rec_status = pn.pane.HTML("", width=260)

        self.export_one_btn = pn.widgets.Button(
            name="Export this recording", button_type="success", width=126
        )
        self.export_one_btn.on_click(self._export_one)
        self.export_open_btn = pn.widgets.Button(
            name="Export…", button_type="success", width=126
        )
        self.export_open_btn.on_click(self._open_export_modal)
        self.download_row = pn.Row()
        self.export_msg = pn.pane.Markdown("", width=260)

        # --- export modal (built once, shown on demand) ---------------------
        # The running selection is a set of recording ids that persists as the
        # filter changes, so you can filter one patient, tick some, filter
        # another, and add more without losing the first lot.
        self._export_selection: set[str] = set()
        self.export_all_check = pn.widgets.Checkbox(
            name="Export everything (ignore the ticks below)", value=True
        )
        self.export_search = pn.widgets.TextInput(
            name="", placeholder="filter by recording or patient…",
            sizing_mode="stretch_width",
        )
        self.export_status_filter = pn.widgets.Select(
            name="Status", width=180,
            options={
                "Any": "all", "Not started": "not_started",
                "In progress": "in_progress", "Saved": "saved",
                "Not saved": "unsaved",
            },
            value="all",
        )
        self.export_select_shown = pn.widgets.Button(name="Select all shown", width=140)
        self.export_clear = pn.widgets.Button(name="Clear selection", width=140)
        self.export_pick = pn.widgets.CheckBoxGroup(
            name="", options={}, value=[], inline=False,
        )
        self.export_count_md = pn.pane.Markdown("", sizing_mode="stretch_width")
        self.export_confirm_btn = pn.widgets.Button(
            name="Export", button_type="success", width=120
        )
        self.export_cancel_btn = pn.widgets.Button(name="Cancel", width=120)

        self.export_all_check.param.watch(self._on_export_all_check, "value")
        self.export_search.param.watch(lambda e: self._refresh_export_pick(), "value")
        self.export_status_filter.param.watch(
            lambda e: self._refresh_export_pick(), "value"
        )
        self.export_pick.param.watch(self._on_export_pick_change, "value")
        self.export_select_shown.on_click(self._export_select_shown)
        self.export_clear.on_click(self._export_clear_selection)
        self.export_confirm_btn.on_click(self._export_selected)
        self.export_cancel_btn.on_click(lambda e: self._close_export_modal())
        self.export_modal = self._build_export_modal()

        self.exit_btn = pn.widgets.Button(
            name="Save all and close", button_type="primary", width=260
        )
        self.exit_btn.on_click(self._save_and_close)

        self.table = pn.widgets.Tabulator(
            self._empty_table(),
            hidden_columns=["id", "onset_s", "offset_s"],
            editors={
                "start": None, "end": None, "dur": None,
                "note": {"type": "input"},
            },
            titles={
                "start": "start", "end": "end", "dur": "dur (s)", "note": "note",
            },
            widths={"start": 76, "end": 76, "dur": 58},
            selectable=1, show_index=False, height=220, layout="fit_columns",
        )
        self.table.on_edit(self._on_table_edit)
        self.table.param.watch(self._on_row_select, "selection")

        # exact boundaries are adjusted here rather than in the table, so the
        # table itself stays narrow enough to read
        self.onset_input = pn.widgets.FloatInput(
            name="onset (s)", width=86, step=0.5, disabled=True
        )
        self.offset_input = pn.widgets.FloatInput(
            name="offset (s)", width=86, step=0.5, disabled=True
        )
        self.apply_btn = pn.widgets.Button(name="Apply", width=76, disabled=True)
        self.apply_btn.on_click(self._apply_edit)

        self.goto_btn = pn.widgets.Button(name="Go to mark", width=124)
        self.del_btn = pn.widgets.Button(name="Delete mark", width=124)
        self.goto_btn.on_click(self._goto_selected)
        self.del_btn.on_click(self._delete_selected)

        # A reliable bridge for drag-to-mark. The BoxSelectTool's
        # SelectionGeometry event, delivered to Python over the websocket, has
        # proven flaky depending on how the app is served. Instead each figure
        # gets a CustomJS that writes the dragged span into a shared
        # ColumnDataSource; a server-side on_change on that source then creates
        # the mark. ColumnDataSource change callbacks are delivered reliably in a
        # served Panel app, so this works regardless of serving context.
        self.drag_src = ColumnDataSource(dict(onset=[], offset=[], seq=[]))
        self.drag_src.on_change("data", self._on_drag_data)

        self._build_figures()

        sidebar = pn.Column(
            pn.pane.Markdown("### Recordings"),
            self.status_filter,
            self.worklist,
            self.load_btn,
            pn.Row(self.import_more_btn, self.forget_btn),
            self.status_md,
            pn.layout.Divider(),
            pn.pane.Markdown("### Marks on this recording"),
            self.rec_status,
            self.table,
            pn.Row(self.goto_btn, self.del_btn),
            pn.Row(self.onset_input, self.offset_input, self.apply_btn, margin=(4, 0)),
            self.save_btn,
            self.reopen_btn,
            pn.layout.Divider(),
            pn.pane.Markdown("### Export"),
            pn.Row(self.export_one_btn, self.export_open_btn),
            self.export_msg,
            self.download_row,
            pn.layout.Divider(),
            self.exit_btn,
            pn.pane.Markdown(
                "**Marking** — drag left-to-right anywhere on a trace to mark an "
                "event. Select a row and use the onset/offset boxes to adjust it "
                "exactly. Marks are saved to the database as you make them; "
                "**Save markings** flags the recording as done so you can tell it "
                "apart from ones still in progress.\n\n"
                "**Scale** — scroll inside a channel to zoom it vertically, `▲` `▼` to "
                "move it up and down, `+` `−` to zoom in steps. The figure under "
                "each channel name is the half-height of that lane.\n\n"
                "**Lane size** — drag the bottom edge of any channel to make it "
                "taller, or use the lane height slider for all six.\n\n"
                "**Keys** — `←` `→` page, `Shift+←` `Shift+→` nudge.",
                styles={"font-size": "12px", "color": "#4a4f57"},
            ),
            width=300,
        )

        controls = pn.Row(
            self.btn_back, self.btn_back_s, self.btn_fwd_s, self.btn_fwd,
            pn.Spacer(width=16), self.win_select,
            pn.Spacer(width=16), self.clock,
            pn.Spacer(width=16), self.reset_scale_btn,
            pn.Spacer(width=16),
            pn.Column(self.autocenter, self.fit_window, margin=0, width=130),
            self.lane_height,
            pn.Spacer(width=16), self.mark_btn,
            sizing_mode="stretch_width",
        )

        self.plot_area = pn.Column(
            self.info,
            controls,
            self.pos_slider,
            self.overview_pane,
            *self.channel_rows,
            pn.Row(
                pn.Spacer(width=92),
                self.axis_pane,
                sizing_mode="stretch_width",
                height=AXIS_STRIP,
                margin=0,
            ),
            sizing_mode="stretch_both",
        )
        self.viewer = pn.Row(
            sidebar,
            pn.Column(
                self.plot_area, self._keyboard_hook(), sizing_mode="stretch_both"
            ),
            sizing_mode="stretch_both",
        )

    def _empty_table(self):
        return pd.DataFrame(
            columns=["id", "start", "end", "onset_s", "offset_s", "dur", "note"]
        )

    # ---------------------------------------------------------------- figures
    def _build_figures(self):
        # Every figure gets its own Bokeh models. A single ColumnDataSource or
        # Range1d shared across figures that live in separate panes belongs to
        # only one of them, so updates reach some plots and not others and stale
        # marks survive a recording change. Six cheap copies, kept in step by
        # hand, behave predictably.
        self.mark_sources = []
        self.x_ranges = []
        self.scale_labels = []
        self.lanes = []
        self.pan_buttons = []
        self.sources, self.figs, self.y_ranges = [], [], []
        self.mark_bands = []
        self.channel_rows = []

        for i, name in enumerate(CHANNELS):
            src = ColumnDataSource(dict(x=[], y=[]))
            mark_src = ColumnDataSource(dict(left=[], right=[]))
            x_range = Range1d(0, 60)
            y_range = Range1d(-1, 1)
            fig = figure(
                sizing_mode="stretch_both",
                x_range=x_range, y_range=y_range,
                tools="", toolbar_location=None, output_backend="webgl",
                min_border_left=8, min_border_right=8,
                min_border_top=2, min_border_bottom=2,
            )
            box = BoxSelectTool(dimensions="width", persistent=False)
            # scrolling inside a lane zooms it vertically, which is how you get
            # at a channel whose excursions run off the top and bottom
            wheel = WheelZoomTool(dimensions="height")
            fig.add_tools(box, wheel)
            fig.toolbar.active_drag = box
            fig.toolbar.active_scroll = wheel
            # Primary path: a CustomJS writes the dragged span into the shared
            # drag source, which Python watches. Runs entirely client-side up to
            # the data change, so it does not depend on Bokeh event delivery.
            fig.js_on_event(
                SelectionGeometry,
                CustomJS(
                    args=dict(src=self.drag_src),
                    code="""
                        const g = cb_obj.geometry;
                        if (!cb_obj.final || g == null) { return; }
                        if (g.x0 == null || g.x1 == null) { return; }
                        const lo = Math.min(g.x0, g.x1);
                        const hi = Math.max(g.x0, g.x1);
                        if (hi - lo < 0.02) { return; }
                        // bump a sequence number so identical spans still
                        // register as a change
                        const seq = (src.data['seq'][0] || 0) + 1;
                        src.data = {onset: [lo], offset: [hi], seq: [seq]};
                        src.change.emit();
                    """,
                ),
            )
            # Fallback path: the Python-side event, in case JS args binding is
            # unavailable. Harmless if both fire — a tiny debounce in the handler
            # collapses duplicates.
            fig.on_event(SelectionGeometry, self._on_drag_select)

            # top/bottom are set per channel in _apply_y_ranges once a recording
            # is loaded. They must stay near the channel's own amplitude: a huge
            # constant loses all precision in the WebGL float32 transform and the
            # band silently fails to draw on low-amplitude channels.
            band = fig.quad(
                left="left", right="right", top=1.0, bottom=-1.0,
                source=mark_src, fill_color=MARK, fill_alpha=0.22,
                line_color=MARK, line_width=1, level="underlay",
            )
            self.mark_bands.append(band)
            fig.line("x", "y", source=src, line_width=1, line_color=TRACE)

            # Attach the shared drag source to an invisible glyph on the first
            # figure. A ColumnDataSource only syncs to the server (firing our
            # on_change) when it is part of a rendered glyph; this off-screen
            # marker gives it that attachment without drawing anything.
            if i == 0:
                fig.scatter(
                    x="onset", y="offset", source=self.drag_src,
                    size=0, fill_alpha=0, line_alpha=0,
                )

            fig.yaxis.visible = True
            fig.yaxis.ticker.desired_num_ticks = 3
            fig.yaxis.formatter = PrintfTickFormatter(format="%.3g")
            fig.yaxis.axis_line_color = None
            fig.yaxis.major_tick_line_color = GRID
            fig.yaxis.minor_tick_line_color = None
            fig.ygrid.visible = False
            fig.xgrid.grid_line_color = GRID
            fig.xaxis.visible = False
            fig.background_fill_color = "#ffffff"
            fig.border_fill_color = None
            fig.outline_line_color = GRID
            fig.min_border_left = 58

            up = pn.widgets.Button(name="+", width=30, height=22, margin=(0, 2))
            down = pn.widgets.Button(name="−", width=30, height=22, margin=(0, 2))
            up.on_click(lambda e, i=i: self._zoom(i, 2.0))
            down.on_click(lambda e, i=i: self._zoom(i, 0.5))
            shift_up = pn.widgets.Button(name="▲", width=30, height=22, margin=(0, 2))
            shift_dn = pn.widgets.Button(name="▼", width=30, height=22, margin=(0, 2))
            shift_up.on_click(lambda e, i=i: self._pan(i, 0.25))
            shift_dn.on_click(lambda e, i=i: self._pan(i, -0.25))
            shift_up.disabled = True     # auto-centre is on by default
            shift_dn.disabled = True
            self.pan_buttons.append((shift_up, shift_dn))

            scale_label = pn.pane.HTML("", width=88, height=16, margin=(0, 0, 0, 4))
            self.scale_labels.append(scale_label)

            side = pn.Column(
                pn.pane.HTML(
                    f"<div style='font:600 11px system-ui;color:#16181d'>{name}</div>",
                    height=16, margin=(2, 0, 0, 4),
                ),
                scale_label,
                pn.Row(down, up, margin=0),
                pn.Row(shift_dn, shift_up, margin=0),
                width=92, margin=0,
            )

            plot_pane = pn.pane.Bokeh(fig, sizing_mode="stretch_width")
            # CSS resize handle: drag the bottom edge of a lane to make a
            # channel taller
            lane = pn.Column(
                plot_pane,
                sizing_mode="stretch_both",
                margin=0,
                styles={
                    "overflow": "hidden",
                    "min-height": f"{MIN_LANE}px",
                    "border-bottom": f"1px solid {GRID}",
                },
            )
            self.lanes.append(lane)

            self.sources.append(src)
            self.mark_sources.append(mark_src)
            self.x_ranges.append(x_range)
            self.figs.append(fig)
            self.y_ranges.append(y_range)
            self.channel_rows.append(
                pn.Row(
                    side, lane, sizing_mode="stretch_both", margin=0,
                    # Equal flex on every row so the six always divide the height
                    # evenly. Without an explicit basis and floor, the flex
                    # resolver can occasionally give one row all the height and
                    # collapse the rest into a single lane.
                    styles={
                        "flex": "1 1 0",
                        "min-height": f"{MIN_LANE}px",
                    },
                )
            )

        # whole-recording position strip
        self.ov_marks = ColumnDataSource(dict(left=[], right=[]))
        self.ov_window = ColumnDataSource(dict(left=[0], right=[60]))
        ov = figure(
            height=46, sizing_mode="stretch_width", tools="tap",
            toolbar_location=None, y_range=Range1d(0, 1), x_range=Range1d(0, 1),
            min_border_left=8, min_border_right=8, min_border_top=2,
            min_border_bottom=2,
        )
        ov.quad(left="left", right="right", top=1, bottom=0, source=self.ov_window,
                fill_color=WINDOW, fill_alpha=0.18, line_color=WINDOW)
        ov.quad(left="left", right="right", top=1, bottom=0, source=self.ov_marks,
                fill_color=MARK, fill_alpha=0.95, line_color=MARK)
        ov.yaxis.visible = False
        ov.ygrid.visible = False
        ov.xgrid.visible = False
        ov.background_fill_color = "#f2f3f5"
        ov.border_fill_color = None
        ov.outline_line_color = GRID
        ov.on_event(Tap, self._on_overview_tap)
        self.overview = ov
        self.overview_pane = pn.pane.Bokeh(ov, sizing_mode="stretch_width")

        # The time axis gets its own strip so all six channel lanes stay exactly
        # the same height; otherwise the bottom one loses ~36 px to the axis and
        # its trace is visibly smaller than the rest.
        axis_range = Range1d(0, 60)
        axis_fig = figure(
            height=AXIS_STRIP, sizing_mode="stretch_width",
            x_range=axis_range, y_range=Range1d(0, 1),
            tools="", toolbar_location=None,
            min_border_left=58, min_border_right=8,
            min_border_top=0, min_border_bottom=0,
        )
        axis_fig.yaxis.visible = False
        axis_fig.ygrid.visible = False
        axis_fig.xgrid.visible = False
        axis_fig.background_fill_color = None
        axis_fig.border_fill_color = None
        axis_fig.outline_line_color = None
        axis_fig.xaxis.axis_label = "time of day"
        self.axis_range = axis_range
        self.axis_fig = axis_fig
        self.axis_pane = pn.pane.Bokeh(axis_fig, sizing_mode="stretch_width")
        self.x_ranges.append(axis_range)

    def _keyboard_hook(self):
        return pn.pane.HTML(
            """
<script>
(function () {
  if (window.__hexoKeys) return;
  window.__hexoKeys = true;
  const click = (cls) => {
    const el = document.querySelector('.' + cls + ' button, button.' + cls);
    if (el) el.click();
  };
  document.addEventListener('keydown', (e) => {
    const t = e.target.tagName;
    if (t === 'INPUT' || t === 'TEXTAREA' || e.metaKey || e.ctrlKey) return;
    if (e.key === 'ArrowLeft')  { click(e.shiftKey ? 'kb-prevs' : 'kb-prev'); }
    else if (e.key === 'ArrowRight') { click(e.shiftKey ? 'kb-nexts' : 'kb-next'); }
    else return;
    e.preventDefault();
  });
})();
</script>""",
            height=0, margin=0,
        )

    # ------------------------------------------------------------- navigation
    _STATUS_TAG = {
        "not_started": "not started",
        "in_progress": "in progress",
        "saved": "saved",
    }

    def refresh_worklist(self):
        rows = self.store.recordings()
        counts = self.store.counts()
        want = self.status_filter.value if hasattr(self, "status_filter") else "all"

        def keep_row(r) -> bool:
            st = r.get("status") or "not_started"
            if want == "all":
                return True
            if want == "unsaved":
                return st in ("not_started", "in_progress")
            return st == want

        shown = [r for r in rows if keep_row(r)]
        options = {}
        for r in shown:
            rid = r["recording_id"]
            n = counts.get(rid, 0)
            who = r["patient_id"] or "?"
            marks = "no marks" if not n else f"{n} mark{'s' if n > 1 else ''}"
            tag = self._STATUS_TAG.get(r.get("status") or "not_started", "")
            options[f"[{tag}]  {rid}  ·  {who}  ·  {marks}"] = rid
        keep = self.worklist.value
        self.worklist.options = options
        if keep in options.values():
            self.worklist.value = keep

        # a one-line tally so the counts are visible without opening each one
        tally = {"not_started": 0, "in_progress": 0, "saved": 0}
        for r in rows:
            tally[r.get("status") or "not_started"] = (
                tally.get(r.get("status") or "not_started", 0) + 1
            )
        summary = (
            f"**{len(rows)}** imported — {tally['saved']} saved, "
            f"{tally['in_progress']} in progress, {tally['not_started']} not started."
            if rows
            else "Nothing imported yet."
        )
        if want != "all":
            summary += f"  Showing **{len(shown)}**."
        if not self.label:
            self.status_md.object = summary
        else:
            self.status_md.object = summary

    def _clear_plots(self):
        """Blank every trace, band and table entry.

        Called before a new recording is loaded so nothing from the previous one
        can survive if the new load is slow or fails partway.
        """
        empty = dict(x=[], y=[])
        for src in self.sources:
            src.data = dict(empty)
        for mark_src in self.mark_sources:
            mark_src.data = dict(left=[], right=[])
        self.ov_marks.data = dict(left=[], right=[])
        self.ov_window.data = dict(left=[0], right=[0])
        self.table.selection = []
        self.table.value = self._empty_table()
        self.download_row[:] = []
        self.export_msg.object = ""

    def _load_selected(self, _):
        label = self.worklist.value
        if not label:
            return
        row = self.store.recording(label)
        if row is None:
            self._notify("error", f"{label} is no longer in the list.")
            return
        path = Path(row["path"])
        rec_cache = self._cache_for(label)

        first_time = not (rec_cache / f"{path.stem}.npy").exists()
        self.load_btn.loading = True
        self.load_btn.name = (
            "Preparing (first time is slower)…" if first_time else "Opening…"
        )
        try:
            self.rec = None
            self.label = None
            self._clear_plots()

            if not path.exists():
                raise FileNotFoundError(
                    f"{path} is not reachable. Reconnect the drive, or import the "
                    "file again from its new location."
                )
            self.rec = Recording(path, rec_cache)
            self.label = label
            self.store.touch_opened(label)
            self.gains = [1.0] * len(CHANNELS)
            self.t0 = 0.0
            self.pos_slider.end = max(self.rec.duration_s - self.window, 1.0)
            self.pos_slider.value = 0.0
            self.overview.x_range.start = 0
            self.overview.x_range.end = self.rec.duration_s
            self._apply_y_ranges()
            self._apply_time_axis()
            self._update_info(row)
            self._refresh_table()
            self._redraw()
            self._update_rec_status()
            self.refresh_worklist()
            self.status_md.object = (
                f"**{label}** open — {hms(self.rec.duration_s)} of recording."
            )
            self._notify(
                "success", f"{label} open — {hms(self.rec.duration_s)} of recording"
            )
        except Exception as exc:
            self._notify("error", f"Could not open {label}: {exc}", duration=8000)
            self.status_md.object = f"Could not open **{label}**."
        finally:
            self.load_btn.loading = False
            self.load_btn.name = "Open recording"

    def _update_info(self, row: dict):
        start = stamp(self.rec.start_datetime) if self.rec else "unknown"
        dur = hms(self.rec.duration_s) if self.rec else ""
        self.info.object = (
            "<div style='padding:6px 10px;background:#eef1f6;border-radius:6px;"
            "border:1px solid #dfe2e8;display:flex;gap:26px;align-items:baseline'>"
            "<div><span style='font:11px system-ui;color:#6b7280'>patient</span> "
            f"<span style='font:600 14px system-ui;color:#16181d'>"
            f"{row['patient_id'] or '?'}</span></div>"
            "<div><span style='font:11px system-ui;color:#6b7280'>file</span> "
            f"<span style='font:12px ui-monospace,monospace;color:#16181d'>"
            f"{row['filename']}</span></div>"
            "<div><span style='font:11px system-ui;color:#6b7280'>starts</span> "
            f"<span style='font:12px ui-monospace,monospace;color:#16181d'>"
            f"{start}</span></div>"
            "<div><span style='font:11px system-ui;color:#6b7280'>length</span> "
            f"<span style='font:12px ui-monospace,monospace;color:#16181d'>"
            f"{dur}</span></div>"
            "</div>"
        )

    def _forget_selected(self, _):
        """Take a recording off the list. Anything with marks stays put."""
        label = self.worklist.value
        if not label:
            return
        if label == self.label:
            self._notify("warning", "Close this recording before removing it.")
            return
        if self.store.remove_recording(label):
            self.refresh_worklist()
            self._export_all_quiet()
            self._notify("info", f"{label} removed from the list.")
        else:
            self._notify(
                "warning",
                f"{label} has marks on it, so it stays in the list.",
                duration=6000,
            )

    def _step(self, pages: float):
        if not self.rec:
            return
        self._set_t0(self.t0 + pages * self.window)

    def _set_t0(self, t0: float):
        limit = max(self.rec.duration_s - self.window, 0.0)
        self.t0 = float(np.clip(t0, 0.0, limit))
        self.pos_slider.param.update(end=max(limit, 1.0), value=self.t0)
        self._redraw()

    def _on_slider(self, event):
        if self.rec and abs(event.new - self.t0) > 1e-6:
            self.t0 = float(event.new)
            self._redraw()

    def _on_window_change(self, event):
        self.window = float(WINDOW_CHOICES[event.new])
        if self.rec:
            self.pos_slider.step = max(self.window / 20, 0.1)
            self._set_t0(self.t0)

    def _on_overview_tap(self, event):
        if self.rec:
            self._set_t0(float(event.x) - self.window / 2)

    def _on_fit_toggle(self, event):
        """Share the window height between the six lanes, or use a fixed size."""
        fit = bool(event.new)
        self.lane_height.disabled = fit
        for lane, row in zip(self.lanes, self.channel_rows):
            if fit:
                lane.height = None
                lane.sizing_mode = "stretch_both"
                row.sizing_mode = "stretch_both"
                row.height = None
                # equal share of the height, with a floor, so lanes never
                # collapse into one
                row.styles = {"flex": "1 1 0", "min-height": f"{MIN_LANE}px"}
            else:
                lane.sizing_mode = "stretch_width"
                lane.height = int(self.lane_height.value)
                row.sizing_mode = "stretch_width"
                row.height = int(self.lane_height.value)
                # fixed height takes over; drop the flex basis so it is honoured
                row.styles = {"min-height": f"{MIN_LANE}px"}
        self.plot_area.sizing_mode = "stretch_both" if fit else "stretch_width"

    def _on_lane_height(self, event):
        """Fixed lane height, used when Fit to window is off."""
        if self.fit_window.value:
            return
        for lane, row in zip(self.lanes, self.channel_rows):
            lane.height = int(event.new)
            row.height = int(event.new)

    def _on_autocenter_toggle(self, event):
        """Panning by hand only makes sense when auto-centring is off."""
        on = bool(event.new)
        for up, down in self.pan_buttons:
            up.disabled = on
            down.disabled = on
        if self.rec:
            self._redraw()

    def _reset_scale(self, _=None):
        """Back to the recording-wide default scale."""
        if not self.rec:
            return
        self.rec.baseline = self.rec.default_baseline()
        self.gains = [1.0] * len(CHANNELS)
        self._apply_y_ranges()

    def _view(self, idx: int) -> tuple[float, float]:
        """Current centre and half-height of one lane, as displayed."""
        y = self.y_ranges[idx]
        start, end = y.start, y.end
        if start is None or end is None or not np.isfinite(end - start):
            base = self.rec.baseline[idx] if self.rec else {"center": 0, "span": 1}
            return base["center"], base["span"] / 2
        return (start + end) / 2, (end - start) / 2

    def _zoom(self, idx: int, factor: float):
        """Vertical zoom, relative to what is on screen now."""
        if not self.rec:
            return
        center, half = self._view(idx)
        half = float(np.clip(half / factor, 1e-12, 1e12))
        self.y_ranges[idx].start = center - half
        self.y_ranges[idx].end = center + half
        self._update_scale_label(idx)

    def _pan(self, idx: int, fraction: float):
        """Shift one lane up or down without changing its zoom."""
        if not self.rec:
            return
        center, half = self._view(idx)
        center += fraction * half * 2
        self.y_ranges[idx].start = center - half
        self.y_ranges[idx].end = center + half
        self._update_scale_label(idx)

    def _update_scale_label(self, idx: int):
        """Show the full height of a lane in the channel's own units."""
        if not self.rec:
            self.scale_labels[idx].object = ""
            return
        _, half = self._view(idx)
        unit = base_unit(self.rec.units[idx] if idx < len(self.rec.units) else "")
        self.scale_labels[idx].object = (
            "<div style='font:10px ui-monospace,monospace;color:#6b7280'>"
            f"± {eng(half, unit)}</div>"
        )

    def _apply_y_ranges(self):
        if not self.rec:
            return
        for i, base in enumerate(self.rec.baseline):
            half = (base["span"] / 2) / self.gains[i]
            self.y_ranges[i].start = base["center"] - half
            self.y_ranges[i].end = base["center"] + half
            # wide enough to fill the plot at any gain, small enough to stay
            # precise in float32
            reach = base["span"] * 100
            self.mark_bands[i].glyph.top = base["center"] + reach
            self.mark_bands[i].glyph.bottom = base["center"] - reach
            self._update_scale_label(i)

    # ----------------------------------------------------------------- render
    def _redraw(self):
        if not self.rec:
            return
        t1 = self.t0 + self.window
        for src, (x, y) in zip(self.sources, self.rec.get_window(self.t0, t1)):
            src.data = dict(x=x, y=y)

        # Keep every trace sitting in the middle of its lane. The span is left
        # alone, so sensitivity stays comparable between pages and between
        # channels; only the offset follows the signal. Without this, slow
        # baseline wander pushes traces out of view and you have to keep
        # panning.
        if self.autocenter.value:
            for i, med in enumerate(self.rec.window_medians(self.t0, t1)):
                _, half = self._view(i)
                self.y_ranges[i].start = float(med) - half
                self.y_ranges[i].end = float(med) + half
                self.mark_bands[i].glyph.top = float(med) + half * 200
                self.mark_bands[i].glyph.bottom = float(med) - half * 200
        for x_range in self.x_ranges:
            x_range.start, x_range.end = self.t0, t1
        self.ov_window.data = dict(left=[self.t0], right=[t1])
        self.clock.object = (
            "<div style='font:600 13px ui-monospace,monospace;color:#16181d'>"
            f"{self._fmt(self.t0)} – {self._fmt(t1)}</div>"
            "<div style='font:11px system-ui;color:#6b7280'>"
            f"{hms(self.t0)} into {hms(self.rec.duration_s)}</div>"
        )

    def _fmt(self, seconds: float) -> str:
        """Time label: time of day, or elapsed if the EDF carries no start."""
        if self.rec is not None:
            return clock_of(self.rec.start_datetime, seconds)
        return hms(seconds)

    def _apply_time_axis(self):
        """Label the shared x axis as time of day, keeping the data in seconds.

        Formatting goes through Intl with the reporting timezone named, so the
        labels are right whatever the machine's clock is set to, and stay right
        across a daylight-saving change in the middle of a recording.
        """
        axis = self.axis_fig.xaxis
        start = self.rec.start_datetime if self.rec else None
        if start is not None:
            axis.formatter = CustomJSTickFormatter(
                args=dict(t0=start.timestamp(), tz=EXPORT_TIMEZONE),
                code="""
                    const d = new Date((t0 + tick) * 1000);
                    try {
                        return new Intl.DateTimeFormat('en-GB', {
                            timeZone: tz, hour: '2-digit', minute: '2-digit',
                            second: '2-digit', hour12: false,
                        }).format(d);
                    } catch (e) {
                        const p = (n) => String(n).padStart(2, '0');
                        return p(d.getHours()) + ':' + p(d.getMinutes())
                               + ':' + p(d.getSeconds());
                    }
                """,
            )
            axis.axis_label = "time of day"
        else:
            axis.formatter = PrintfTickFormatter(format="%.0f")
            axis.axis_label = "elapsed time (s)"

    def _refresh_table(self):
        anns = self.store.annotations(self.label)
        df = pd.DataFrame(
            [
                {
                    "id": a["id"],
                    "start": self._fmt(a["onset_s"]),
                    "end": self._fmt(a["offset_s"]),
                    "onset_s": round(a["onset_s"], 1),
                    "offset_s": round(a["offset_s"], 1),
                    "dur": round(a["offset_s"] - a["onset_s"], 1),
                    "note": a["note"] or "",
                }
                for a in anns
            ]
        )
        self.table.value = df if len(df) else self._empty_table()
        self._on_row_select()
        bands = dict(
            left=[a["onset_s"] for a in anns], right=[a["offset_s"] for a in anns]
        )
        for mark_src in self.mark_sources:
            mark_src.data = dict(bands)
        tick = self.rec.duration_s / 400 if self.rec else 1.0
        self.ov_marks.data = dict(
            left=[a["onset_s"] for a in anns],
            right=[max(a["offset_s"], a["onset_s"] + tick) for a in anns],
        )

    # ------------------------------------------------------------ annotations
    def _on_drag_data(self, attr, old, new):
        """Primary drag path: the CustomJS wrote a span into the drag source."""
        onset = new.get("onset") or []
        offset = new.get("offset") or []
        if not onset or not offset:
            return
        self._add_mark_debounced(float(onset[0]), float(offset[0]))

    def _on_drag_select(self, event):
        """Fallback drag path: the Bokeh SelectionGeometry event reached Python."""
        if not (self.rec and event.final):
            return
        geom = event.geometry or {}
        x0, x1 = geom.get("x0"), geom.get("x1")
        if x0 is None or x1 is None or abs(x1 - x0) < 0.05:
            return
        self._add_mark_debounced(x0, x1)

    def _add_mark_debounced(self, onset: float, offset: float):
        """Create a mark, ignoring a near-identical one that lands within a
        moment of the last (the JS and Python paths can both fire for one drag)."""
        import time

        onset, offset = float(min(onset, offset)), float(max(onset, offset))
        now = time.time()
        last = getattr(self, "_last_drag", None)
        if (
            last is not None
            and now - last[0] < 0.75
            and abs(onset - last[1]) < 0.05
            and abs(offset - last[2]) < 0.05
        ):
            return
        self._last_drag = (now, onset, offset)
        self._add_mark(onset, offset)

    def _add_mark(self, onset: float, offset: float):
        if not self.rec:
            return
        onset = float(np.clip(min(onset, offset), 0, self.rec.duration_s))
        offset = float(np.clip(max(onset, offset), 0, self.rec.duration_s))
        self.store.add_annotation(self.label, onset, offset)
        self._after_change()
        self._notify(
            "info", f"Marked {self._fmt(onset)} – {self._fmt(offset)}", duration=2500
        )

    def _selected_id(self):
        sel = self.table.selection
        if not sel or self.table.value.empty:
            return None
        return int(self.table.value.iloc[sel[0]]["id"])

    def _on_row_select(self, event=None):
        """Load the selected mark into the boundary inputs."""
        ann_id = self._selected_id()
        enabled = ann_id is not None
        self.onset_input.disabled = not enabled
        self.offset_input.disabled = not enabled
        self.apply_btn.disabled = not enabled
        if not enabled:
            return
        row = self.table.value[self.table.value["id"] == ann_id].iloc[0]
        self.onset_input.value = float(row["onset_s"])
        self.offset_input.value = float(row["offset_s"])

    def _apply_edit(self, _):
        ann_id = self._selected_id()
        if ann_id is None:
            return
        self.store.update_annotation(
            ann_id,
            onset_s=float(self.onset_input.value),
            offset_s=float(self.offset_input.value),
        )
        self._after_change()

    def _goto_selected(self, _):
        ann_id = self._selected_id()
        if ann_id is None:
            return
        row = self.table.value[self.table.value["id"] == ann_id].iloc[0]
        self._set_t0(float(row["onset_s"]) - self.window / 4)

    def _delete_selected(self, _):
        ann_id = self._selected_id()
        if ann_id is None:
            self._notify("warning", "Select a mark first.", duration=3000)
            return
        self.store.delete_annotation(ann_id)
        self.table.selection = []
        self._after_change()

    def _on_table_edit(self, event):
        if event.column != "note":
            return
        ann_id = int(self.table.value.iloc[event.row]["id"])
        self.store.update_annotation(ann_id, note=event.value)
        self._export_all_quiet()

    def _after_change(self):
        """Every add, edit and delete lands in the database and in the CSV.

        Editing a recording that was already 'saved' quietly reopens it as
        'in progress', so the status never claims work is finished when it is
        not.
        """
        if self.label:
            self.store.mark_in_progress(self.label)
        self._refresh_table()
        self._update_rec_status()
        self.refresh_worklist()
        self._export_all_quiet()

    def _update_rec_status(self):
        """Show the current recording's status as a small coloured badge."""
        if not self.label:
            self.rec_status.object = ""
            self.save_btn.disabled = True
            self.reopen_btn.visible = False
            return
        st = self.store.status_of(self.label)
        colour = {"saved": "#2f7d32", "in_progress": "#b26a00",
                  "not_started": "#6b7280"}.get(st, "#6b7280")
        label = self._STATUS_TAG.get(st, st)
        self.rec_status.object = (
            "<div style='font:12px system-ui;color:#4a4f57'>Status: "
            f"<span style='color:{colour};font-weight:600'>{label}</span></div>"
        )
        self.save_btn.disabled = st == "saved"
        self.save_btn.name = "Saved ✓" if st == "saved" else "Save markings"
        self.reopen_btn.visible = st == "saved"

    def _save_markings(self, _=None):
        """Flag this recording as reviewed/saved. Marks are already persisted;
        this records that you consider it done, and refreshes the CSVs."""
        if not self.label:
            self._notify("warning", "Open a recording first.")
            return
        self.store.set_status(self.label, "saved")
        self._export_all_quiet()
        self._update_rec_status()
        self.refresh_worklist()
        n = self.store.count(self.label)
        self._notify(
            "success",
            f"{self.label} saved"
            + (f" with {n} mark(s)." if n else ", no events marked."),
            duration=5000,
        )

    def _reopen(self, _=None):
        """Move a saved recording back to in-progress for more editing."""
        if not self.label:
            return
        self.store.set_status(self.label, "in_progress")
        self._update_rec_status()
        self.refresh_worklist()

    # ----------------------------------------------------------------- export
    def _export_all_quiet(self) -> bool:
        """Rebuild the study-wide CSVs. Never interrupts marking if it fails.

        The usual failure is the CSV being open in Excel, which locks it on
        Windows. The database already has the mark, so this is reported once
        and the file catches up on the next write.
        """
        from .export import export_all

        try:
            export_all(self.store.db_path, self.export_dir)
            self._export_warned = False
            return True
        except Exception as exc:
            if not self._export_warned:
                self._export_warned = True
                self._notify(
                    "warning",
                    f"Marks are saved, but the CSV could not be written ({exc}). "
                    "Close it if it is open in Excel.",
                    duration=8000,
                )
            return False

    def _export_one(self, _):
        from .export import export_recording

        if not self.label:
            self._notify("warning", "Open a recording first.")
            return
        try:
            path = export_recording(self.store.db_path, self.label, self.export_dir)
            self.export_msg.object = f"Written to `{path}`"
            self.download_row[:] = [
                pn.widgets.FileDownload(
                    file=str(path), filename=path.name,
                    button_type="success", width=260,
                )
            ]
        except Exception as exc:
            self.export_msg.object = f"Export failed: `{exc}`"

    def _build_export_modal(self):
        """The export popup: All toggle, filters, a running selection, Export."""
        box = pn.Column(
            pn.pane.Markdown("### Export recordings"),
            self.export_all_check,
            pn.pane.Markdown(
                "Or pick recordings below. Ticks add up as you change the filter, "
                "so you can gather from several patients before exporting.",
                styles={"font-size": "12px", "color": "#4a4f57"},
            ),
            pn.Row(self.export_search, self.export_status_filter),
            pn.Row(self.export_select_shown, self.export_clear),
            pn.Column(
                self.export_pick,
                styles={"max-height": "260px", "overflow-y": "auto",
                        "border": "1px solid #dfe2e8", "border-radius": "6px",
                        "padding": "6px"},
                sizing_mode="stretch_width",
            ),
            self.export_count_md,
            pn.Row(self.export_confirm_btn, self.export_cancel_btn),
            width=520,
            styles={
                "background": "#ffffff", "padding": "18px 22px",
                "border-radius": "10px",
                "box-shadow": "0 10px 40px rgba(0,0,0,0.25)",
            },
        )
        # a dimmed full-screen backdrop with the box centred on it
        return pn.Column(
            box,
            styles={
                "position": "fixed", "top": "0", "left": "0",
                "width": "100vw", "height": "100vh",
                "background": "rgba(0,0,0,0.35)", "z-index": "1000",
                "display": "flex", "align-items": "center",
                "justify-content": "center",
            },
            sizing_mode="stretch_both",
        )

    def _open_export_modal(self, _=None):
        if not self.store.recordings():
            self._notify("warning", "Nothing imported to export yet.")
            return
        self.export_search.value = ""
        self.export_status_filter.value = "all"
        self._on_export_all_check(type("E", (), {"new": self.export_all_check.value}))
        self._refresh_export_pick()
        self._update_export_count()
        # overlay the modal on top of the current viewer
        self.layout[:] = [self.viewer, self.export_modal]

    def _close_export_modal(self):
        self.layout[:] = [self.viewer]

    def _matches_filter(self, r: dict) -> bool:
        """Whether a recording passes the modal's search + status filter."""
        text = (self.export_search.value or "").strip().lower()
        if text and text not in r["recording_id"].lower() and text not in (
            r["patient_id"] or ""
        ).lower():
            return False
        want = self.export_status_filter.value
        st = r.get("status") or "not_started"
        if want == "all":
            return True
        if want == "unsaved":
            return st in ("not_started", "in_progress")
        return st == want

    def _refresh_export_pick(self):
        """Show recordings matching the filter; keep ticks from the running set."""
        if not hasattr(self, "export_pick"):
            return
        counts = self.store.counts()
        options = {}
        for r in self.store.recordings():
            if not self._matches_filter(r):
                continue
            rid = r["recording_id"]
            n = counts.get(rid, 0)
            who = r["patient_id"] or "?"
            tag = self._STATUS_TAG.get(r.get("status") or "not_started", "")
            marks = "no marks" if not n else f"{n} mark{'s' if n > 1 else ''}"
            options[f"[{tag}] {rid} · {who} · {marks}"] = rid
        self.export_pick.options = options
        # reflect the running selection for whatever is currently shown
        self._syncing_pick = True
        self.export_pick.value = [
            v for v in options.values() if v in self._export_selection
        ]
        self._syncing_pick = False
        self._update_export_count()

    def _on_export_pick_change(self, event):
        """Fold the visible ticks into the running selection.

        Only the currently-shown ids can change here, so add the ones now ticked
        and drop the shown-but-unticked ones — ticks for recordings hidden by the
        filter are left untouched.
        """
        if getattr(self, "_syncing_pick", False):
            return
        shown = set(self.export_pick.options.values())
        ticked = set(event.new or [])
        self._export_selection -= shown          # clear the shown ones
        self._export_selection |= ticked         # re-add those now ticked
        self._update_export_count()

    def _export_select_shown(self, _=None):
        """Add every recording currently shown to the running selection.

        With no filter active, 'shown' is everything, so this selects all.
        """
        self.export_all_check.value = False
        self._export_selection |= set(self.export_pick.options.values())
        self._refresh_export_pick()

    def _export_clear_selection(self, _=None):
        self._export_selection.clear()
        self._refresh_export_pick()

    def _update_export_count(self):
        if not hasattr(self, "export_count_md"):
            return
        if self.export_all_check.value:
            total = len(self.store.recordings())
            self.export_count_md.object = (
                f"**Everything** selected ({total} recording(s))."
            )
        else:
            self.export_count_md.object = (
                f"**{len(self._export_selection)}** recording(s) selected."
            )

    def _on_export_all_check(self, event):
        """When All is on, the picker and its buttons are disabled and ignored."""
        on = bool(event.new)
        for w in (
            self.export_pick, self.export_search, self.export_status_filter,
            self.export_select_shown, self.export_clear,
        ):
            w.disabled = on
        self._update_export_count()

    def _export_selected(self, _):
        from .export import export_all, export_selection

        recs = self.store.recordings()
        if not recs:
            self.export_msg.object = "Nothing imported to export yet."
            self._close_export_modal()
            return

        if self.export_all_check.value:
            try:
                paths = export_all(self.store.db_path, self.export_dir)
                n = len(self.store.all_annotations())
                self.export_msg.object = (
                    f"**{n}** mark(s) from **{len(recs)}** recording(s) written to "
                    f"`{paths['annotations'].name}` and `{paths['recordings'].name}`."
                )
                dl = paths["annotations"]
                self._export_warned = False
            except Exception as exc:
                self.export_msg.object = f"Export failed: `{exc}`"
                self._close_export_modal()
                return
        else:
            chosen = sorted(self._export_selection)
            if not chosen:
                self._notify(
                    "warning",
                    "Tick at least one recording, or switch Export everything on.",
                )
                return
            label = self._selection_label(chosen)
            try:
                paths = export_selection(
                    self.store.db_path, chosen, self.export_dir, label=label
                )
            except Exception as exc:
                self.export_msg.object = f"Export failed: `{exc}`"
                self._close_export_modal()
                return
            n = sum(self.store.count(rid) for rid in chosen)
            self.export_msg.object = (
                f"**{n}** mark(s) from **{len(chosen)}** recording(s) written to "
                f"`{paths['annotations'].name}` and `{paths['recordings'].name}`."
            )
            dl = paths["annotations"]

        self.download_row[:] = [
            pn.widgets.FileDownload(
                file=str(dl), filename=dl.name,
                button_type="success", width=260,
            )
        ]
        self._close_export_modal()

    def _selection_label(self, chosen: list[str]) -> str:
        """A filename tag: the status name if the pick is exactly one status,
        otherwise 'selection'."""
        chosen_set = set(chosen)
        by_status: dict[str, set] = {}
        for r in self.store.recordings():
            by_status.setdefault(r.get("status") or "not_started", set()).add(
                r["recording_id"]
            )
        for status, ids in by_status.items():
            if chosen_set == ids and ids:
                return status
        return "selection"

    # ------------------------------------------------------------------ close
    def _save_and_close(self, _=None):
        """Refresh the exports and shut the dashboard down."""
        exported = self._export_all_quiet()
        n = len(self.store.all_annotations())
        note = (
            f"The results file is up to date with **{n}** mark(s) in total."
            if exported
            else "Your marks are saved in the database. The CSV could not be "
            "written; run `hexoview export` once it is closed in Excel."
        )
        self.layout[:] = [
            pn.Column(
                pn.pane.Markdown("## Closed"),
                pn.pane.Markdown(f"{note}\n\n**You can close this window now.**"),
                pn.pane.HTML(
                    "<script>setTimeout(function(){ try { window.close(); } "
                    "catch (e) {} }, 1500);</script>",
                    height=0, margin=0,
                ),
                width=460,
            )
        ]
        self._shutdown_soon()

    def _shutdown_soon(self, delay: float = 5.0):
        """Stop the server once the goodbye message has had time to render."""
        import os
        import threading

        def stop():
            try:
                pn.state.kill_all_servers()
            except Exception:
                pass
            os._exit(0)

        threading.Timer(delay, stop).start()


# FastListTemplate boxes its main area into a centred, max-width dashboard
# column, which for a signal viewer leaves the traces squeezed into the middle
# of the screen. This app wants the whole viewport, so it is served full-bleed:
# a thin dark header of our own, then the layout stretched under it. The raw CSS
# removes the browser's default body margin and pins the app to the window
# height so every lane gets its share of the screen.
_FULLSCREEN_CSS = """
:root, html, body { margin: 0 !important; padding: 0 !important; height: 100%; }
#hexo-shell { height: 100vh; display: flex; flex-direction: column; }
#hexo-header {
    flex: 0 0 auto; background: #16181d; color: #fff;
    padding: 8px 16px; font: 600 15px system-ui, sans-serif;
    letter-spacing: .2px; border-bottom: 3px solid #3d5a80;
}
#hexo-body { flex: 1 1 auto; min-height: 0; overflow: hidden; }
"""


def create_app():
    store = Store(config.db_path)
    app = ViewerApp(
        store,
        cache_dir=config.cache_dir,
        export_dir=config.export_dir,
        start_dir=config.start_dir,
        path_placeholder=config.path_placeholder,
    )

    pn.config.raw_css.append(_FULLSCREEN_CSS)

    header = pn.pane.HTML(
        "<div id='hexo-header'>Hexoskin recording viewer</div>",
        sizing_mode="stretch_width", margin=0,
    )
    body = pn.Column(
        app.layout, sizing_mode="stretch_both", margin=0,
        css_classes=["hexo-body-col"],
    )
    shell = pn.Column(
        header, body,
        sizing_mode="stretch_both", margin=0,
        css_classes=["hexo-shell-col"],
    )
    # tag the flex wrappers so the CSS above can find them
    shell.stylesheets = [
        ".hexo-shell-col { height: 100vh; }",
        ".hexo-body-col { min-height: 0; }",
    ]
    return shell
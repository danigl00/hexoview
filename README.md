# hexoview

Open Hexoskin EDF recordings, mark events, export CSV.

This is an unblinded spin-off of [**hexoreview**](https://github.com/danigl00/hexoreview), the dashboard built for the
blinded annotation study. This was built for routinary recording inspection; you open it, import recordings, and mark what you see.

---

## Install

```bash
git clone https://github.com/danigl00/hexoview.git
cd hexoview
uv sync
```

Python ≥ 3.10. On Windows the `tzdata` dependency matters: without it
`zoneinfo` has no timezone database and every time falls back to UTC.

## Set your recordings folder

Open `hexoview/config.py` and set `PATH_PLACEHOLDER` to wherever your Hexoskin
recordings live:

```python
PATH_PLACEHOLDER = PATH("/path/to/Hexoskin/Recordings")   # a mapped drive, or a \\server\share\... UNC path
```

This does two things: the file browser opens there, and it is offered on the
import screen with a **Use suggested path** button that fills it into the box
for you. Left at its generic default, the app just opens the browser at your
home folder and you browse or paste by hand. You can also override it per run
with `--start-dir` or the `HEXOVIEW_START_DIR` environment variable, without
editing the file.

## Run

```bash
uv run hexoview run
```

The dashboard opens at <http://localhost:5007/dashboard>, full screen.

On a Windows machine, run `launch\create_shortcut.ps1` once to put an icon on
the desktop (set `$startDir` inside it first). `launch\Recording Viewer.vbs`
does the same thing without a terminal window — set its `START_DIR` constant
too — and `launch\Stop Recording Viewer.bat` stops a server left running in the
background.

Port **5007**, so it does not collide with hexoreview on 5006 if both are
installed on the same machine.

## Prepare recordings for fast scrolling (optional)

The first time a recording is opened it is converted into a memory-mapped cache,
which takes a minute or two for a full night; every open after that is instant.
To do all of them up front so there is never a wait:

```bash
uv run hexoview precache
```

Already-cached recordings are skipped, so this is safe to re-run after importing
more. Each recording caches into its own folder under `data/cache/`, keyed by
its id, so two files that happen to share a name never share a cache.

## Using it

**Import.** Pick any mix of folders and `.edf` files in the browser, or paste a
path in the box below it (or press *Use suggested path*), and press *Import
recordings*. Folders are searched all the way down, so pointing at one patient
folder or at the whole drive both work. Only the headers are read at this point,
which is quick.

Navigating the browser: **double-click a folder to open it** — a single click
only selects it. Use `⬆` to go up a level, or type a path in the address bar and
press `⬇`. The browser opens directly on your recordings folder (set by
`PATH_PLACEHOLDER`) and lets you navigate up as far as the top of that drive, so
the common case is a short trip while the rest of the drive stays reachable. To
reach a different drive, paste its path in the address bar or the box below.

The import screen also has an **Already imported** panel listing what is in the
database — its recording id, patient, review status, and mark count — so it is
obvious which files have been imported before. Re-importing them is harmless: it
just refreshes their location on disk and keeps their marks and status. The
import log after each run names anything that was already imported.

**Open.** Choose a recording and press *Open recording*. The first time a
recording is opened it is converted into a memory-mapped `.npy` cache, which
takes a minute or two for a full night; every open after that is instant.
Opening a fresh recording moves it from *not started* to *in progress*.

**Mark.** Drag left-to-right anywhere on a trace. Select a row in the table and
use the onset/offset boxes to set the boundaries exactly, and the *note* column
to describe the event. Marks are written to the database as you make them —
there is nothing to lose by closing the window.

**Save markings.** *Save markings* flags the recording as **saved** (i.e.
reviewed / done). It does not export anything on its own — marks are already
persisted the moment you make them — it records that you consider this recording
finished, so the worklist can tell saved recordings from ones still in progress.
Editing a saved recording quietly moves it back to *in progress*; *Reopen for
editing* does the same on demand. The **Show** filter at the top of the sidebar
narrows the worklist to All / Not started / In progress / Saved / Not saved, and
a one-line tally shows how many are in each state.

**Export.** *Export this recording* writes one CSV for the recording currently
open. *Export…* opens a popup for everything else: leave **Export everything**
ticked to write the full set, or turn it off and build a selection. The popup has
a search box (by recording or patient) and a status filter that narrow the list,
and — importantly — **ticks add up as you change the filter**, so you can filter
one patient, tick the recordings you want, filter the next, and keep adding
without losing the earlier ones. *Select all shown* adds everything currently
visible (with no filter that means all of them); *Clear selection* resets, and a
running count shows how many are picked. *Export* then writes an annotations +
recordings CSV pair limited to your selection, named after it — e.g.
`annotations_saved.csv` when the pick is exactly the saved ones, otherwise
`annotations_selection.csv` — so it never overwrites the full file. The full
`all_annotations.csv` + `recordings.csv` are *also* rewritten silently after
every mark, edit and deletion, so a complete, current copy of everything is
always on disk regardless of what you export by hand. *Save all and close*
refreshes the full files and shuts the dashboard down.

### What comes out

Everything lands in `export/`:

| file | one row per |
|---|---|
| `all_annotations.csv` | mark, across every recording (always current) |
| `recordings.csv` | recording imported, including those with no marks (always current) |
| `<recording>_annotations.csv` | mark, for one recording (*Export this recording*) |
| `annotations_<selection>.csv` + `recordings_<selection>.csv` | filtered pair from *Export selected* |

`all_annotations.csv` columns:

`recording`, `patient_id`, `filename`, `path`, `recording_start`, `onset_s`,
`offset_s`, `duration_s`, `onset_clock`, `offset_clock`, `note`,
`annotation_id`, `created_at`

`recordings.csv` additionally carries `status` (not_started / in_progress /
saved) and `saved_at`, so the review state is available downstream.

`*_s` columns are seconds from the start of the recording; `*_clock` columns are
wall-clock date and time in `America/Toronto`. The clock columns are computed by
adding the offset in UTC and converting afterwards, so a recording that runs
through a daylight-saving change still lands on the right wall time. All files
are rebuilt in full from the database each time, so they are never half-written;
the database is the source of truth and the CSVs are always reproducible from it
with `uv run hexoview export`.

### Command line

```bash
uv run hexoview import "path/to/Hexoskin/EDF_file"   # register without opening a browser
uv run hexoview precache                          # build caches ahead of time
uv run hexoview list                              # what is in the database
uv run hexoview export                            # rewrite the CSVs
```

---

## How recordings are identified

A recording is keyed by its **filename** without the extension. Re-importing
the same file finds the marks made on it before, even if the folder or the
drive letter has changed in the meantime — the stored location is updated and
the marks stay attached.

Two different files with the same name would otherwise share one set of marks,
which for `P001\EDF\night1.edf` and `P002\EDF\night1.edf` would silently merge
two patients. The importer detects this and files the second one under
`night1__P002`, and says so in the import log.

The patient number comes from the EDF header. Check `recordings.csv` after
the first import to confirm it picked up what you expect.

---

## Layout

```
hexoview/
  __init__.py     channels, timezone, pinned scales      (from hexoreview)
  data.py         EDF reading, cache, scaling            (from hexoreview, unchanged)
  store.py        SQLite: recordings + annotations       (rewritten)
  importer.py     folders/files -> database rows         (new)
  export.py       CSV writing                            (rewritten)
  config.py       storage paths + PATH_PLACEHOLDER       (simplified)
  app.py          the dashboard, served full-screen      (viewer kept, shell rebuilt)
  cli.py          run / import / precache / list / export (simplified)
launch/           Windows shortcut, launcher, stop script
tests/            store, id-collision, cache and export checks
data/             database and per-recording .npy cache  (git-ignored, created on first run)
export/           CSV output                             (git-ignored)
```
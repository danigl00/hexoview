"""Command line for the Hexoskin recording viewer.

  hexoview run                 start the dashboard
  hexoview import <paths...>   register recordings without opening the browser
  hexoview precache            convert recordings so the first open is instant
  hexoview list                what is in the database
  hexoview export              rewrite the CSVs from the database
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from .store import Store


def cmd_run(args):
    import webbrowser

    url = f"http://localhost:{args.port}/dashboard"

    # Closing the browser tab leaves the server running. Rather than failing
    # with "port already in use", point back at the session that is already
    # there.
    if _port_in_use(args.port):
        print(f"The viewer is already running. Opening {url}")
        if not args.no_browser:
            webbrowser.open(url)
        return

    env = dict(os.environ)
    env["HEXOVIEW_DB"] = str(Path(args.db).resolve())
    env["HEXOVIEW_CACHE"] = str(Path(args.cache).resolve())
    env["HEXOVIEW_EXPORT"] = str(Path(args.export_dir).resolve())
    env["HEXOVIEW_START_DIR"] = str(Path(args.start_dir).expanduser())

    # panel serve runs the target as a plain script, so hand it a launcher that
    # imports the installed package rather than the package file itself
    launcher = Path(tempfile.mkdtemp(prefix="hexoview-")) / "dashboard.py"
    pkg_parent = Path(__file__).resolve().parent.parent
    launcher.write_text(
        "import sys\n"
        f"sys.path.insert(0, {str(pkg_parent)!r})\n"
        "from hexoview.app import create_app\n"
        "create_app().servable()\n"
    )
    cmd = [sys.executable, "-m", "panel", "serve", str(launcher),
           "--port", str(args.port)]
    if not args.no_browser:
        cmd.append("--show")
    if args.allow_remote:
        cmd += ["--allow-websocket-origin", f"*:{args.port}", "--address", "0.0.0.0"]
    print(f"Starting the viewer on {url}")
    print("Close this window when you are finished.")
    subprocess.run(cmd, env=env)


def _port_in_use(port: int) -> bool:
    """True if something is already listening on localhost:port."""
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.6)
        return sock.connect_ex(("127.0.0.1", int(port))) == 0


def cmd_import(args):
    from .importer import import_paths, summary_text

    store = Store(Path(args.db))

    def progress(i, total, name):
        print(f"[{i}/{total}] {name}", flush=True)

    summary = import_paths(store, args.paths, progress=progress)
    print()
    text = summary_text(summary)
    for markup, plain in (("**", ""), ("`", ""), ("&rarr;", "->")):
        text = text.replace(markup, plain)
    print(text)


def cmd_list(args):
    store = Store(Path(args.db))
    counts = store.counts()
    rows = store.recordings()
    if not rows:
        print("Nothing imported yet.")
        return
    for r in rows:
        hours = (r["duration_s"] or 0) / 3600
        print(
            f"  {r['recording_id']:<28} {r['patient_id']:<12} "
            f"{hours:5.1f} h  {counts.get(r['recording_id'], 0):>3} mark(s)"
        )
    print(f"\n{len(rows)} recording(s), {sum(counts.values())} mark(s).")


def cmd_export(args):
    from .export import export_all

    paths = export_all(Path(args.db), Path(args.out or args.export_dir))
    for name, path in paths.items():
        print(f"{name:<12} -> {path}")


def cmd_precache(args):
    """Convert recordings to the .npy cache ahead of time, so opening is instant.

    The first open of a recording builds this cache and takes a minute or two
    for a full night; doing it up front means no wait when you actually sit down
    to mark. Recordings already cached are skipped, so this is safe to re-run.
    """
    from .data import Recording

    store = Store(Path(args.db))
    cache = Path(args.cache)

    rows = store.recordings()
    if args.only:
        rows = [r for r in rows if r["recording_id"] in set(args.only)]
    if not rows:
        print("Nothing to cache. Import some recordings first (hexoview import).")
        return

    done = skipped = failed = 0
    for i, r in enumerate(rows, start=1):
        rid, path = r["recording_id"], Path(r["path"])
        # each recording caches into its own folder, so two files that share a
        # name never share a cache (matches how the dashboard opens them)
        rec_cache = cache / rid
        if not path.exists():
            print(f"[{i}/{len(rows)}] {rid}: file not reachable, skipped")
            failed += 1
            continue
        # cheap check: is it already converted?
        stem_cached = (rec_cache / f"{path.stem}.npy").exists()
        if stem_cached and not args.force:
            print(f"[{i}/{len(rows)}] {rid}: already cached")
            skipped += 1
            continue
        print(f"[{i}/{len(rows)}] {rid}: converting…", flush=True)
        try:
            rec = Recording(path, rec_cache)
            print(f"      {rec.duration_s / 3600:.2f} h at {rec.sfreq:g} Hz")
            done += 1
        except Exception as exc:
            print(f"      failed: {exc}")
            failed += 1

    print(f"\nCache ready. {done} converted, {skipped} already done, {failed} skipped.")


def main(argv=None):
    p = argparse.ArgumentParser(prog="hexoview", description=__doc__)
    p.add_argument("--db", default="data/annotations.sqlite")
    p.add_argument("--cache", default="data/cache")
    p.add_argument("--export-dir", default="export")
    sub = p.add_subparsers(dest="command", required=True)

    from .config import PATH_PLACEHOLDER

    s = sub.add_parser("run", help="start the dashboard")
    s.add_argument("--port", type=int, default=5007)
    s.add_argument("--no-browser", action="store_true")
    s.add_argument("--allow-remote", action="store_true")
    s.add_argument(
        "--start-dir", default=PATH_PLACEHOLDER,
        help="the recordings folder: the browser opens here and it is offered "
             "as the suggested path (default from config.PATH_PLACEHOLDER)",
    )
    s.set_defaults(func=cmd_run)

    s = sub.add_parser("import", help="register recordings from folders or files")
    s.add_argument("paths", nargs="+")
    s.set_defaults(func=cmd_import)

    s = sub.add_parser(
        "precache", help="convert recordings ahead of time so opening is instant"
    )
    s.add_argument("--only", nargs="*", help="only these recording ids")
    s.add_argument("--force", action="store_true", help="rebuild even if cached")
    s.set_defaults(func=cmd_precache)

    s = sub.add_parser("list", help="show what is in the database")
    s.set_defaults(func=cmd_list)

    s = sub.add_parser("export", help="rewrite the CSVs")
    s.add_argument("--out", default=None)
    s.set_defaults(func=cmd_export)

    args = p.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
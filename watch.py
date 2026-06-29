"""
watch.py — watch IN_DIR for new .360 files and run the pipeline on each.

Container entrypoint. Loops forever:
  * on startup, scans IN_DIR for any .360 already sitting there (idempotent —
    state.py skips ones already done);
  * watches for new .360 files dropped in (watchdog);
  * before processing, waits until the file stops growing — a 1 GB copy fires
    creation events long before the bytes finish landing;
  * gives a short grace window for a sibling .gpx (same basename) to arrive;
  * periodically polls Google for the status of pending uploads, so a sequence
    that finishes processing days later gets recorded without a manual command.

Everything per-file is wrapped so one bad clip never takes the watcher down.
"""
from __future__ import annotations

import logging
import os
import queue
import time
from pathlib import Path

from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

import pipeline
from state import State

log = logging.getLogger("watch")

IN_DIR = Path(os.environ.get("IN_DIR", "in"))
STABLE_CHECKS = int(os.environ.get("STABLE_CHECKS", "3"))     # consecutive equal sizes
STABLE_INTERVAL = float(os.environ.get("STABLE_INTERVAL", "5"))
GPX_GRACE_S = float(os.environ.get("GPX_GRACE_S", "10"))      # wait for sibling .gpx
REFRESH_INTERVAL_S = float(os.environ.get("REFRESH_INTERVAL_S", "300"))


def _is_360(p: Path) -> bool:
    return p.suffix.lower() == ".360"


def _wait_until_stable(path: Path) -> bool:
    """Block until `path` stops growing (finished copying). False if it vanished."""
    last, stable = -1, 0
    while stable < STABLE_CHECKS:
        if not path.exists():
            return False
        size = path.stat().st_size
        stable = stable + 1 if size == last else 0
        last = size
        time.sleep(STABLE_INTERVAL)
    return True


class _Handler(FileSystemEventHandler):
    def __init__(self, q: "queue.Queue[Path]"):
        self.q = q

    def on_created(self, event):
        self._maybe(event)

    def on_moved(self, event):
        # rsync/`mv` lands the final name via a move from a temp file
        self._maybe(event, attr="dest_path")

    def _maybe(self, event, attr="src_path"):
        if event.is_directory:
            return
        p = Path(getattr(event, attr))
        if _is_360(p):
            log.info("noticed %s", p.name)
            self.q.put(p)


def _process(path: Path, state: State) -> None:
    if not _wait_until_stable(path):
        log.warning("%s disappeared before it settled — skipping", path.name)
        return
    # let a matching .gpx catch up if it's still being copied
    if not path.with_suffix(".gpx").exists() and GPX_GRACE_S:
        time.sleep(GPX_GRACE_S)
    try:
        pipeline.process_file(path, state=state)
    except Exception as e:
        # process_file already logged + recorded the failure; keep watching
        log.error("giving up on %s: %s", path.name, e)


def main() -> int:
    pipeline._setup_logging()
    IN_DIR.mkdir(parents=True, exist_ok=True)
    state = State(pipeline.STATE_DB)
    q: "queue.Queue[Path]" = queue.Queue()

    observer = Observer()
    observer.schedule(_Handler(q), str(IN_DIR), recursive=False)
    observer.start()
    log.info("watching %s for .360 files", IN_DIR.resolve())

    # process whatever is already there (resumes after a restart)
    for p in sorted(IN_DIR.glob("*.360")):
        q.put(p)

    last_refresh = 0.0
    try:
        while True:
            try:
                path = q.get(timeout=min(REFRESH_INTERVAL_S, 30))
                _process(path, state)
            except queue.Empty:
                pass
            now = time.monotonic()
            if now - last_refresh >= REFRESH_INTERVAL_S:
                try:
                    pipeline.refresh_status(state)
                except Exception as e:
                    log.warning("status refresh error: %s", e)
                last_refresh = now
    except KeyboardInterrupt:
        log.info("stopping")
    finally:
        observer.stop()
        observer.join()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

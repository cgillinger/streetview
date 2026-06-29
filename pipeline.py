"""
pipeline.py — run ONE .360 end to end, idempotently.

  .360 (+ optional .gpx)
     -> GPS source (external .gpx | embedded GPMF)
     -> gate: split at >SPLIT gaps, interpolate small gaps, overlap sanity
     -> per segment:  stitch + distance-sample -> nadir -> repack -> upload
     -> persist sequence ids; poll later with --refresh-status

Design choices that come from real Max files (see stitch.py / gpmf.py):

  * GPS time origin is the first GPS fix, not container creation_time. Real Max
    files tag creation_time in LOCAL time at recording END; trusting it both
    mis-seeks frames and makes gpx_validate.check_overlap() falsely reject good
    camera-GPS files. We anchor on the embedded GPS (true UTC) and only run the
    overlap gate for EXTERNAL gpx, against that trustworthy start.

  * One segment = one uploaded sequence. A >SPLIT_THRESHOLD gap (tunnel, long
    stop) can't be faked across, so we cut there rather than ship a sequence
    Google will reject with GPS_DATA_GAP three days later.

Idempotent: identity is the file's content fingerprint, not its name. A file
already processing/uploaded/done is skipped; statuses live in state.py so a
restart resumes instead of re-uploading (acceptance #6).
"""
from __future__ import annotations

import logging
import os
import sys
import traceback
from datetime import timedelta
from pathlib import Path

import gpmf
import gpx_validate
import stitch
import uploader as up
from state import State, file_fingerprint

log = logging.getLogger("pipeline")

# ---- config (env-overridable; defaults match compose.yaml volumes) ----------
OUT_DIR = Path(os.environ.get("OUT_DIR", "out"))
STATE_DB = os.environ.get("STATE_DB", "state/pipeline.db")
FRAME_DISTANCE_M = float(os.environ.get("FRAME_DISTANCE_M", "3"))
NADIR_LOGO = os.environ.get("NADIR_LOGO", "")          # empty -> no branding
NADIR_PCT = float(os.environ.get("NADIR_PCT", "25"))
MIN_OVERLAP_S = float(os.environ.get("MIN_OVERLAP_S", "1"))


# ---------------------------------------------------------------- GPS source

def _video_start_utc(video: Path, fallback_points):
    """Trustworthy UTC start of the recording. Embedded GPMF first fix when the
    camera logged GPS (always true UTC); otherwise container creation_time with
    a loud warning, since this camera mis-tags it."""
    if gpmf.has_gpmf(video):
        pts = gpmf.extract_points(video)
        if pts:
            return pts[0].time
    start, _ = gpx_validate.video_time_range(video)
    log.warning("no embedded GPS — using container creation_time as start (%s); "
                "this is unreliable on GoPro Max (local tz / end-of-clip)", start)
    return start


def _load_track(video: Path, gpx: Path | None):
    """Return (points, source_label). Prefer an external .gpx (usually better
    than the Max's own GPS); fall back to embedded GPMF."""
    if gpx and gpx.exists():
        pts = gpx_validate.read_gpx(gpx)
        if not pts:
            raise RuntimeError(f"{gpx}: no track points")
        return pts, f"external gpx ({gpx.name})"
    if not gpmf.has_gpmf(video):
        raise RuntimeError(
            f"{video.name}: no external .gpx and no embedded GPMF GPS — "
            f"cannot geolocate; drop a matching .gpx alongside it.")
    return gpmf.extract_points(video), "embedded GPMF"


def _gate(points, video: Path, start_utc, external: bool):
    """Split at large gaps + interpolate small ones (reusing gpx_validate),
    plus an overlap sanity check for external gpx against the trustworthy start.
    Returns list of densified segments (each a list of TrackPoint)."""
    if external:
        duration = stitch.probe_streams(video).duration
        v_end = start_utc + timedelta(seconds=duration)
        overlap = (min(v_end, points[-1].time) - max(start_utc, points[0].time)).total_seconds()
        if overlap < MIN_OVERLAP_S:
            raise RuntimeError(
                f"video/GPX overlap only {overlap:.1f}s "
                f"(video {start_utc:%H:%M:%S}–{v_end:%H:%M:%S}, "
                f"gpx {points[0].time:%H:%M:%S}–{points[-1].time:%H:%M:%S}) — "
                f"likely a timezone offset; fix the GPX clock before upload.")

    segments = gpx_validate.segment_at_large_gaps(points)
    if len(segments) > 1:
        log.info("%d large gap(s) -> %d separate sequence(s)",
                 len(segments) - 1, len(segments))
    out = []
    for i, seg in enumerate(segments):
        if len(seg) < 2:
            log.info("segment %d too short (%d pts) — skipped", i, len(seg))
            continue
        dense = gpx_validate.interpolate(seg)
        remaining = gpx_validate.find_gaps(dense, max_gap=5.0)
        if remaining:
            worst = max(g for _, g in remaining)
            log.warning("segment %d still has %d gap(s) >5s (worst %.1fs) — "
                        "Google will likely FAIL it", i, len(remaining), worst)
        out.append(dense)
    if not out:
        raise RuntimeError("no usable GPS segment after gating")
    return out


# ---------------------------------------------------------------- per file

def process_file(path: str | Path, gpx: str | Path | None = None,
                 state: State | None = None, poll: bool = False) -> list[str]:
    """Process one .360. Returns the list of created sequence ids (may be >1 if
    the track was split). Skips (returns []) if already processed."""
    video = Path(path)
    gpx = Path(gpx) if gpx else _sibling_gpx(video)
    state = state or State(STATE_DB)

    fp = file_fingerprint(video)
    if state.already_processed(fp):
        log.info("%s already processed — skipping", video.name)
        return []

    state.start_input(fp, video.name)
    work = OUT_DIR / video.stem
    work.mkdir(parents=True, exist_ok=True)
    seq_ids: list[str] = []
    try:
        points, src = _load_track(video, gpx)
        log.info("%s: %d GPS points from %s", video.name, len(points), src)
        start_utc = _video_start_utc(video, points)
        segments = _gate(points, video, start_utc, external=bool(gpx and gpx.exists()))

        for i, seg in enumerate(segments):
            log.info("--- segment %d/%d (%d pts) ---", i + 1, len(segments), len(seg))
            seg_work = work / f"seg{i:02d}"
            frames = stitch.stitch_and_sample(
                video, seg, seg_work, FRAME_DISTANCE_M, t0=start_utc)
            if NADIR_LOGO:
                _brand(frames, seg_work)
            mp4 = stitch.repack(frames, seg_work / "sequence.mp4")
            seg_gpx = seg_work / "segment.gpx"
            gpx_validate.write_gpx(seg, seg_gpx)

            sid = up.upload_segment(mp4, seg_gpx, telemetry=up.RawGpsTimeline())
            state.add_sequence(sid, fp, i)
            seq_ids.append(sid)
            log.info("segment %d uploaded -> %s", i, sid)

        state.set_input_status(fp, "uploaded")
        log.info("%s: %d sequence(s) uploaded", video.name, len(seq_ids))
    except Exception as e:
        state.set_input_status(fp, "failed", f"{type(e).__name__}: {e}")
        log.error("%s FAILED: %s", video.name, e)
        log.debug("%s", traceback.format_exc())
        raise

    if poll:
        for sid in seq_ids:
            st, why = up.poll_until_done(
                sid, on_update=lambda s, w: log.info("  %s: %s %s", sid, s, w or ""))
            state.set_sequence_status(sid, st, why)
    return seq_ids


def _brand(frames, seg_work: Path) -> None:
    """Polar-warp the nadir logo onto each sampled frame in place."""
    import nadir
    branded = seg_work / "branded"
    branded.mkdir(exist_ok=True)
    for idx, (path, sample) in enumerate(frames):
        out = branded / path.name
        nadir.apply_nadir_frame(str(path), NADIR_LOGO, str(out), NADIR_PCT)
        frames[idx] = (out, sample)


def _sibling_gpx(video: Path) -> Path | None:
    cand = video.with_suffix(".gpx")
    return cand if cand.exists() else None


# ---------------------------------------------------------------- status refresh

def refresh_status(state: State | None = None) -> None:
    """Poll every non-terminal sequence once and persist the result. Safe to run
    repeatedly (cron / watcher idle) until everything is PROCESSED/FAILED."""
    state = state or State(STATE_DB)
    uploader = up.Uploader()
    pending = state.pending_sequences()
    if not pending:
        log.info("no pending sequences")
        return
    log.info("polling %d pending sequence(s)", len(pending))
    for row in pending:
        sid = row["sequence_id"]
        try:
            st, why = uploader.get_status(sid)
        except Exception as e:
            log.warning("  %s: poll error %s", sid, e)
            continue
        state.set_sequence_status(sid, st, why)
        line = f"  {sid}: {st}"
        if why:
            line += f"  ({why})"
        log.info(line)
        if st == "FAILED":
            log.warning("  ^ failureReason=%s — see README §5", why)


# ---------------------------------------------------------------- CLI

def _setup_logging() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
        datefmt="%H:%M:%S",
    )


def main(argv: list[str]) -> int:
    _setup_logging()
    if not argv:
        print("usage:\n"
              "  pipeline.py <file.360> [<file.gpx>] [--poll]   process one file\n"
              "  pipeline.py --refresh-status                   poll pending uploads")
        return 2
    if argv[0] == "--refresh-status":
        refresh_status()
        return 0
    poll = "--poll" in argv
    args = [a for a in argv if not a.startswith("--")]
    video = args[0]
    gpx = args[1] if len(args) > 1 else None
    try:
        process_file(video, gpx, poll=poll)
        return 0
    except Exception:
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

"""
gpx_validate.py — GPS gap handling for the Street View pipeline.

Street View rejects sequences with GPS gaps > 5 s (GPS_DATA_GAP) and
gaps where video/GPX timestamps don't overlap (NO_OVERLAP_GPS).

Strategy (not blind interpolation):
  - small gaps  -> linear-interpolate to keep every interval <= MAX_INTERVAL
  - large gaps  -> split the track there into separate sequences
                   (faking positions through a tunnel gets rejected anyway)
  - always      -> sanity-check that the GPX time range overlaps the video

Pure-Python core, no gpsbabel dependency. ffprobe used only to read
the video's start time + duration.

gpsbabel one-liner equivalents (if you'd rather shell out):
  interpolate : gpsbabel -i gpx -f in.gpx -x interpolate,time=4 -o gpx -F out.gpx
  split       : gpsbabel -t -i gpx -f in.gpx -x track,pack,split=15s -o gpx -F out.gpx
"""

from __future__ import annotations
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Google's hard limit is 5 s. Stay safely under it.
MAX_INTERVAL = 4.0          # densify so no gap exceeds this (seconds)
SPLIT_THRESHOLD = 15.0      # gaps longer than this -> split, don't interpolate (seconds)

GPX_NS = "http://www.topografix.com/GPX/1/1"
_NS = {"gpx": GPX_NS}


@dataclass
class TrackPoint:
    time: datetime
    lat: float
    lon: float
    ele: float | None = None


# ---------------------------------------------------------------- read / write

def read_gpx(path: str | Path) -> list[TrackPoint]:
    tree = ET.parse(path)
    pts: list[TrackPoint] = []
    for trkpt in tree.getroot().iter(f"{{{GPX_NS}}}trkpt"):
        t = trkpt.find("gpx:time", _NS)
        if t is None or t.text is None:
            continue
        ele_el = trkpt.find("gpx:ele", _NS)
        pts.append(
            TrackPoint(
                time=_parse_iso(t.text),
                lat=float(trkpt.attrib["lat"]),
                lon=float(trkpt.attrib["lon"]),
                ele=float(ele_el.text) if ele_el is not None and ele_el.text else None,
            )
        )
    pts.sort(key=lambda p: p.time)
    return pts


def write_gpx(points: list[TrackPoint], path: str | Path) -> None:
    gpx = ET.Element("gpx", version="1.1", creator="sv-pipeline", xmlns=GPX_NS)
    trkseg = ET.SubElement(ET.SubElement(gpx, "trk"), "trkseg")
    for p in points:
        e = ET.SubElement(trkseg, "trkpt", lat=f"{p.lat:.8f}", lon=f"{p.lon:.8f}")
        if p.ele is not None:
            ET.SubElement(e, "ele").text = f"{p.ele:.2f}"
        ET.SubElement(e, "time").text = p.time.astimezone(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%S.%fZ"
        )
    ET.ElementTree(gpx).write(path, encoding="utf-8", xml_declaration=True)


def _parse_iso(s: str) -> datetime:
    s = s.strip().replace("Z", "+00:00")
    dt = datetime.fromisoformat(s)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------- gap handling

def find_gaps(points: list[TrackPoint], max_gap: float = 5.0) -> list[tuple[int, float]]:
    """Return (index_of_earlier_point, gap_seconds) for every gap > max_gap."""
    out = []
    for i in range(len(points) - 1):
        dt = (points[i + 1].time - points[i].time).total_seconds()
        if dt > max_gap:
            out.append((i, dt))
    return out


def segment_at_large_gaps(
    points: list[TrackPoint], split_threshold: float = SPLIT_THRESHOLD
) -> list[list[TrackPoint]]:
    """Cut the track wherever a gap exceeds split_threshold."""
    if not points:
        return []
    segments, cur = [], [points[0]]
    for prev, nxt in zip(points, points[1:]):
        if (nxt.time - prev.time).total_seconds() > split_threshold:
            segments.append(cur)
            cur = [nxt]
        else:
            cur.append(nxt)
    segments.append(cur)
    return segments


def interpolate(points: list[TrackPoint], max_interval: float = MAX_INTERVAL) -> list[TrackPoint]:
    """Linearly insert points so no interval exceeds max_interval. Safe only
    for short gaps (call after segmenting out the long ones)."""
    if len(points) < 2:
        return points
    out = [points[0]]
    for a, b in zip(points, points[1:]):
        dt = (b.time - a.time).total_seconds()
        if dt > max_interval:
            n = int(dt // max_interval)  # number of points to insert
            for k in range(1, n + 1):
                f = k / (n + 1)
                out.append(
                    TrackPoint(
                        time=a.time + timedelta(seconds=dt * f),
                        lat=a.lat + (b.lat - a.lat) * f,
                        lon=a.lon + (b.lon - a.lon) * f,
                        ele=None if a.ele is None or b.ele is None
                            else a.ele + (b.ele - a.ele) * f,
                    )
                )
        out.append(b)
    return out


# ---------------------------------------------------------------- overlap check

def video_time_range(video_path: str | Path) -> tuple[datetime, float]:
    """Return (start_utc, duration_seconds) read from the container via ffprobe."""
    start = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format_tags=creation_time",
         "-of", "default=nw=1:nk=1", str(video_path)],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    dur = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", str(video_path)],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    if not start:
        raise ValueError(f"{video_path}: no creation_time in container metadata")
    return _parse_iso(start), float(dur)


def check_overlap(points: list[TrackPoint], video_path: str | Path,
                  min_overlap: float = 1.0) -> None:
    """Raise if the GPX time span doesn't meaningfully overlap the video span.
    Catches the classic timezone-offset failure (NO_OVERLAP_GPS) *before* upload."""
    if not points:
        raise ValueError("empty GPX")
    v_start, v_dur = video_time_range(video_path)
    v_end = v_start + timedelta(seconds=v_dur)
    g_start, g_end = points[0].time, points[-1].time
    overlap = (min(v_end, g_end) - max(v_start, g_start)).total_seconds()
    if overlap < min_overlap:
        raise ValueError(
            f"video/GPX overlap only {overlap:.1f}s "
            f"(video {v_start:%H:%M:%S}–{v_end:%H:%M:%S}, "
            f"gpx {g_start:%H:%M:%S}–{g_end:%H:%M:%S}) — "
            f"likely a timezone offset; fix before upload."
        )


# ---------------------------------------------------------------- orchestration

def prepare(video_path: str, gpx_in: str, out_dir: str) -> list[str]:
    """Full gate: overlap check -> segment large gaps -> interpolate each ->
    write one GPX per segment. Returns paths of upload-ready GPX files."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    points = read_gpx(gpx_in)

    check_overlap(points, video_path)  # raises early on timezone mismatch

    written = []
    segments = segment_at_large_gaps(points)
    if len(segments) > 1:
        print(f"[gpx] {len(segments)-1} large gap(s) -> splitting into "
              f"{len(segments)} sequences")
    for i, seg in enumerate(segments):
        if len(seg) < 2:
            print(f"[gpx] segment {i} too short ({len(seg)} pts) — skipped")
            continue
        dense = interpolate(seg)
        remaining = find_gaps(dense, max_gap=5.0)
        if remaining:
            worst = max(g for _, g in remaining)
            print(f"[gpx] WARNING segment {i}: {len(remaining)} gap(s) still "
                  f">5s (worst {worst:.1f}s) — will likely FAIL")
        p = out / f"segment_{i:02d}.gpx"
        write_gpx(dense, p)
        written.append(str(p))
        print(f"[gpx] segment {i}: {len(seg)}->{len(dense)} pts -> {p.name}")
    return written


if __name__ == "__main__":
    import sys
    if len(sys.argv) != 4:
        sys.exit("usage: gpx_validate.py <video> <in.gpx> <out_dir>")
    for f in prepare(sys.argv[1], sys.argv[2], sys.argv[3]):
        print("ready:", f)

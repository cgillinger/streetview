"""
gpmf.py — pull the GoPro Max's embedded GPMF GPS track out of a .360.

Why this exists: the pipeline needs a (time, lat, lon) track for two things —
distance-based frame sampling (stitch.py) and the rawGpsTimeline telemetry sent
to the Publish API (uploader.py). When the user supplies an external .gpx we use
that; otherwise we fall back to the camera's own GPS, which lives in the GPMF
data stream (`gpmd`) inside the .360.

We don't parse GPMF binary ourselves — ExifTool already does it well. We drive
it with gpx.fmt (body-only trkpt lines) and re-emit a guaranteed-valid GPX 1.1
through gpx_validate.write_gpx(), reusing the same TrackPoint type the rest of
the pipeline speaks. See gpx.fmt for why the template is body-only.

Real-world note: GoPro emits GPSDateTime ~1 Hz even though raw GPS5 samples are
denser, so the extracted track is ~1 point/second. That's ample for a Street
View blue line (Google densifies on their side) and matches what gpx_validate's
gates were tuned for.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import gpx_validate
from gpx_validate import TrackPoint, _parse_iso

_FMT = Path(__file__).with_name("gpx.fmt")

# <trkpt lat="59.29" lon="18.07"><time>2024-07-27T16:49:25.584Z</time></trkpt>
_TRKPT = re.compile(
    r'<trkpt\s+lat="([^"]+)"\s+lon="([^"]+)"><time>([^<]+)</time></trkpt>'
)


def has_gpmf(video: str | Path) -> bool:
    """True if the container carries a GoPro GPMF (`gpmd`) data stream.
    Cheap pre-check so callers can decide GPMF-vs-external-GPX before spending
    an ExifTool pass over a gigabyte."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "d",
         "-show_entries", "stream=codec_tag_string",
         "-of", "default=nw=1:nk=1", str(video)],
        capture_output=True, text=True, check=True,
    ).stdout
    return "gpmd" in out.split()


def extract_points(video: str | Path) -> list[TrackPoint]:
    """Run ExifTool over the GPMF stream and return sorted TrackPoints.
    Empty list if the file has no usable GPS fixes."""
    proc = subprocess.run(
        ["exiftool", "-ee", "-api", "LargeFileSupport=1",
         "-p", str(_FMT), str(video)],
        capture_output=True, text=True,
    )
    # ExifTool returns non-zero on the trailing "tag not defined" minor
    # warnings even when extraction succeeded; rely on parsed output, not code.
    pts: list[TrackPoint] = []
    for m in _TRKPT.finditer(proc.stdout):
        lat, lon, t = m.groups()
        try:
            pts.append(TrackPoint(time=_parse_iso(t), lat=float(lat), lon=float(lon)))
        except ValueError:
            continue
    if not pts and proc.returncode != 0:
        # Nothing parsed AND ExifTool failed hard — surface its complaint.
        raise RuntimeError(
            f"exiftool extracted no GPS from {video}: "
            f"{proc.stderr.strip()[:300] or 'no gpmd fixes'}"
        )
    pts.sort(key=lambda p: p.time)
    return pts


def extract_gpx(video: str | Path, out_gpx: str | Path) -> str:
    """Extract GPMF GPS and write a well-formed GPX 1.1. Returns the path.
    Raises if the camera track has no fixes (caller should require an external
    GPX in that case)."""
    pts = extract_points(video)
    if not pts:
        raise RuntimeError(
            f"{video}: no embedded GPS — supply an external .gpx alongside it"
        )
    out_gpx = Path(out_gpx)
    out_gpx.parent.mkdir(parents=True, exist_ok=True)
    gpx_validate.write_gpx(pts, out_gpx)
    return str(out_gpx)


if __name__ == "__main__":
    import sys
    if len(sys.argv) not in (2, 3):
        sys.exit("usage: gpmf.py <video.360> [out.gpx]")
    if len(sys.argv) == 2:
        pts = extract_points(sys.argv[1])
        if not pts:
            sys.exit("no embedded GPS found")
        span = (pts[-1].time - pts[0].time).total_seconds()
        print(f"{len(pts)} fixes over {span:.0f}s  "
              f"{pts[0].time:%H:%M:%S}–{pts[-1].time:%H:%M:%S}  "
              f"start=({pts[0].lat:.5f},{pts[0].lon:.5f})")
    else:
        print("wrote", extract_gpx(sys.argv[1], sys.argv[2]))

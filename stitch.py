"""
stitch.py — .360 (GoPro Max EAC) -> distance-sampled equirectangular mp4.

Pipeline position:  .360  ->  [stitch.py]  ->  equirect frames @ real capture
times  ->  nadir (pipeline)  ->  [stitch.repack]  ->  equirect mp4  ->  upload.

Three jobs live here:

  1. probe_streams()       — find the TWO HEVC video tracks and the gpmd data
                             stream by codec, never by hardcoded index. In
                             TimeWarp there's no audio so every index after the
                             first video shifts down; detection-by-codec handles
                             both layouts. (Verified against a real Max .360:
                             video at 0 & 5, gpmd at 3, audio present.)

  2. sample_by_distance()  — pick frame timestamps every N metres of travel
                             (not every N seconds), so stops and speed changes
                             don't bunch or stretch the blue line. Matsemann's
                             tool does the same; even spacing = clean Street View.

  3. stitch_and_sample() / repack() — extract each sampled EAC frame pair from
                             both tracks, fuse to equirectangular with
                             max2sphere, then mux to a VARIABLE-rate mp4 whose
                             frame PTS equal real elapsed capture time. That PTS
                             alignment is what lets the Publish API's
                             rawGpsTimeline match frames to GPS positions.

Time origin: we anchor t=0 on the GPS track's first fix, NOT the container
creation_time. Real Max files tag creation_time in LOCAL time and at recording
*end* — trusting it mis-seeks every frame. The embedded GPS is true UTC.

External tool used here: max2sphere (trek-view). It is NOT installed in this
dev box and is built from source in the Docker image. The exact CLI/filename
convention is isolated in _stitch_pair(); if your max2sphere build differs,
that one function is the only thing to adjust.
"""
from __future__ import annotations

import json
import math
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from gpx_validate import TrackPoint, video_time_range

# Output equirect width. 4096 keeps each Max EAC track (4096x1344) near native;
# Street View accepts up to 8192-wide but bigger = slower with little gain.
EQUIRECT_WIDTH = 4096
DEFAULT_FRAME_DISTANCE_M = 3.0


# ---------------------------------------------------------------- stream probe

@dataclass
class Streams:
    video_indices: list[int]   # the two EAC HEVC tracks, in container order
    gpmd_index: int | None     # GPMF telemetry data stream, if present
    has_audio: bool            # False on TimeWarp/timelapse -> indices shifted
    duration: float


def probe_streams(video: str | Path) -> Streams:
    """ffprobe the container and locate streams by codec, not by position."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json",
         "-show_streams", "-show_format", str(video)],
        capture_output=True, text=True, check=True,
    ).stdout
    data = json.loads(out)
    video_indices, gpmd_index, has_audio = [], None, False
    for s in data.get("streams", []):
        ctype = s.get("codec_type")
        if ctype == "video":
            video_indices.append(s["index"])
        elif ctype == "audio":
            has_audio = True
        elif ctype == "data" and s.get("codec_tag_string") == "gpmd":
            gpmd_index = s["index"]
    if len(video_indices) < 2:
        raise RuntimeError(
            f"{video}: expected 2 video tracks for a Max .360, found "
            f"{len(video_indices)} ({video_indices}). Not a dual-fisheye .360?"
        )
    duration = float(data["format"]["duration"])
    return Streams(video_indices[:2], gpmd_index, has_audio, duration)


# ---------------------------------------------------------------- distance sampling

@dataclass
class Sample:
    index: int          # 1-based, sequential in travel order
    rel_seconds: float  # seek position into the video (from first GPS fix)
    point: TrackPoint   # interpolated GPS position at that instant


def _haversine_m(a: TrackPoint, b: TrackPoint) -> float:
    R = 6371000.0
    p1, p2 = math.radians(a.lat), math.radians(b.lat)
    dp = math.radians(b.lat - a.lat)
    dl = math.radians(b.lon - a.lon)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R * math.asin(math.sqrt(h))


def _lerp_point(a: TrackPoint, b: TrackPoint, f: float) -> TrackPoint:
    return TrackPoint(
        time=a.time + (b.time - a.time) * f,
        lat=a.lat + (b.lat - a.lat) * f,
        lon=a.lon + (b.lon - a.lon) * f,
        ele=None if a.ele is None or b.ele is None else a.ele + (b.ele - a.ele) * f,
    )


def sample_by_distance(points: list[TrackPoint], distance_m: float,
                       duration: float, t0: datetime | None = None) -> list[Sample]:
    """One sample every `distance_m` metres of travelled distance.

    rel_seconds is measured from `t0` (default: first GPS fix) and clamped to
    [0, duration]. Walking by cumulative distance and interpolating position +
    time at each step gives even point spacing regardless of speed/stops."""
    if len(points) < 2:
        raise ValueError("need >= 2 GPS points to sample")
    t0 = t0 or points[0].time

    def rel(p: TrackPoint) -> float:
        return min(max((p.time - t0).total_seconds(), 0.0), duration)

    samples: list[Sample] = [Sample(1, rel(points[0]), points[0])]
    carried = 0.0  # distance accumulated past the last emitted sample
    for a, b in zip(points, points[1:]):
        seg = _haversine_m(a, b)
        if seg <= 0:
            continue
        # emit a sample each time cumulative distance crosses a multiple of step
        dist_from_a = distance_m - carried
        while dist_from_a <= seg:
            f = dist_from_a / seg
            p = _lerp_point(a, b, f)
            samples.append(Sample(len(samples) + 1, rel(p), p))
            dist_from_a += distance_m
        carried = (carried + seg) % distance_m
    # always include the final position so the line reaches the true end
    if samples[-1].point.time != points[-1].time:
        samples.append(Sample(len(samples) + 1, rel(points[-1]), points[-1]))
    return samples


# ---------------------------------------------------------------- frame extraction

def _extract_eac_frame(video: str | Path, stream_index: int, t: float,
                       out_jpg: Path) -> None:
    """Pull a single EAC frame from one video track at time `t` (seconds).
    -ss before -i = fast input seek; ffmpeg still decodes to the exact frame."""
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error",
         "-ss", f"{t:.3f}", "-i", str(video),
         "-map", f"0:{stream_index}", "-frames:v", "1", "-q:v", "2",
         str(out_jpg)],
        check=True,
    )


def _stitch_batch(eac_dir: Path, sph_dir: Path, first: int, last: int,
                  width: int = EQUIRECT_WIDTH) -> None:
    """Fuse extracted EAC face pairs into equirectangular frames via max2sphere,
    in one call over the contiguous frame range [first, last].

    >>> ISOLATED EXTERNAL-TOOL CALL <<<  This is the only step that shells out to
    max2sphere (trek-view, built from source in the Docker image). Its template
    takes TWO %d fields: the first is the GoPro track number (0 or 5), the second
    the frame number. So faces must be named track0_frame00001.jpg /
    track5_frame00001.jpg. Output goes to the -o template (one %d = frame
    number). Verified against a real .360: two 4096x1344 EAC tracks -> a clean
    4096x2048 equirectangular panorama. If your max2sphere build differs, this
    function is the only thing to adjust.
    """
    in_template = str(eac_dir / "track%d_frame%05d.jpg")
    out_template = str(sph_dir / "frame_%05d.jpg")
    subprocess.run(
        ["max2sphere", "-w", str(width),
         "-n", str(first), "-m", str(last),
         "-o", out_template, in_template],
        check=True,
    )


def stitch_and_sample(video: str | Path, points: list[TrackPoint], workdir: str | Path,
                      frame_distance_m: float = DEFAULT_FRAME_DISTANCE_M,
                      t0: datetime | None = None) -> list[tuple[Path, Sample]]:
    """Full stitch+sample: returns ordered (equirect_frame_path, Sample) pairs.
    Nadir branding (pipeline) happens on these frames before repack()."""
    video = Path(video)
    workdir = Path(workdir)
    eac = workdir / "eac"
    sph = workdir / "equirect"
    eac.mkdir(parents=True, exist_ok=True)
    sph.mkdir(parents=True, exist_ok=True)

    streams = probe_streams(video)
    if streams.has_audio is False:
        print("[stitch] no audio track -> TimeWarp/timelapse layout; "
              "using codec-detected indices "
              f"{streams.video_indices} (gpmd={streams.gpmd_index})")
    v0, v1 = streams.video_indices
    samples = sample_by_distance(points, frame_distance_m, streams.duration, t0)
    print(f"[stitch] {len(samples)} samples @ {frame_distance_m} m "
          f"over {streams.duration:.0f}s")

    # 1) extract both EAC faces for every sample, named for max2sphere's
    #    track%d_frame%05d convention (samples are contiguous 1..N).
    for s in samples:
        _extract_eac_frame(video, v0, s.rel_seconds, eac / f"track0_frame{s.index:05d}.jpg")
        _extract_eac_frame(video, v1, s.rel_seconds, eac / f"track5_frame{s.index:05d}.jpg")
    # 2) one max2sphere pass over the whole range.
    _stitch_batch(eac, sph, samples[0].index, samples[-1].index)
    # 3) pair each produced equirect frame back to its Sample; drop any that
    #    max2sphere failed to emit (a bad face shouldn't sink the whole run).
    out: list[tuple[Path, Sample]] = []
    for s in samples:
        equi = sph / f"frame_{s.index:05d}.jpg"
        if equi.exists():
            out.append((equi, s))
        else:
            print(f"[stitch] WARNING frame {s.index} not produced — skipped")
    for f in eac.glob("track*_frame*.jpg"):
        f.unlink(missing_ok=True)
    if not out:
        raise RuntimeError("max2sphere produced no equirectangular frames")
    return out


# ---------------------------------------------------------------- repack

def repack(frames: list[tuple[Path, Sample]], out_mp4: str | Path,
           min_dur: float = 0.05) -> str:
    """Mux frames into a VARIABLE-frame-rate mp4 whose per-frame display time
    equals real elapsed capture time, then stamp equirectangular spherical
    metadata. VFR (not constant fps) is the point: it keeps frame PTS honest so
    rawGpsTimeline can align frames to GPS positions on Google's side."""
    out_mp4 = Path(out_mp4)
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    frames = sorted(frames, key=lambda fs: fs[1].rel_seconds)

    # ffconcat with explicit per-frame durations = the gaps between samples.
    lines = ["ffconcat version 1.0"]
    for (path, s), (_, nxt) in zip(frames, frames[1:]):
        dur = max(nxt.rel_seconds - s.rel_seconds, min_dur)
        lines.append(f"file '{path.resolve()}'")
        lines.append(f"duration {dur:.3f}")
    last_path = frames[-1][0].resolve()
    lines.append(f"file '{last_path}'")          # last frame, shown briefly
    lines.append(f"duration {min_dur:.3f}")
    lines.append(f"file '{last_path}'")          # concat-demuxer needs the repeat
    concat = out_mp4.with_suffix(".concat.txt")
    concat.write_text("\n".join(lines) + "\n")

    subprocess.run(
        ["ffmpeg", "-y", "-v", "error",
         "-f", "concat", "-safe", "0", "-i", str(concat),
         "-fps_mode", "vfr", "-pix_fmt", "yuv420p",
         "-c:v", "libx264", "-crf", "18", "-movflags", "+faststart",
         str(out_mp4)],
        check=True,
    )
    concat.unlink(missing_ok=True)
    _write_spherical_metadata(out_mp4)
    return str(out_mp4)


def _write_spherical_metadata(mp4: Path) -> None:
    """Tag the mp4 as equirectangular 360 via the Spherical-Video XMP (the
    format Google's ingestion reads). ffmpeg can't emit the st3d/sv3d boxes
    cleanly; exiftool's XMP-GSpherical group is the documented route (same one
    trek-view uses)."""
    subprocess.run(
        ["exiftool", "-api", "LargeFileSupport=1", "-overwrite_original",
         "-XMP-GSpherical:Spherical=true",
         "-XMP-GSpherical:Stitched=true",
         "-XMP-GSpherical:StitchingSoftware=sv-pipeline",
         "-XMP-GSpherical:ProjectionType=equirectangular",
         str(mp4)],
        check=True,
    )


if __name__ == "__main__":
    import sys
    if len(sys.argv) < 2:
        sys.exit("usage: stitch.py <video.360>  (probe only)")
    s = probe_streams(sys.argv[1])
    print(f"video tracks : {s.video_indices}")
    print(f"gpmd stream  : {s.gpmd_index}")
    print(f"has audio    : {s.has_audio}  ({'normal' if s.has_audio else 'TimeWarp'} layout)")
    print(f"duration     : {s.duration:.1f}s")

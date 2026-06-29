"""
pipeline_example.py — where gpx_validate + nadir slot into the full flow.

Full chain:  .360  ->  stitch  ->  sample frames by distance  ->  nadir
             ->  repack  ->  GPS gate  ->  upload (Publish API)  ->  poll

This file only wires the two pieces you asked about (nadir + GPS gate)
around placeholders for the stitch / sample / upload steps, which come
from max2sphere + the Street View Publish API client.
"""

from pathlib import Path
import gpx_validate
import nadir

LOGO = "assets/logo_square.png"
NADIR_PCT = 25.0


def process_360(dot360: str, gpx_raw: str, work: str):
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)

    # 1. STITCH  .360 (EAC) -> equirectangular frames
    #    via max2sphere / gopromax ffmpeg fork. ffprobe the stream indices
    #    first — they shift in TimeWarp (no audio track).
    frames_dir = stitch_and_sample(dot360, work / "frames")   # <- your step

    # 2. NADIR — polar-warped logo on each sampled frame (proper round look)
    branded = work / "branded"
    branded.mkdir(exist_ok=True)
    for f in sorted(frames_dir.glob("*.jpg")):
        nadir.apply_nadir_frame(str(f), LOGO, str(branded / f.name), NADIR_PCT)

    # 3. REPACK frames -> equirectangular mp4 (add spherical metadata)
    video = repack(branded, work / "stitched.mp4")            # <- your step

    # 4. GPS GATE — overlap check, split large gaps, interpolate small ones.
    #    Returns one upload-ready GPX per continuous segment.
    gpx_segments = gpx_validate.prepare(str(video), gpx_raw, str(work / "gpx"))

    # 5. UPLOAD each segment via photoSequence:startUpload -> :create
    #    Prefer embedding CAMM in the video (gpsSource=CAMERA_MOTION_METADATA_TRACK,
    #    no rawGpsTimeline needed). Otherwise pass the segment GPX as rawGpsTimeline
    #    + captureTimeOverride = first GPX timestamp.
    for seg in gpx_segments:
        seq_id = upload_to_streetview(video, seg)             # <- your step
        print("uploaded:", seq_id)
    # 6. POLL GetPhotoSequence until PROCESSED / FAILED.


# --- placeholders for the steps outside the scope of this answer -------------
def stitch_and_sample(dot360, out):   raise NotImplementedError  # max2sphere
def repack(frames, out):              raise NotImplementedError  # ffmpeg
def upload_to_streetview(video, gpx): raise NotImplementedError  # Publish API


if __name__ == "__main__":
    import sys
    process_360(sys.argv[1], sys.argv[2], sys.argv[3])

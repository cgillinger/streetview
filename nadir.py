"""
nadir.py — burn a logo into the nadir (down-pole) of equirectangular output.

Two paths:
  apply_nadir_video()  — fast, flat overlay onto the bottom strip of a video.
                         Good enough: the nadir is so distorted that a centred
                         logo reads as a disc when viewed looking down.
  apply_nadir_frame()  — proper polar-warped patch for a single equirect frame.
                         Use this in the per-frame stage (after distance
                         sampling, before re-packing to video) for a logo that
                         looks round and upright in a 360 viewer.

Requires ffmpeg + ImageMagick v7 (`magick`) in PATH.
"""

from __future__ import annotations
import subprocess
from pathlib import Path


def _dims(video: str) -> tuple[int, int]:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height",
         "-of", "csv=p=0:s=x", video],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    w, h = out.split("x")
    return int(w), int(h)


# ---------------------------------------------------------------- video (flat)

def apply_nadir_video(video_in: str, logo: str, video_out: str,
                      size_pct: float = 25.0) -> str:
    """Overlay `logo` centred on the bottom `size_pct`% of the frame height.
    Copies through the GPMF/CAMM data stream so telemetry survives."""
    w, h = _dims(video_in)
    patch_h = int(h * size_pct / 100)
    # full-width strip, height = patch_h, logo centred horizontally
    flt = (
        f"[1:v]scale=-1:{patch_h}[lg];"
        f"[0:v][lg]overlay=(W-w)/2:H-h:format=auto[v]"
    )
    subprocess.run(
        ["ffmpeg", "-y", "-i", video_in, "-i", logo,
         "-filter_complex", flt,
         "-map", "[v]", "-map", "0:a?",     # audio if present
         "-map", "0:3?",                    # GPMF/data stream if present
         "-copy_unknown", "-c:a", "copy", "-c:d", "copy",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "18",
         video_out],
        check=True,
    )
    return video_out


# ---------------------------------------------------------------- frame (warped)

def apply_nadir_frame(frame_in: str, logo: str, frame_out: str,
                      size_pct: float = 25.0) -> str:
    """Polar-warp a square `logo` into the equirect bottom strip and composite.

    DePolar maps a disc -> rectangular strip, which is exactly how the
    equirect bottom row wraps to the south pole. The warped strip is then
    stretched to full image width and laid over the bottom `size_pct`% rows.
    """
    img_w, img_h = _imagemagick_dims(frame_in)
    strip_h = int(img_h * size_pct / 100)

    tmp = Path(frame_out).with_suffix(".nadir.png")
    # 1) square logo -> polar strip; 2) resize to full width x strip height
    subprocess.run(
        ["magick", logo,
         "-virtual-pixel", "none",
         "-distort", "DePolar", "0",
         "-resize", f"{img_w}x{strip_h}!",
         str(tmp)],
        check=True,
    )
    # composite at the very bottom (south pole)
    subprocess.run(
        ["magick", frame_in, str(tmp),
         "-gravity", "South", "-composite",
         frame_out],
        check=True,
    )
    tmp.unlink(missing_ok=True)
    return frame_out


def _imagemagick_dims(path: str) -> tuple[int, int]:
    out = subprocess.run(
        ["magick", "identify", "-format", "%w %h", path],
        capture_output=True, text=True, check=True,
    ).stdout.split()
    return int(out[0]), int(out[1])


if __name__ == "__main__":
    import sys
    if len(sys.argv) < 4:
        sys.exit("usage: nadir.py <video|frame> <in> <logo> <out> [size_pct]")
    mode, src, logo, dst = sys.argv[1:5]
    pct = float(sys.argv[5]) if len(sys.argv) > 5 else 25.0
    if mode == "video":
        print(apply_nadir_video(src, logo, dst, pct))
    elif mode == "frame":
        print(apply_nadir_frame(src, logo, dst, pct))
    else:
        sys.exit("mode must be 'video' or 'frame'")

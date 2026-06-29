"""
uploader.py — Street View Publish API: upload a video sequence and poll status.

Flow (REST, talked directly — the discovery doc is thin and a streamed upload of
a multi-GB file is cleaner with requests):

  1. photoSequence:startUpload      -> { uploadUrl }
  2. POST the video bytes to uploadUrl  (streamed, not buffered in RAM)
  3. photoSequence:create?inputType=VIDEO
        body = uploadReference + telemetry (rawGpsTimeline) + captureTimeOverride
        -> returns a long-running Operation; its name IS the sequence id
  4. GetPhotoSequence(id) until PROCESSED / FAILED, persisting state + failureReason

Telemetry is pluggable (TelemetryStrategy). rawGpsTimeline is the primary path:
we already produce clean per-segment GPX, which maps 1:1 to Pose entries, and it
needs no binary muxing. CAMM (self-contained, straight-to-PROCESSING) is left as
a documented seam — swap the strategy, nothing else changes.

Nothing here could be exercised live in the dev box (needs your OAuth token), so
every step logs its raw response and failures are surfaced verbatim.
"""
from __future__ import annotations

import json
import time
from datetime import timezone
from pathlib import Path
from typing import Protocol

import requests

import auth
from gpx_validate import TrackPoint, read_gpx

BASE = "https://streetviewpublish.googleapis.com/v1"

# Terminal processing states from the API.
TERMINAL = {"PROCESSED", "FAILED"}


def _rfc3339(point_time) -> str:
    return point_time.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# ---------------------------------------------------------------- telemetry seam

class TelemetryStrategy(Protocol):
    """Produces the fields of the PhotoSequence body that describe GPS."""
    def fields(self, points: list[TrackPoint]) -> dict: ...


class RawGpsTimeline:
    """Primary strategy: send the GPS track inline as rawGpsTimeline.

    gpsSource=PHOTO_SEQUENCE tells Google the timeline (not an in-video CAMM
    track) is the source of truth. captureTimeOverride pins the sequence start
    to the first GPS fix — the fix for the 'PENDING forever' failure mode where
    a wrong capture time stops frame/GPS alignment."""

    def fields(self, points: list[TrackPoint]) -> dict:
        poses = []
        for p in points:
            pose = {
                "latLngPair": {"latitude": p.lat, "longitude": p.lon},
                "gpsRecordTimestampUnixEpoch": _rfc3339(p.time),
            }
            if p.ele is not None:
                pose["altitude"] = p.ele
            poses.append(pose)
        return {
            "gpsSource": "PHOTO_SEQUENCE",
            "rawGpsTimeline": poses,
            "captureTimeOverride": _rfc3339(points[0].time),
        }


class Camm:
    """Future strategy: telemetry already muxed into the mp4 as a CAMM track.

    Then no rawGpsTimeline is sent and Google reads motion metadata straight
    from the file (sequence goes directly to PROCESSING). Implementing it means
    writing a CAMM sample muxer + setting this gpsSource; the rest of the
    uploader is unchanged."""

    def fields(self, points: list[TrackPoint]) -> dict:
        raise NotImplementedError(
            "CAMM muxing not implemented — use RawGpsTimeline (default). "
            "See CLAUDE_TASK.md §5; this is the documented swap-in point."
        )


# ---------------------------------------------------------------- API client

class Uploader:
    def __init__(self, token_path: str | None = None, client_secret: str | None = None):
        kw = {}
        if token_path:
            kw["token_path"] = token_path
        if client_secret:
            kw["client_secret"] = client_secret
        self._auth_kw = kw

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {auth.bearer_token(**self._auth_kw)}"}

    def _post(self, url: str, **kw) -> dict:
        r = requests.post(url, headers=self._headers(), timeout=60, **kw)
        return self._json_or_raise(r)

    def _get(self, url: str, **kw) -> dict:
        r = requests.get(url, headers=self._headers(), timeout=60, **kw)
        return self._json_or_raise(r)

    @staticmethod
    def _json_or_raise(r: requests.Response) -> dict:
        if r.status_code >= 400:
            raise RuntimeError(f"API {r.status_code} {r.request.method} "
                               f"{r.request.url}\n{r.text[:1000]}")
        return r.json() if r.content else {}

    # ---- the four steps -------------------------------------------------

    def start_upload(self) -> str:
        """Step 1: reserve an upload URL."""
        ref = self._post(f"{BASE}/photoSequence:startUpload")
        url = ref.get("uploadUrl")
        if not url:
            raise RuntimeError(f"startUpload returned no uploadUrl: {ref}")
        print(f"[upload] got upload url")
        return url

    def upload_bytes(self, upload_url: str, video_path: str | Path) -> None:
        """Step 2: stream the video to the reserved URL (raw protocol)."""
        video_path = Path(video_path)
        size = video_path.stat().st_size
        headers = self._headers()
        headers.update({
            "Content-Type": "video/mp4",
            "X-Goog-Upload-Protocol": "raw",
            "X-Goog-Upload-Content-Length": str(size),
        })
        print(f"[upload] sending {size/1e6:.1f} MB ...")
        with video_path.open("rb") as f:
            r = requests.post(upload_url, headers=headers, data=f, timeout=None)
        self._json_or_raise(r)
        print("[upload] bytes accepted")

    def create_sequence(self, upload_url: str, points: list[TrackPoint],
                        telemetry: TelemetryStrategy) -> str:
        """Step 3: create the VIDEO sequence; return its sequence id."""
        body = {"uploadReference": {"uploadUrl": upload_url}}
        body.update(telemetry.fields(points))
        op = self._post(f"{BASE}/photoSequence",
                        params={"inputType": "VIDEO"},
                        json=body)
        # create returns a long-running Operation; its name is the sequence id.
        seq_id = op.get("name") or op.get("sequenceId")
        if not seq_id:
            raise RuntimeError(f"create returned no operation name: {op}")
        print(f"[upload] created sequence {seq_id}")
        return seq_id

    def get_status(self, sequence_id: str) -> tuple[str, str | None]:
        """Step 4 (single poll): return (processing_state, failure_reason).

        GetPhotoSequence returns an Operation while still processing; once done
        the PhotoSequence is in operation.response. Handle both shapes."""
        resp = self._get(f"{BASE}/{sequence_id}", params={"view": "BASIC"})
        seq = resp.get("response", resp)        # unwrap Operation if present
        if resp.get("done") is False:
            return "PROCESSING", None
        state = seq.get("processingState", "PROCESSING")
        reason = seq.get("failureReason")
        if resp.get("error") and state not in TERMINAL:
            # operation-level error (rare) — treat as failed, surface message
            return "FAILED", json.dumps(resp["error"])[:300]
        return state, reason


# ---------------------------------------------------------------- orchestration helpers

def upload_segment(video: str | Path, gpx_segment: str | Path,
                   uploader: Uploader | None = None,
                   telemetry: TelemetryStrategy | None = None) -> str:
    """Upload one (video, segment-GPX) pair. Returns the sequence id.
    Does not poll — the caller persists the id and polls separately so a crash
    between upload and completion is recoverable."""
    uploader = uploader or Uploader()
    telemetry = telemetry or RawGpsTimeline()
    points = read_gpx(gpx_segment)
    if not points:
        raise ValueError(f"{gpx_segment}: no GPS points to attach")
    url = uploader.start_upload()
    uploader.upload_bytes(url, video)
    return uploader.create_sequence(url, points, telemetry)


def poll_until_done(sequence_id: str, uploader: Uploader | None = None,
                    interval: float = 30.0, timeout: float = 6 * 3600,
                    on_update=None) -> tuple[str, str | None]:
    """Block-poll one sequence to a terminal state. For long Google-side
    processing prefer the stateful --refresh-status loop in pipeline.py; this is
    for a single synchronous run."""
    uploader = uploader or Uploader()
    waited = 0.0
    while True:
        state, reason = uploader.get_status(sequence_id)
        if on_update:
            on_update(state, reason)
        if state in TERMINAL:
            return state, reason
        if waited >= timeout:
            return state, "poll timeout (still processing on Google's side)"
        time.sleep(interval)
        waited += interval


if __name__ == "__main__":
    import sys
    if len(sys.argv) == 3:                       # upload.py <video.mp4> <segment.gpx>
        sid = upload_segment(sys.argv[1], sys.argv[2])
        print("sequence:", sid)
    elif len(sys.argv) == 2:                     # upload.py <sequenceId>   (status)
        st, why = Uploader().get_status(sys.argv[1])
        print(f"{st}  {why or ''}")
    else:
        sys.exit("usage: uploader.py <video.mp4> <segment.gpx> | uploader.py <sequenceId>")

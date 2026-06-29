"""
auth.py — OAuth2 for the Street View Publish API.

The Publish API has no API-key mode: every call is made *as a user*, so we need
OAuth2 with a refresh token. The flow is interactive exactly once (browser
consent on a machine you can click on); after that the saved refresh token
renews access tokens silently forever — no more human steps. That single manual
step is the only one in the whole pipeline (see README §3).

Files:
  client_secret.json  — the OAuth *client* (Desktop app) you download from GCP.
  gsv_token.json      — the saved *user* credentials incl. refresh_token. Created
                        by `python auth.py`, read by everything else. Secret.

Usage:
  python auth.py                     # one-time interactive consent -> gsv_token.json
  creds = load_credentials(...)      # in code: returns valid, refreshed creds
"""
from __future__ import annotations

import os
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = ["https://www.googleapis.com/auth/streetviewpublish"]

DEFAULT_CLIENT_SECRET = os.environ.get("GSV_CLIENT_SECRET", "secrets/client_secret.json")
DEFAULT_TOKEN = os.environ.get("GSV_TOKEN", "secrets/gsv_token.json")


def _save(creds: Credentials, token_path: str | Path) -> None:
    p = Path(token_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(creds.to_json())
    try:
        p.chmod(0o600)   # it carries a refresh token — keep it private
    except OSError:
        pass


def authorize(client_secret: str | Path = DEFAULT_CLIENT_SECRET,
              token_path: str | Path = DEFAULT_TOKEN) -> Credentials:
    """Run the one-time interactive consent flow and persist the refresh token.
    Opens a local browser; falls back to console (paste-the-URL) over SSH."""
    if not Path(client_secret).exists():
        raise FileNotFoundError(
            f"{client_secret} not found — download an OAuth *Desktop app* client "
            f"from Google Cloud Console (see README §3) and place it there."
        )
    flow = InstalledAppFlow.from_client_secrets_file(str(client_secret), SCOPES)
    try:
        creds = flow.run_local_server(port=0, prompt="consent",
                                      access_type="offline")
    except Exception:
        # headless box (no browser to open): print a URL to paste instead
        creds = flow.run_console()
    if not creds.refresh_token:
        raise RuntimeError(
            "no refresh_token returned — revoke the app's prior grant at "
            "myaccount.google.com/permissions and re-run, or ensure "
            "access_type=offline + prompt=consent."
        )
    _save(creds, token_path)
    print(f"[auth] saved refresh token -> {token_path}")
    return creds


def load_credentials(client_secret: str | Path = DEFAULT_CLIENT_SECRET,
                     token_path: str | Path = DEFAULT_TOKEN,
                     interactive: bool = False) -> Credentials:
    """Return valid credentials for API calls, refreshing the access token
    silently when needed. Raises if no token exists yet (run `auth.py` first),
    unless interactive=True, in which case it kicks off the consent flow."""
    token_path = Path(token_path)
    if not token_path.exists():
        if interactive:
            return authorize(client_secret, token_path)
        raise FileNotFoundError(
            f"{token_path} not found — run `python auth.py` once to grant access."
        )
    creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)
    if not creds.valid:
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
            _save(creds, token_path)   # persist the rotated access token
        else:
            raise RuntimeError(
                f"{token_path} invalid and not refreshable — re-run `python auth.py`."
            )
    return creds


def bearer_token(**kw) -> str:
    """Convenience for the raw-REST uploader: a fresh access token string."""
    return load_credentials(**kw).token


if __name__ == "__main__":
    authorize()

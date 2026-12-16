import json
import os
import urllib.error
import urllib.parse
import urllib.request
from google.oauth2.credentials import Credentials

TOKEN_FILE = os.environ.get("TOKEN_FILE", "token.json")
YOUTUBE_TOKEN_FILE = os.environ.get("YOUTUBE_TOKEN_FILE", "youtube_token.json")

SCOPES = [
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube",
]

YOUTUBE_SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube",
]


def _refresh_via_http(creds: Credentials, path: str) -> Credentials:
    data = urllib.parse.urlencode({
        "client_id": creds.client_id,
        "client_secret": creds.client_secret,
        "refresh_token": creds.refresh_token,
        "grant_type": "refresh_token",
    }).encode("utf-8")
    req = urllib.request.Request(
        creds.token_uri or "https://oauth2.googleapis.com/token",
        data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        rt = creds.refresh_token or ""
        print(
            f"[AUTH DEBUG] file={path} client_id={creds.client_id} "
            f"rt_len={len(rt)} rt_head={rt[:10]} rt_tail={rt[-6:]} "
            f"http_status={exc.code} body={err_body}"
        )
        raise

    creds.token = payload["access_token"]
    with open(path, "w") as fh:
        fh.write(creds.to_json())
    return creds


def get_credentials() -> Credentials:
    if not os.path.exists(TOKEN_FILE):
        raise FileNotFoundError(f"{TOKEN_FILE} not found.")

    creds = Credentials.from_authorized_user_file(TOKEN_FILE)
    if creds.expired and creds.refresh_token:
        return _refresh_via_http(creds, TOKEN_FILE)

    return creds


def get_youtube_credentials() -> Credentials:
    if not os.path.exists(YOUTUBE_TOKEN_FILE):
        return get_credentials()

    creds = Credentials.from_authorized_user_file(YOUTUBE_TOKEN_FILE)
    if creds.expired and creds.refresh_token:
        return _refresh_via_http(creds, YOUTUBE_TOKEN_FILE)

    return creds

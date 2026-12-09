"""
Publishes a video (Reel) to Instagram via the Meta Graph API.
Supports optional custom thumbnail via cover_url.
"""

import logging
import os
import time

import requests
from dotenv import load_dotenv

from utils import retry_on_transient

load_dotenv()

logger = logging.getLogger(__name__)

GRAPH_API_VERSION = "v27.0"
BASE_URL = f"https://graph.facebook.com/{GRAPH_API_VERSION}"

IG_USER_ID = os.environ.get("IG_BUSINESS_ACCOUNT_ID", "").strip()
ACCESS_TOKEN = os.environ.get("META_ACCESS_TOKEN", "").strip()
_AUTH_HEADERS = {"Authorization": f"Bearer {ACCESS_TOKEN}"}

_POLL_INTERVAL_SECONDS = 10
_MAX_POLL_ATTEMPTS = 30  # 5 minutes max


@retry_on_transient(max_attempts=3, base_delay=5.0)
def _create_container(
    video_public_url: str, caption: str, cover_url: str | None = None
) -> str:
    """Step 1: create the media container and return its ID."""
    payload = {
        "media_type": "REELS",
        "video_url": video_public_url,
        "caption": caption,
        "share_to_feed": True,
    }
    if cover_url:
        payload["cover_url"] = cover_url

    resp = requests.post(
        f"{BASE_URL}/{IG_USER_ID}/media",
        json=payload,
        headers=_AUTH_HEADERS,
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()["id"]


@retry_on_transient(max_attempts=3, base_delay=5.0)
def _get_container_status(container_id: str) -> str:
    """Return the current status_code for a media container."""
    resp = requests.get(
        f"{BASE_URL}/{container_id}",
        params={"fields": "status_code"},
        headers=_AUTH_HEADERS,
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json().get("status_code", "UNKNOWN")


@retry_on_transient(max_attempts=3, base_delay=5.0)
def _publish_container(container_id: str) -> str:
    """Step 3: publish the container and return the published media ID."""
    resp = requests.post(
        f"{BASE_URL}/{IG_USER_ID}/media_publish",
        json={"creation_id": container_id},
        headers=_AUTH_HEADERS,
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()["id"]


def publish_reel(
    video_public_url: str, caption: str, cover_url: str | None = None
) -> str:
    """Upload and publish a Reel with optional custom cover image."""
    if not IG_USER_ID or not ACCESS_TOKEN:
        raise ValueError(
            "IG_BUSINESS_ACCOUNT_ID and META_ACCESS_TOKEN must be set in .env"
        )

    logger.info("  Creating Instagram media container...")
    container_id = _create_container(video_public_url, caption, cover_url=cover_url)
    logger.info("  Container ID: %s", container_id)

    logger.info("  Waiting for Instagram to process video...")
    for attempt in range(_MAX_POLL_ATTEMPTS):
        status = _get_container_status(container_id)

        if status == "FINISHED":
            logger.info("  Processing complete after ~%ds.", attempt * _POLL_INTERVAL_SECONDS)
            break
        if status == "ERROR":
            raise RuntimeError(
                f"Instagram failed to process video (container {container_id}). "
                "Check video/cover format."
            )

        logger.debug("  Status: %s (attempt %d/%d)", status, attempt + 1, _MAX_POLL_ATTEMPTS)
        time.sleep(_POLL_INTERVAL_SECONDS)
    else:
        raise TimeoutError(
            f"Instagram video processing timed out after "
            f"{_MAX_POLL_ATTEMPTS * _POLL_INTERVAL_SECONDS}s (container {container_id})."
        )

    logger.info("  Publishing Reel...")
    media_id = _publish_container(container_id)
    logger.info("  Reel published. Media ID: %s", media_id)
    return media_id

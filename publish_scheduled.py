"""
STEP 2 of the pipeline. Checks publish_queue.json and goes live at scheduled time.
"""

import logging
import os
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv
from googleapiclient.discovery import build

from auth import get_credentials, get_youtube_credentials
from instagram_uploader import publish_reel
from utils import load_json, save_json

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)

TIMEZONE_STR = os.environ.get("TIMEZONE", "Asia/Kolkata")
QUEUE_FILE = "publish_queue.json"
QUEUE_PRUNE_DAYS = int(os.environ.get("QUEUE_PRUNE_DAYS", "30"))


def set_youtube_public(youtube, video_id: str) -> None:
    youtube.videos().update(
        part="status",
        body={"id": video_id, "status": {"privacyStatus": "public"}},
    ).execute()


def revoke_drive_public_access(drive, file_id: str) -> None:
    try:
        perms = drive.permissions().list(fileId=file_id, fields="permissions(id, type)").execute()
        for perm in perms.get("permissions", []):
            if perm.get("type") == "anyone":
                drive.permissions().delete(fileId=file_id, permissionId=perm["id"]).execute()
                logger.info("  Revoked public Drive access for file %s", file_id)
                return
        logger.debug("  No public permission found for file %s (already revoked?)", file_id)
    except Exception as exc:
        logger.warning("  Could not revoke Drive permission for %s: %s", file_id, exc)


def prune_queue(queue: list[dict]) -> list[dict]:
    cutoff = datetime.now(timezone.utc) - timedelta(days=QUEUE_PRUNE_DAYS)
    before = len(queue)
    queue = [
        item for item in queue
        if not item.get("published")
        or datetime.fromisoformat(item["go_live_at"]) >= cutoff
    ]
    pruned = before - len(queue)
    if pruned:
        logger.info("Pruned %d old published entries from queue.", pruned)
    return queue


def main() -> None:
    from zoneinfo import ZoneInfo

    tz = ZoneInfo(TIMEZONE_STR)
    now = datetime.now(tz)

    queue = load_json(QUEUE_FILE, [])
    due = [
        item for item in queue
        if not item.get("published")
        and datetime.fromisoformat(item["go_live_at"]) <= now
    ]

    if not due:
        logger.info("Nothing due yet.")
        return

    creds = get_credentials()
    yt_creds = get_youtube_credentials()
    youtube = build("youtube", "v3", credentials=yt_creds)
    drive = build("drive", "v3", credentials=creds)

    for item in due:
        yt_id = item["youtube_video_id"]
        drive_file_id = item.get("drive_file_id")
        logger.info("Publishing slot %s video: %s", item["slot"], yt_id)

        logger.info("  Setting YouTube to public...")
        set_youtube_public(youtube, yt_id)

        logger.info("  Posting to Instagram as Reel...")
        try:
            ig_media_id = publish_reel(item["drive_public_url"], item["ig_caption"])
            logger.info("  Instagram media ID: %s", ig_media_id)
        except Exception as exc:
            logger.error(
                "  Instagram publish FAILED (YouTube still went public): %s", exc
            )
            continue

        if drive_file_id:
            revoke_drive_public_access(drive, drive_file_id)

        item["published"] = True

    queue = prune_queue(queue)
    save_json(QUEUE_FILE, queue)
    logger.info("Done.")


if __name__ == "__main__":
    main()

"""
Uploads the next unprocessed video (+ optional matching .jpg/.png thumbnail)
from Google Drive directly to YouTube as PUBLIC.
"""

import argparse
import logging
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload, MediaFileUpload

from auth import get_credentials, get_youtube_credentials
from metadata_generator import generate_metadata
from utils import load_json, save_json

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)

DRIVE_FOLDER_ID = os.environ["DRIVE_FOLDER_ID"]
TIMEZONE = os.environ.get("TIMEZONE", "Asia/Kolkata")
YOUTUBE_CATEGORY_ID = os.environ.get("YOUTUBE_CATEGORY_ID", "22")

SLOT_TIMES = {
    "A": os.environ.get("SLOT_A_TIME", "17:30"),
    "B": os.environ.get("SLOT_B_TIME", "21:30"),
}

LOG_FILE = "processed_log.json"
QUEUE_FILE = "publish_queue.json"
TEMP_DIR = "temp_downloads"


def list_drive_files(drive, folder_id: str) -> tuple[list[dict], dict[str, dict]]:
    query = f"'{folder_id}' in parents and trashed = false"
    results = (
        drive.files()
        .list(q=query, fields="files(id, name, mimeType)", orderBy="name", pageSize=1000)
        .execute()
    )
    all_files = results.get("files", [])
    videos = [f for f in all_files if f["mimeType"].startswith("video/")]
    thumbs = {}
    for f in all_files:
        low = f["name"].lower()
        if low.endswith((".png", ".jpg", ".jpeg")):
            stem = os.path.splitext(low)[0]
            thumbs[stem] = f
    return videos, thumbs


def make_shareable(drive, file_id: str) -> str:
    drive.permissions().create(
        fileId=file_id,
        body={"type": "anyone", "role": "reader"},
    ).execute()
    return f"https://drive.google.com/uc?export=download&id={file_id}"


def download_file(drive, file_id: str, filename: str) -> str:
    os.makedirs(TEMP_DIR, exist_ok=True)
    local_path = os.path.join(TEMP_DIR, filename)
    request = drive.files().get_media(fileId=file_id)
    with open(local_path, "wb") as fh:
        downloader = MediaIoBaseDownload(fh, request)
        done = False
        while not done:
            status, done = downloader.next_chunk()
            if status:
                logger.info("  Download progress: %d%%", int(status.progress() * 100))
    return local_path


def next_slot_datetime(slot: str) -> datetime:
    tz = ZoneInfo(TIMEZONE)
    now = datetime.now(tz)
    hour, minute = map(int, SLOT_TIMES[slot].split(":"))
    target = datetime(now.year, now.month, now.day, hour, minute, tzinfo=tz)
    if target <= now:
        target += timedelta(days=1)
    return target


def upload_public_youtube(
    youtube, video_path: str, title: str, description: str, tags: list[str]
) -> str:
    body = {
        "snippet": {
            "title": title,
            "description": description,
            "tags": tags,
            "categoryId": YOUTUBE_CATEGORY_ID,
        },
        "status": {
            "privacyStatus": "public",
            "selfDeclaredMadeForKids": False,
        },
    }
    media = MediaFileUpload(video_path, chunksize=-1, resumable=True, mimetype="video/*")
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

    response = None
    while response is None:
        status, response = request.next_chunk()
        if status:
            logger.info("  Upload progress: %d%%", int(status.progress() * 100))

    return response["id"]


def set_youtube_thumbnail(youtube, video_id: str, thumb_path: str) -> None:
    mime = "image/png" if thumb_path.lower().endswith(".png") else "image/jpeg"
    youtube.thumbnails().set(
        videoId=video_id,
        media_body=MediaFileUpload(thumb_path, mimetype=mime),
    ).execute()


def main() -> None:
    parser = argparse.ArgumentParser(description="Upload next Drive video to YouTube.")
    parser.add_argument("--slot", choices=["A", "B"], default="A", help="Publishing slot")
    args = parser.parse_args()

    creds = get_credentials()
    yt_creds = get_youtube_credentials()
    drive = build("drive", "v3", credentials=creds)
    youtube = build("youtube", "v3", credentials=yt_creds)

    log = load_json(LOG_FILE, {"processed_file_ids": []})
    queue = load_json(QUEUE_FILE, [])

    videos, thumbs = list_drive_files(drive, DRIVE_FOLDER_ID)
    next_video = next(
        (v for v in videos if v["id"] not in log["processed_file_ids"]), None
    )

    if not next_video:
        logger.info("No new videos to process.")
        return

    logger.info("Next video: %s", next_video["name"])
    stem = os.path.splitext(next_video["name"].lower())[0]
    thumb_file = thumbs.get(stem)

    logger.info("Generating metadata with Groq...")
    metadata = generate_metadata(next_video["name"])

    logger.info("Downloading video from Drive...")
    local_path = download_file(drive, next_video["id"], next_video["name"])
    thumb_path = None
    if thumb_file:
        logger.info("Downloading thumbnail from Drive: %s", thumb_file["name"])
        thumb_path = download_file(drive, thumb_file["id"], thumb_file["name"])

    try:
        logger.info("Uploading to YouTube as PUBLIC...")
        video_id = upload_public_youtube(
            youtube, local_path,
            metadata["title"], metadata["description"], metadata["tags"],
        )
        logger.info("  YouTube video ID: %s", video_id)

        if thumb_path:
            try:
                set_youtube_thumbnail(youtube, video_id, thumb_path)
                logger.info("  Custom thumbnail set successfully!")
            except Exception as exc:
                logger.warning("  Thumbnail upload skipped: %s", exc)

        drive_public_url = make_shareable(drive, next_video["id"])
        go_live_at = next_slot_datetime(args.slot)

        queue.append({
            "youtube_video_id": video_id,
            "drive_file_id": next_video["id"],
            "drive_public_url": drive_public_url,
            "ig_caption": metadata["ig_caption"],
            "go_live_at": go_live_at.isoformat(),
            "slot": args.slot,
            "published": True,
        })
        save_json(QUEUE_FILE, queue)

        log["processed_file_ids"].append(next_video["id"])
        save_json(LOG_FILE, log)

    finally:
        for p in (local_path, thumb_path):
            if p and os.path.exists(p):
                os.remove(p)

    logger.info("Done! Video is now PUBLIC on YouTube.")


if __name__ == "__main__":
    main()

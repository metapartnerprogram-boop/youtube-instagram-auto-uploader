"""
Uploads the next unprocessed video (+ optional matching .jpg/.png thumbnail
and .json metadata) from Google Drive to YouTube (PUBLIC), Instagram Reels,
and Facebook Page Reels.
"""

import argparse
import json
import logging
import os
import shutil
import subprocess
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload, MediaFileUpload

from auth import get_credentials, get_youtube_credentials
from instagram_uploader import publish_reel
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


def list_drive_files(
    drive, folder_id: str
) -> tuple[list[dict], dict[str, dict], dict[str, dict]]:
    query = f"'{folder_id}' in parents and trashed = false"
    results = (
        drive.files()
        .list(q=query, fields="files(id, name, mimeType)", orderBy="name", pageSize=1000)
        .execute()
    )
    all_files = results.get("files", [])
    videos = [f for f in all_files if f["mimeType"].startswith("video/")]
    thumbs: dict[str, dict] = {}
    jsons: dict[str, dict] = {}
    for f in all_files:
        low = f["name"].lower()
        stem = os.path.splitext(low)[0]
        if low.endswith((".png", ".jpg", ".jpeg")):
            thumbs[stem] = f
        elif low.endswith(".json"):
            jsons[stem] = f
    return videos, thumbs, jsons


def load_sidecar_metadata(json_path: str) -> dict | None:
    try:
        with open(json_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        title = str(data.get("title", "")).strip()
        description = str(data.get("description", "")).strip()
        if not title:
            return None
        tags = data.get("tags") or data.get("keywords") or []
        if isinstance(tags, str):
            tags = [t.strip() for t in tags.split(",") if t.strip()]
        ig_caption = str(data.get("ig_caption") or data.get("caption") or "").strip()
        if not ig_caption:
            ig_caption = f"{title}\n\n{description}".strip() if description else title
        return {
            "title": title[:100],
            "description": description or title,
            "tags": tags,
            "ig_caption": ig_caption,
        }
    except Exception as exc:
        logger.warning("Failed to parse sidecar JSON %s: %s", json_path, exc)
        return None


def append_thumbnail_frame(video_path: str, thumb_path: str) -> str:
    """Appends 0.5s of the custom thumbnail at the end of the video for YouTube Shorts."""
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        logger.warning("ffmpeg/ffprobe not found; skipping end-frame thumbnail embed.")
        return video_path

    out_path = os.path.splitext(video_path)[0] + "_yt_thumb.mp4"
    try:
        probe = subprocess.run(
            [
                "ffprobe",
                "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "stream=width,height",
                "-of", "csv=p=0:s=x",
                video_path,
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        dims = probe.stdout.strip().splitlines()[0].split("x")
        width, height = int(dims[0]), int(dims[1])

        audio_probe = subprocess.run(
            [
                "ffprobe",
                "-v", "error",
                "-select_streams", "a:0",
                "-show_entries", "stream=codec_type",
                "-of", "csv=p=0",
                video_path,
            ],
            capture_output=True,
            text=True,
        )
        has_audio = bool(audio_probe.stdout.strip())

        scale_pad = (
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30,format=yuv420p"
        )

        if has_audio:
            cmd = [
                "ffmpeg", "-y",
                "-loop", "1", "-t", "0.5", "-i", thumb_path,
                "-f", "lavfi", "-t", "0.5", "-i", "anullsrc=r=44100:cl=stereo",
                "-i", video_path,
                "-filter_complex",
                (
                    f"[0:v]{scale_pad}[tv];"
                    f"[2:v]{scale_pad}[vv];"
                    f"[1:a]aformat=sample_rates=44100:channel_layouts=stereo[ta];"
                    f"[2:a]aformat=sample_rates=44100:channel_layouts=stereo[va];"
                    f"[vv][va][tv][ta]concat=n=2:v=1:a=1[outv][outa]"
                ),
                "-map", "[outv]", "-map", "[outa]",
                "-c:v", "libx264", "-preset", "fast", "-crf", "18",
                "-c:a", "aac", "-b:a", "192k",
                "-movflags", "+faststart",
                out_path,
            ]
        else:
            cmd = [
                "ffmpeg", "-y",
                "-loop", "1", "-t", "0.5", "-i", thumb_path,
                "-i", video_path,
                "-filter_complex",
                f"[0:v]{scale_pad}[tv];[1:v]{scale_pad}[vv];[vv][tv]concat=n=2:v=1:a=0[outv]",
                "-map", "[outv]",
                "-c:v", "libx264", "-preset", "fast", "-crf", "18",
                "-movflags", "+faststart",
                out_path,
            ]

        subprocess.run(cmd, capture_output=True, text=True, check=True)
        logger.info("  Appended 0.5s thumbnail frame at end for YouTube Shorts!")
        return out_path
    except Exception as exc:
        logger.warning("  Could not append thumbnail frame, using original video: %s", exc)
        if os.path.exists(out_path):
            os.remove(out_path)
        return video_path


def make_shareable(drive, file_id: str) -> str:
    drive.permissions().create(
        fileId=file_id,
        body={"type": "anyone", "role": "reader"},
    ).execute()
    return f"https://drive.google.com/uc?export=download&confirm=t&id={file_id}"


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


def publish_fb_reel(video_path: str, description: str, thumb_path: str | None = None) -> str:
    meta_token = os.environ.get("META_ACCESS_TOKEN", "").strip()
    fb_page_id = os.environ.get("FB_PAGE_ID", "").strip()
    if not meta_token or not fb_page_id:
        raise ValueError("META_ACCESS_TOKEN and FB_PAGE_ID must be set")

    api = "https://graph.facebook.com/v27.0"
    page_resp = requests.get(
        f"{api}/{fb_page_id}",
        params={"fields": "access_token"},
        headers={"Authorization": f"Bearer {meta_token}"},
        timeout=20,
    )
    page_resp.raise_for_status()
    page_token = page_resp.json()["access_token"]

    start_resp = requests.post(
        f"{api}/{fb_page_id}/video_reels",
        json={"upload_phase": "start", "access_token": page_token},
        timeout=30,
    )
    start_resp.raise_for_status()
    start_data = start_resp.json()
    fb_video_id = start_data["video_id"]
    upload_url = start_data["upload_url"]

    file_size = os.path.getsize(video_path)
    with open(video_path, "rb") as f:
        up_resp = requests.post(
            upload_url,
            headers={
                "Authorization": f"OAuth {page_token}",
                "offset": "0",
                "file_size": str(file_size),
            },
            data=f,
            timeout=180,
        )
    up_resp.raise_for_status()

    fin_resp = requests.post(
        f"{api}/{fb_page_id}/video_reels",
        json={
            "access_token": page_token,
            "video_id": fb_video_id,
            "upload_phase": "finish",
            "video_state": "PUBLISHED",
            "description": description,
        },
        timeout=30,
    )
    fin_resp.raise_for_status()

    if thumb_path and os.path.exists(thumb_path):
        try:
            with open(thumb_path, "rb") as tf:
                t_resp = requests.post(
                    f"{api}/{fb_video_id}/thumbnails",
                    data={"access_token": page_token, "is_preferred": "true"},
                    files={"source": tf},
                    timeout=30,
                )
            t_resp.raise_for_status()
            logger.info("  Facebook Reel custom thumbnail set!")
        except Exception as exc:
            logger.warning("  Facebook thumbnail skipped: %s", exc)

    return fb_video_id


def main() -> None:
    parser = argparse.ArgumentParser(description="Upload next Drive video to YouTube, IG & FB.")
    parser.add_argument("--slot", choices=["A", "B"], default="A", help="Publishing slot")
    args = parser.parse_args()

    creds = get_credentials()
    yt_creds = get_youtube_credentials()
    drive = build("drive", "v3", credentials=creds)
    youtube = build("youtube", "v3", credentials=yt_creds)

    log = load_json(LOG_FILE, {"processed_file_ids": []})
    queue = load_json(QUEUE_FILE, [])

    videos, thumbs, jsons = list_drive_files(drive, DRIVE_FOLDER_ID)
    next_video = next(
        (v for v in videos if v["id"] not in log["processed_file_ids"]), None
    )

    if not next_video:
        logger.info("No new videos to process.")
        return

    logger.info("Next video: %s", next_video["name"])
    stem = os.path.splitext(next_video["name"].lower())[0]
    thumb_file = thumbs.get(stem)
    json_file = jsons.get(stem)

    json_path = None
    metadata = None
    if json_file:
        logger.info("Downloading sidecar metadata JSON: %s", json_file["name"])
        json_path = download_file(drive, json_file["id"], json_file["name"])
        metadata = load_sidecar_metadata(json_path)

    if metadata:
        logger.info("Using exact Hinglish metadata from %s", json_file["name"])
    else:
        logger.info("Generating metadata with Groq...")
        metadata = generate_metadata(next_video["name"])

    logger.info("Downloading video from Drive...")
    local_path = download_file(drive, next_video["id"], next_video["name"])
    thumb_path = None
    thumb_public_url = None
    yt_video_path = local_path

    if thumb_file:
        logger.info("Downloading thumbnail from Drive: %s", thumb_file["name"])
        thumb_path = download_file(drive, thumb_file["id"], thumb_file["name"])
        thumb_public_url = make_shareable(drive, thumb_file["id"])
        yt_video_path = append_thumbnail_frame(local_path, thumb_path)

    try:
        logger.info("Uploading to YouTube as PUBLIC...")
        video_id = upload_public_youtube(
            youtube, yt_video_path,
            metadata["title"], metadata["description"], metadata["tags"],
        )
        logger.info("  YouTube video ID: %s", video_id)

        if thumb_path:
            try:
                set_youtube_thumbnail(youtube, video_id, thumb_path)
                logger.info("  YouTube custom thumbnail set successfully!")
            except Exception as exc:
                logger.warning("  YouTube thumbnail upload skipped: %s", exc)

        drive_public_url = make_shareable(drive, next_video["id"])

        # Instagram Reels
        ig_media_id = None
        if os.environ.get("META_ACCESS_TOKEN") and os.environ.get("IG_BUSINESS_ACCOUNT_ID"):
            try:
                logger.info("Uploading to Instagram Reels...")
                ig_media_id = publish_reel(
                    drive_public_url, metadata["ig_caption"], cover_url=thumb_public_url
                )
                logger.info("  Instagram Reel published! Media ID: %s", ig_media_id)
            except Exception as exc:
                logger.warning("  Instagram upload failed: %s", exc)

        # Facebook Page Reels
        fb_video_id = None
        if os.environ.get("META_ACCESS_TOKEN") and os.environ.get("FB_PAGE_ID"):
            try:
                logger.info("Uploading to Facebook Page Reels...")
                fb_video_id = publish_fb_reel(
                    local_path, metadata["ig_caption"], thumb_path=thumb_path
                )
                logger.info("  Facebook Reel published! Video ID: %s", fb_video_id)
            except Exception as exc:
                logger.warning("  Facebook upload failed: %s", exc)

        go_live_at = next_slot_datetime(args.slot)

        queue.append({
            "youtube_video_id": video_id,
            "ig_media_id": ig_media_id,
            "fb_video_id": fb_video_id,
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
        for p in (local_path, thumb_path, json_path, yt_video_path):
            if p and os.path.exists(p):
                os.remove(p)

    logger.info("Done! All enabled platforms processed.")


if __name__ == "__main__":
    main()

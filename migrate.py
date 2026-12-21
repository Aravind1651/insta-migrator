"""
Insta Migrator core - download one reel and post it to your new account.

Login comes from environment variables (or a local .env file):
    IG_USERNAME, IG_PASSWORD   your NEW account
    IG_SESSION                 optional: saved login (JSON) so no fresh login is needed

Command line:
    python migrate.py <reel-link>
    python migrate.py --download=<reel-link>   just save the video (+ caption) to ./downloads
    python migrate.py --export-session    write the saved login as one line for IG_SESSION
"""

import json
import os
import random
import sys
import tempfile
import threading
import time
from pathlib import Path

from dotenv import load_dotenv
from instagrapi import Client
from instagrapi.exceptions import ClientNeedsUpgradeError, LoginRequired, TwoFactorRequired

BASE = Path(__file__).resolve().parent
SESSION_FILE = BASE / "session.json"  # used only when running on your own PC

load_dotenv(BASE / ".env")
USERNAME = os.getenv("IG_USERNAME", "")
PASSWORD = os.getenv("IG_PASSWORD", "")
SESSION_ENV = os.getenv("IG_SESSION", "").strip()
SESSIONID = os.getenv("IG_SESSIONID", "").strip()  # 'sessionid' cookie from a browser login


class MigrateError(Exception):
    """A problem the user should see as a plain message."""


def console_code_handler(username: str, choice) -> str:
    return input(f"Enter the security code Instagram sent ({choice}): ").strip()


# ---------- login (one shared client per running process) ----------

_client: Client | None = None
_client_lock = threading.Lock()


def _login(cl: Client, code_handler) -> None:
    try:
        cl.login(USERNAME, PASSWORD)
    except TwoFactorRequired:
        code = code_handler(USERNAME, "two-factor login code")
        if not code:
            raise MigrateError("Login cancelled: no two-factor code entered.")
        cl.login(USERNAME, PASSWORD, verification_code=code)


def _fresh_login(cl: Client, code_handler, log) -> None:
    """Log in with the browser sessionid if given, else with the password."""
    if SESSIONID:
        log("Logging in with the browser sessionid...")
        try:
            cl.login_by_sessionid(SESSIONID)
            return
        except Exception as e:
            raise MigrateError(f"The IG_SESSIONID didn't work ({type(e).__name__}). "
                               "Copy a fresh sessionid from your browser.")
    try:
        _login(cl, code_handler)
    except ClientNeedsUpgradeError:
        raise MigrateError(
            "Instagram rejected the password login (\"app out of date\"). "
            "Log in to the account at instagram.com in a browser, copy the 'sessionid' cookie, "
            "and set it as IG_SESSIONID.")


def _load_saved_settings() -> dict | None:
    if SESSION_ENV:
        try:
            return json.loads(SESSION_ENV)
        except json.JSONDecodeError:
            raise MigrateError("IG_SESSION is not valid JSON. Re-export it with --export-session.")
    if SESSION_FILE.exists():
        return json.loads(SESSION_FILE.read_text(encoding="utf-8"))
    return None


def _save_settings(cl: Client) -> None:
    # Only meaningful locally; on a server the file is temporary but harmless.
    try:
        cl.dump_settings(SESSION_FILE)
    except OSError:
        pass


def get_client(log=print, code_handler=console_code_handler) -> Client:
    global _client
    with _client_lock:
        if _client is not None:
            return _client

        if not SESSIONID and not SESSION_ENV and (not USERNAME or not PASSWORD):
            raise MigrateError("Set IG_SESSIONID, or IG_USERNAME and IG_PASSWORD.")

        cl = Client()
        cl.delay_range = [2, 5]  # human-like pause between API calls
        cl.challenge_code_handler = code_handler  # security code by email/SMS

        log("Logging in...")
        saved = _load_saved_settings()
        if saved:
            cl.set_settings(saved)  # reuse the saved session and "device"
            try:
                cl.get_timeline_feed()  # still logged in? (no password login needed)
            except LoginRequired:
                log("Saved session expired, logging in again...")
                cl.set_settings({})
                cl.set_uuids(saved.get("uuids", {}))  # keep the same "device"
                _fresh_login(cl, code_handler, log)
        else:
            log("No saved session - doing a fresh login.")
            _fresh_login(cl, code_handler, log)

        _save_settings(cl)
        _client = cl
        return cl


def reset_client() -> None:
    global _client
    with _client_lock:
        _client = None


# ---------- download only (no Instagram login needed for public reels) ----------

def download_video(url: str, folder: Path, log=print) -> tuple[Path, str, str]:
    """Download a reel's original video (no watermark) with yt-dlp, WITHOUT logging in.

    Returns (video_path, caption, uploader). Only public reels can be fetched this way.
    """
    import imageio_ffmpeg
    import yt_dlp

    url = url.strip()
    if not url:
        raise MigrateError("Paste a reel link first.")
    if "instagram.com/" not in url:
        raise MigrateError("That doesn't look like an Instagram link.")

    folder = Path(folder)
    opts = {
        "outtmpl": str(folder / "%(id)s.%(ext)s"),
        "format": "bv*+ba/b",  # best video + best audio, merged
        "merge_output_format": "mp4",
        "ffmpeg_location": imageio_ffmpeg.get_ffmpeg_exe(),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
    }
    log("Downloading video (no login)...")
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
    except yt_dlp.utils.DownloadError as e:
        msg = str(e).replace("ERROR: ", "")
        low = msg.lower()
        if any(w in low for w in ("empty media", "cookies", "login", "logged-in", "private")):
            raise MigrateError("Instagram won't give this reel without a login. Check the link opens "
                               "in a private/incognito browser window; reels from private accounts "
                               "can't be downloaded without logging in.")
        raise MigrateError(f"Download failed: {msg.split('. ')[0]}")

    if info.get("_type") == "playlist":  # carousel post: take the first video
        info = next((e for e in info.get("entries") or [] if e), None)
        if not info:
            raise MigrateError("No video found in that post.")

    files = [d.get("filepath") for d in info.get("requested_downloads") or [] if d.get("filepath")]
    path = Path(files[0]) if files else None
    if not path or not path.exists():
        found = sorted(folder.glob("*.mp4"))
        if not found:
            raise MigrateError("Download finished but no video file was found.")
        path = found[0]

    caption = info.get("description") or ""
    uploader = info.get("channel") or info.get("uploader") or ""
    log(f"Downloaded{(' reel by @' + uploader) if uploader else ''} "
        f"({path.stat().st_size / 1_048_576:.1f} MB).")
    return path, caption, uploader


# ---------- the actual work ----------

def make_thumbnail(cl: Client, info, video: Path, folder: Path, log=print) -> Path | None:
    """Cover image for the upload, so instagrapi doesn't need MoviePy.

    1. The original reel's cover from Instagram (keeps the same cover).
    2. Otherwise a frame grabbed from the video with the bundled ffmpeg.
    3. Otherwise None, and instagrapi tries to make one itself.
    """
    if info.thumbnail_url:
        try:
            path = Path(cl.photo_download_by_url(str(info.thumbnail_url), filename="cover", folder=folder))
            if path.exists() and path.stat().st_size > 0:
                log("Using the original reel's cover image.")
                return path
        except Exception as e:
            log(f"Couldn't download the original cover ({type(e).__name__}); grabbing a frame instead.")

    try:
        import subprocess
        import imageio_ffmpeg

        out = folder / "cover_frame.jpg"
        subprocess.run(
            [imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-loglevel", "error", "-ss", "0.5", "-i", str(video),
             "-frames:v", "1", "-q:v", "2", str(out)],
            check=True, timeout=60,
        )
        if out.exists() and out.stat().st_size > 0:
            log("Using a frame from the video as the cover.")
            return out
    except Exception as e:
        log(f"Couldn't grab a frame ({type(e).__name__}).")
    return None


def migrate(url: str, log=print, code_handler=console_code_handler) -> str:
    """Download one reel and post it. Nothing is kept afterwards. Returns the new reel's URL."""
    url = url.strip()
    if not url:
        raise MigrateError("Paste a reel link first.")

    cl = get_client(log, code_handler)
    try:
        try:
            pk = cl.media_pk_from_url(url)
        except Exception:
            raise MigrateError("That doesn't look like a valid Instagram reel link.")
        info = cl.media_info(pk)
        if info.media_type != 2 or not info.video_url:
            raise MigrateError("That link is not a video/reel.")
        caption = info.caption_text or ""

        # The uploader needs a real file, so use a temp folder that is deleted right after.
        with tempfile.TemporaryDirectory(prefix="reel_") as tmp:
            log(f"Downloading reel by @{info.user.username} ...")
            video = Path(cl.clip_download_by_url(str(info.video_url), filename=str(pk), folder=Path(tmp)))

            wait = random.uniform(20, 60)
            log(f"Waiting {wait:.0f}s before uploading...")
            time.sleep(wait)  # don't upload the instant we downloaded

            thumb = make_thumbnail(cl, info, video, Path(tmp), log)

            log("Uploading to your new account (this can take a minute)...")
            media = cl.clip_upload(video, caption, thumbnail=thumb)
    except LoginRequired:
        reset_client()  # force a re-login next time
        raise MigrateError("Instagram logged us out. Try again (it will log in afresh).")

    new_url = f"https://www.instagram.com/reel/{media.code}/"
    log(f"Done! Posted: {new_url}")
    return new_url


def export_session() -> None:
    if not SESSION_FILE.exists():
        sys.exit("No session.json yet. Post one reel locally first so a login gets saved.")
    data = json.loads(SESSION_FILE.read_text(encoding="utf-8"))
    out = BASE / "IG_SESSION.txt"
    out.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
    print(f"Wrote {out.name}. Paste its whole contents as the IG_SESSION value in Render, "
          "then delete the file.")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    arg = sys.argv[1]
    try:
        if arg == "--export-session":
            export_session()
        elif arg.startswith("--download="):
            out = BASE / "downloads"
            out.mkdir(exist_ok=True)
            path, caption, _ = download_video(arg.split("=", 1)[1], out)
            print(f"Saved: {path}")
            if caption:
                (path.with_suffix(".txt")).write_text(caption, encoding="utf-8")
                print(f"Caption: {path.with_suffix('.txt')}")
        else:
            migrate(arg)
    except MigrateError as e:
        sys.exit(str(e))

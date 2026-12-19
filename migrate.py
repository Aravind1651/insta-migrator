"""
Insta Migrator core - download one reel and post it to your new account.

Login comes from environment variables (or a local .env file):
    IG_USERNAME, IG_PASSWORD   your NEW account
    IG_SESSION                 optional: saved login (JSON) so no fresh login is needed

Command line:
    python migrate.py <reel-link>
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
from instagrapi.exceptions import LoginRequired, TwoFactorRequired

BASE = Path(__file__).resolve().parent
SESSION_FILE = BASE / "session.json"  # used only when running on your own PC

load_dotenv(BASE / ".env")
USERNAME = os.getenv("IG_USERNAME", "")
PASSWORD = os.getenv("IG_PASSWORD", "")
SESSION_ENV = os.getenv("IG_SESSION", "").strip()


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

        if not USERNAME or not PASSWORD:
            raise MigrateError("IG_USERNAME and IG_PASSWORD are not set.")

        cl = Client()
        cl.delay_range = [2, 5]  # human-like pause between API calls
        cl.challenge_code_handler = code_handler  # security code by email/SMS

        log("Logging in...")
        saved = _load_saved_settings()
        if saved:
            cl.set_settings(saved)  # reuse the saved session and "device"
            _login(cl, code_handler)
            try:
                cl.get_timeline_feed()
            except LoginRequired:
                log("Saved session expired, logging in again...")
                cl.set_settings({})
                cl.set_uuids(saved.get("uuids", {}))  # keep the same "device"
                _login(cl, code_handler)
        else:
            log("No saved session - doing a fresh login (Instagram may ask for a code).")
            _login(cl, code_handler)

        _save_settings(cl)
        _client = cl
        return cl


def reset_client() -> None:
    global _client
    with _client_lock:
        _client = None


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
        else:
            migrate(arg)
    except MigrateError as e:
        sys.exit(str(e))

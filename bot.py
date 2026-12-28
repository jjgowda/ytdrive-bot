# bot.py ── Advanced YouTube Downloader + Google Drive Uploader Bot
#
# Requirements (put in requirements.txt):
#   pyrogram>=2.0.106
#   tgcrypto>=1.2.5
#   google-api-python-client>=2.118.0
#   google-auth>=2.29.0
#   google-auth-httplib2>=0.2.0
#   google-auth-oauthlib>=1.2.0
#   python-dotenv>=1.0.1
#   yt-dlp>=2024.1.7

import os
import asyncio
import tempfile
import mimetypes
import time
import re
import threading
import subprocess
import json
import secrets
import sqlite3
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from contextlib import closing
from pyrogram.enums import ParseMode


from pyrogram import Client, filters, idle
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from googleapiclient.errors import HttpError
import yt_dlp

# ───────────────────────────── CONFIG / ENV ─────────────────────────────
# Auto-load .env for local development
if Path(".env").exists():
    from dotenv import load_dotenv
    load_dotenv(override=False)

def env(name: str, default: str | None = None):
    """Get environment variable and strip whitespace."""
    val = os.getenv(name, default)
    return val.strip() if isinstance(val, str) else val

# Telegram credentials
APP_ID = int(env("APP_ID", "0"))
API_HASH = env("API_HASH", "")
BOT_TOKEN = env("BOT_TOKEN", "")

DOMAIN = env("RAILWAY_PUBLIC_DOMAIN", "")
REDIRECT = f"https://{DOMAIN}/oauth2/callback"
DATA = Path(env("DATA_DIR") or env("RAILWAY_VOLUME_MOUNT_PATH") or "./data")
client = json.loads(env("GOOGLE_CLIENT_JSON") or "{}").get("web", {})
GOOGLE_CLIENT_ID = client.get("client_id") or env("GOOGLE_CLIENT_ID")
GOOGLE_CLIENT_SECRET = client.get("client_secret") or env("GOOGLE_CLIENT_SECRET")
SCOPES = ["https://www.googleapis.com/auth/drive"]
TOKEN_URI = "https://oauth2.googleapis.com/token"

# Validate required credentials
missing = [k for k, v in {
    "APP_ID": APP_ID,
    "API_HASH": API_HASH, 
    "BOT_TOKEN": BOT_TOKEN,
    "GOOGLE_CLIENT_ID": GOOGLE_CLIENT_ID,
    "GOOGLE_CLIENT_SECRET": GOOGLE_CLIENT_SECRET
}.items() if not v]

if missing:
    raise RuntimeError(f"Missing required environment variables: {', '.join(missing)}")

# ─────────────────────── FFmpeg Setup (FIXED) ──────────────────────────
def ensure_ffmpeg():
    """Ensure FFmpeg is available for merging video+audio streams."""
    try:
        subprocess.run(['ffmpeg', '-version'], capture_output=True, check=True)
        print("[init] FFmpeg found")
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        print("[init] FFmpeg not found, installing...")
        try:
            # Install FFmpeg on Railway/Ubuntu
            subprocess.run(['apt-get', 'update'], check=True)
            subprocess.run(['apt-get', 'install', '-y', 'ffmpeg'], check=True)
            print("[init] FFmpeg installed successfully")
            return True
        except subprocess.CalledProcessError:
            print("[init] Failed to install FFmpeg - 1080p downloads may fail")
            return False

# ─────────────────────── Google Drive OAuth Setup ────────────────────────
def database():
    db = sqlite3.connect(DATA / "accounts.db")
    db.row_factory = sqlite3.Row
    return db


def init_db():
    DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(database()) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS accounts(
            owner INTEGER, email TEXT, refresh TEXT, folder TEXT DEFAULT 'root',
            label TEXT DEFAULT 'My Drive', active INTEGER DEFAULT 0,
            PRIMARY KEY(owner,email))""")


def accounts(uid):
    with closing(database()) as db:
        return db.execute("SELECT * FROM accounts WHERE owner=? ORDER BY active DESC,email",
                          (uid,)).fetchall()


def select_account(uid, email, refresh=None):
    with closing(database()) as db, db:
        if refresh:
            db.execute("""INSERT INTO accounts(owner,email,refresh) VALUES (?,?,?)
                ON CONFLICT(owner,email) DO UPDATE SET refresh=excluded.refresh""",
                       (uid, email, refresh))
        db.execute("UPDATE accounts SET active=(email=?) WHERE owner=?", (email, uid))


def service(creds):
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def account_drive(account):
    return service(Credentials(None, refresh_token=account["refresh"], token_uri=TOKEN_URI,
                               client_id=GOOGLE_CLIENT_ID, client_secret=GOOGLE_CLIENT_SECRET))


# One short-lived authorization per owner. Require proof in the private chat
# before saving credentials, even if someone forwards the sign-in URL.
auth_lock = threading.Lock()
pending = {}


def login_url(uid):
    flow = Flow.from_client_config({"web": {
        "client_id": GOOGLE_CLIENT_ID, "client_secret": GOOGLE_CLIENT_SECRET,
        "auth_uri": "https://accounts.google.com/o/oauth2/v2/auth",
        "token_uri": TOKEN_URI, "redirect_uris": [REDIRECT]
    }}, scopes=SCOPES, redirect_uri=REDIRECT, code_verifier=secrets.token_urlsafe(64))
    url, state = flow.authorization_url(access_type="offline", prompt="select_account consent")
    with auth_lock:
        for key, entry in list(pending.items()):
            if entry["uid"] == uid or time.monotonic() >= entry["expires"]:
                del pending[key]
        pending[state] = dict(uid=uid, flow=flow, expires=time.monotonic()+600)
    return url


def finish_login(state, code):
    with auth_lock:
        entry = pending.get(state)
        if not entry or time.monotonic() >= entry["expires"]:
            return None
        flow = entry.pop("flow", None)
    if not flow:
        return None
    flow.fetch_token(code=code, timeout=20)
    creds = flow.credentials
    if not creds.refresh_token:
        return None
    email = service(creds).about().get(fields="user(emailAddress)").execute()["user"]["emailAddress"]
    pin = secrets.token_hex(6)
    with auth_lock:
        if pending.get(state) is not entry or time.monotonic() >= entry["expires"]:
            return None
        entry.update(pin=pin, email=email, refresh=creds.refresh_token)
    return pin

# ─────────────────────── Telegram Client ────────────────────────────────
bot = Client(
    "gdrive-uploader-session",
    api_id=APP_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN,
    in_memory=True,
    workers=16,
    max_concurrent_transmissions=16
)

# Bot-only mode: no user login/session required

# ───────────────────────── Active Downloads Tracking & Cancellation ──────
from pyrogram.types import BotCommand, InlineKeyboardMarkup, InlineKeyboardButton

active_downloads = {}  # chat_id -> asyncio.Task

cancel_markup = InlineKeyboardMarkup([
    [InlineKeyboardButton("❌ Cancel Download", callback_data="cancel_download")]
])

# ───────────────────── Enhanced Progress Tracking ──────────────────────
class ProgressTracker:
    def __init__(self, progress_msg, file_name, total_size=None, client_name=None):
        self.progress_msg = progress_msg
        self.file_name = file_name
        self.total_size = total_size
        self.uploaded_size = 0
        self.start_time = time.time()
        self.last_update = 0
        self.client_name = client_name
        
        # For rolling speed tracking
        self.rolling_updates = []
        
        # For YouTube download progress (thread-safe)
        self.download_progress = {
            'downloaded': 0,
            'total': 0,
            'speed': None,
            'quality': None,
            'eta': None,
            'last_update': 0
        }
        self.progress_lock = threading.Lock()

    def get_rolling_speed(self, current_time, current_bytes):
        """Calculate speed using a rolling window of 3 seconds."""
        self.rolling_updates.append((current_time, current_bytes))
        
        # Keep only updates from the last 3 seconds
        threshold = current_time - 3.0
        self.rolling_updates = [upd for upd in self.rolling_updates if upd[0] >= threshold]
        
        if len(self.rolling_updates) >= 2:
            first_time, first_bytes = self.rolling_updates[0]
            last_time, last_bytes = self.rolling_updates[-1]
            time_diff = last_time - first_time
            if time_diff > 0:
                return (last_bytes - first_bytes) / time_diff
        return 0
        
    def format_size(self, size_bytes):
        """Convert bytes to human readable format."""
        if size_bytes == 0:
            return "0 B"
        size_names = ["B", "KB", "MB", "GB"]
        i = 0
        while size_bytes >= 1024 and i < len(size_names) - 1:
            size_bytes /= 1024.0
            i += 1
        return f"{size_bytes:.1f} {size_names[i]}"
    
    def format_speed(self, speed_bps):
        """Convert bytes per second to human readable format."""
        return self.format_size(speed_bps) + "/s"
    
    def update_download_sync(self, downloaded_bytes, total_bytes=None, speed=None, quality=None, eta=None):
        """Thread-safe update of download progress."""
        with self.progress_lock:
            self.download_progress['downloaded'] = downloaded_bytes
            if total_bytes:
                self.download_progress['total'] = total_bytes
            if speed:
                self.download_progress['speed'] = speed
            if quality:
                self.download_progress['quality'] = quality
            if eta is not None:
                self.download_progress['eta'] = eta
    
    async def check_and_update_download(self):
        """Check for download progress updates and update message if needed."""
        current_time = time.time()
        
        if current_time - self.last_update < 3:
            return
            
        with self.progress_lock:
            downloaded = self.download_progress['downloaded']
            total = self.download_progress['total']
            speed = self.download_progress['speed']
            quality = self.download_progress['quality']
            eta = self.download_progress['eta']
        
        if downloaded == 0:
            return
            
        self.last_update = current_time
        
        if total and total > 0:
            progress_percent = (downloaded / total) * 100
            bar_length = 10
            filled_length = int(bar_length * progress_percent / 100)
            bar = "█" * filled_length + "░" * (bar_length - filled_length)
            
            speed_text = self.format_speed(speed) if speed else "calculating..."
            quality_text = f" | **Quality:** {quality}" if quality else ""
            
            if eta:
                eta_text = f"{int(eta // 60)}m {int(eta % 60)}s"
            else:
                eta_text = "calculating..."
                
            progress_text = (
                f"⬇️ **Downloading from YouTube...**\n\n"
                f"🎬 **Video:** `{self.file_name}`\n"
                f"📊 **Progress:** {progress_percent:.1f}% `{bar}`\n"
                f"📈 **Speed:** {speed_text}{quality_text}\n"
                f"📦 **Size:** {self.format_size(downloaded)} / {self.format_size(total)}\n"
                f"⏱ **ETA:** {eta_text}"
            )
        else:
            speed_text = self.format_speed(speed) if speed else "calculating..."
            quality_text = f" | **Quality:** {quality}" if quality else ""
            progress_text = (
                f"⬇️ **Downloading from YouTube...**\n\n"
                f"🎬 **Video:** `{self.file_name}`\n"
                f"📦 **Downloaded:** {self.format_size(downloaded)}\n"
                f"📈 **Speed:** {speed_text}{quality_text}"
            )
        
        try:
            await self.progress_msg.edit_text(progress_text, reply_markup=cancel_markup)
        except Exception:
            pass
    
    async def update_upload(self, uploaded_bytes):
        """Update upload progress."""
        if not self.total_size:
            return
            
        current_time = time.time()
        
        if current_time - self.last_update < 2:
            return
            
        self.last_update = current_time
        
        progress_percent = (uploaded_bytes / self.total_size) * 100
        
        # Compute rolling speed
        speed_bps = self.get_rolling_speed(current_time, uploaded_bytes)
        speed_text = self.format_speed(speed_bps) if speed_bps else "calculating..."
        
        if speed_bps > 0:
            remaining_bytes = self.total_size - uploaded_bytes
            eta_seconds = remaining_bytes / speed_bps
            eta_text = f"{int(eta_seconds // 60)}m {int(eta_seconds % 60)}s"
        else:
            eta_text = "calculating..."
        
        bar_length = 10
        filled_length = int(bar_length * progress_percent / 100)
        bar = "█" * filled_length + "░" * (bar_length - filled_length)
        
        progress_text = (
            f"⬆️ **Uploading to Google Drive...**\n\n"
            f"📁 **File:** `{self.file_name}`\n"
            f"📊 **Progress:** {progress_percent:.1f}% `{bar}`\n"
            f"📈 **Speed:** {speed_text}\n"
            f"📦 **Size:** {self.format_size(uploaded_bytes)} / {self.format_size(self.total_size)}\n"
            f"⏱ **ETA:** {eta_text}"
        )
        
        try:
            await self.progress_msg.edit_text(progress_text, reply_markup=cancel_markup)
        except Exception:
            pass

    async def update_telegram_download(self, downloaded_bytes, total_bytes):
        """Update progress while Telegram media is downloading to the server."""
        current_time = time.time()

        if current_time - self.last_update < 2:
            return

        self.last_update = current_time
        self.total_size = total_bytes or self.total_size

        if self.total_size:
            progress_percent = (downloaded_bytes / self.total_size) * 100
            bar_length = 10
            filled_length = int(bar_length * progress_percent / 100)
            bar = "█" * filled_length + "░" * (bar_length - filled_length)
            size_text = f"{self.format_size(downloaded_bytes)} / {self.format_size(self.total_size)}"
        else:
            progress_percent = None
            bar = ""
            size_text = self.format_size(downloaded_bytes)

        # Compute rolling speed
        speed_bps = self.get_rolling_speed(current_time, downloaded_bytes)
        speed_text = self.format_speed(speed_bps) if speed_bps else "calculating..."

        if speed_bps > 0 and self.total_size:
            remaining_bytes = self.total_size - downloaded_bytes
            eta_seconds = remaining_bytes / speed_bps
            eta_text = f"{int(eta_seconds // 60)}m {int(eta_seconds % 60)}s"
        else:
            eta_text = "calculating..."

        client_line = f"⚡️ **Client:** `{self.client_name}`\n" if self.client_name else ""

        if progress_percent is not None:
            progress_text = (
                f"⬇️ **Downloading file...**\n\n"
                f"📁 **File:** `{self.file_name}`\n"
                f"{client_line}"
                f"📊 **Progress:** {progress_percent:.1f}% `{bar}`\n"
                f"📈 **Speed:** {speed_text}\n"
                f"📦 **Size:** {size_text}\n"
                f"⏱ **ETA:** {eta_text}"
            )
        else:
            progress_text = (
                f"⬇️ **Downloading file...**\n\n"
                f"📁 **File:** `{self.file_name}`\n"
                f"{client_line}"
                f"📈 **Speed:** {speed_text}\n"
                f"📦 **Downloaded:** {size_text}"
            )

        try:
            await self.progress_msg.edit_text(progress_text, reply_markup=cancel_markup)
        except Exception:
            pass

# ───────────────────── Multi-Quality YouTube Downloader ─────────────────
class YouTubeDownloader:
    def __init__(self, progress_tracker, quality_preference="best"):
        self.progress_tracker = progress_tracker
        self.quality_preference = quality_preference
        
    def progress_hook(self, d):
        """Progress hook for yt-dlp."""
        if d['status'] == 'downloading':
            downloaded = d.get('downloaded_bytes', 0)
            total = d.get('total_bytes') or d.get('total_bytes_estimate')
            speed = d.get('speed')
            eta = d.get('eta')
            
            # Extract quality info if available
            filename = d.get('filename', '')
            quality = self._extract_quality_from_filename(filename)
            
            self.progress_tracker.update_download_sync(downloaded, total, speed, quality, eta)
    
    def _extract_quality_from_filename(self, filename):
        """Extract quality info from filename."""
        if not filename:
            return None
            
        # Look for resolution indicators
        for res in ['2160p', '1440p', '1080p', '720p', '480p', '360p', '240p']:
            if res in filename:
                return res
        return None
    
    def _get_format_string(self, quality):
        """Get yt-dlp format string based on quality preference."""
        format_options = {
            "best": "bestvideo[height<=1080]+bestaudio/best",  # Auto-select up to 1080p
            "1080p": "bestvideo[height<=1080]+bestaudio/best[height<=1080]/best",
            "720p": "bestvideo[height<=720]+bestaudio/best[height<=720]/best", 
            "480p": "bestvideo[height<=480]+bestaudio/best[height<=480]/best",
            "360p": "bestvideo[height<=360]+bestaudio/best[height<=360]/best",
            "audio": "bestaudio/best"
        }
        
        return format_options.get(quality, format_options["best"])
    
    async def get_video_info(self, url):
        """Get video information including available qualities."""
        ydl_opts = {
            'quiet': True,
            'no_warnings': True,
        }
        
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = await asyncio.to_thread(ydl.extract_info, url, download=False)
            
            # Extract available qualities
            formats = info.get('formats', [])
            qualities = set()
            
            for fmt in formats:
                height = fmt.get('height')
                if height:
                    if height >= 2160:
                        qualities.add('4K')
                    elif height >= 1440:
                        qualities.add('1440p')
                    elif height >= 1080:
                        qualities.add('1080p')
                    elif height >= 720:
                        qualities.add('720p')
                    elif height >= 480:
                        qualities.add('480p')
                    else:
                        qualities.add('360p')
            
            return {
                'title': info.get('title', 'Unknown Video'),
                'duration': info.get('duration', 0),
                'uploader': info.get('uploader', 'Unknown'),
                'view_count': info.get('view_count', 0),
                'qualities': sorted(qualities, key=lambda x: {'4K': 4, '1440p': 3, '1080p': 2, '720p': 1, '480p': 0, '360p': -1}.get(x, -2), reverse=True)
            }
    
    async def download_video(self, url, output_dir):
        """Download video with the best available quality."""
        format_string = self._get_format_string(self.quality_preference)
        
        ydl_opts = {
            'format': format_string,
            'outtmpl': os.path.join(output_dir, '%(title)s.%(ext)s'),
            'progress_hooks': [self.progress_hook],
            'no_warnings': True,
            'extractaudio': False,
            'writesubtitles': False,
            'writeautomaticsub': False,
            'merge_output_format': 'mp4',  # Ensure MP4 output
            'concurrent_fragment_downloads': 5, # Download fragments in parallel for speed
        }
        
        # Start progress monitoring
        progress_task = asyncio.create_task(self._monitor_progress())
        
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                # Extract info and update filename
                info = await asyncio.to_thread(ydl.extract_info, url, download=False)
                video_title = info.get('title', 'Unknown Video')
                
                # Truncate long titles
                safe_title = video_title[:50] + ('...' if len(video_title) > 50 else '')
                self.progress_tracker.file_name = f"{safe_title}.mp4"
                
                # Download the video
                await asyncio.to_thread(ydl.download, [url])
                
                # Find the downloaded file
                for file in os.listdir(output_dir):
                    if file.endswith(('.mp4', '.mkv', '.webm', '.avi')):
                        return os.path.join(output_dir, file)
                
                raise RuntimeError("Downloaded file not found")
        finally:
            progress_task.cancel()
            try:
                await progress_task
            except asyncio.CancelledError:
                pass
    
    async def _monitor_progress(self):
        """Monitor download progress and update UI."""
        try:
            while True:
                await self.progress_tracker.check_and_update_download()
                await asyncio.sleep(1)
        except asyncio.CancelledError:
            pass

# ───────────────────── Helper: Upload to Drive ──────────────────────────
MIB = 1024 * 1024
MAX_SESSIONS = max(1, min(8, int(env("TG_SESSIONS", "8"))))
DRIVE_CHUNK = max(1, min(64, int(env("DRIVE_CHUNK_MB", "32")))) * MIB
transfer_slots = asyncio.Semaphore(max(1, int(env("TRANSFER_SLOTS", "2"))))


async def file_operation(fn, *args):
    # Keep the descriptor open until the worker thread stops using it.
    task = asyncio.create_task(asyncio.to_thread(fn, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


class Transfer:
    def __init__(self, size, tracker):
        self.size = size
        self.tracker = tracker
        self.ready = asyncio.Condition()
        self.blocks = {}
        self.prefix = self.received = self.sent = 0
        self.started = self.last = time.monotonic()
        self.upload_started = None

    async def complete(self, offset, length):
        async with self.ready:
            self.received += length
            self.blocks[offset] = length
            # Only a contiguous prefix is safe to read from the preallocated file.
            while self.prefix in self.blocks:
                self.prefix += self.blocks.pop(self.prefix)
            self.ready.notify_all()
        await self.report()

    async def wait_for_chunk(self):
        target = min(self.size, self.sent + DRIVE_CHUNK)
        async with self.ready:
            await self.ready.wait_for(lambda: self.prefix >= target)
        if self.upload_started is None:
            self.upload_started = time.monotonic()

    async def report(self):
        now = time.monotonic()
        if now - self.last < 3:
            return
        self.last = now
        t = self.tracker
        down = t.format_speed(self.received / (now - self.started)) if self.received < self.size else "Done"
        up = t.format_speed(self.sent / (now - self.upload_started)) if self.sent else "Buffering"
        try:
            await t.progress_msg.edit_text(
                f"📦 {t.file_name}  ·  {t.format_size(self.size)}\n\n"
                f"⬇️ Telegram  {self.received/self.size:.1%}  ·  {down}\n"
                f"⬆️ Drive  {self.sent/self.size:.1%}  ·  {up}",
                parse_mode=ParseMode.DISABLED, reply_markup=cancel_markup)
        except Exception:
            pass


async def upload_to_drive_with_progress(local_path, remote_name, progress_tracker, account, pipe=None):
    """Upload a local file to Google Drive with progress tracking."""
    drive = await asyncio.to_thread(account_drive, account)
    mime_type = mimetypes.guess_type(remote_name)[0] or "application/octet-stream"
    
    file_size = os.path.getsize(local_path)
    progress_tracker.total_size = file_size
    progress_tracker.start_time = time.time()
    
    media = MediaFileUpload(local_path, mimetype=mime_type, chunksize=DRIVE_CHUNK, resumable=True)
    
    body = {"name": remote_name, "parents": [account["folder"]]}
    
    response = None
    try:
        request = drive.files().create(body=body, media_body=media, fields="id, webViewLink")
        
        while response is None:
            if pipe:
                await pipe.wait_for_chunk()
            for attempt in range(4):
                try:
                    status, response = await file_operation(request.next_chunk)
                    break
                except (HttpError, OSError) as exc:
                    if attempt == 3 or (isinstance(exc, HttpError) and exc.resp.status not in (429, 500, 502, 503, 504)):
                        raise
                    # A resumed request can start partway through the previous
                    # block and read ahead into the next one.
                    if pipe:
                        async with pipe.ready:
                            await pipe.ready.wait_for(lambda: pipe.prefix == pipe.size)
                    await asyncio.sleep(2**attempt)
            if status:
                if pipe:
                    pipe.sent = int(status.resumable_progress)
                    await pipe.report()
                else:
                    await progress_tracker.update_upload(int(status.resumable_progress))
        
        return response["webViewLink"]
        
    finally:
        media.stream().close()

# ───────────────────── URL Detection ────────────────────────────────────
def is_youtube_url(url):
    """Check if URL is a valid YouTube URL."""
    youtube_patterns = [
        r'(?:https?://)?(?:www\.)?youtube\.com/watch\?v=[\w-]+',
        r'(?:https?://)?(?:www\.)?youtu\.be/[\w-]+',
        r'(?:https?://)?(?:www\.)?youtube\.com/embed/[\w-]+',
    ]
    
    for pattern in youtube_patterns:
        if re.match(pattern, url, re.IGNORECASE):
            return True
    return False

def parse_quality_command(text):
    """Parse quality commands like '/yt 1080p URL' or '/ytaudio URL'."""
    # Check for quality commands
    patterns = [
        r'/yt\s+(1080p?|720p?|480p?|360p?|best)\s+(.+)',
        r'/ytaudio\s+(.+)',
        r'/yt\s+(.+)'
    ]
    
    for pattern in patterns:
        match = re.match(pattern, text, re.IGNORECASE)
        if match:
            if 'ytaudio' in pattern:
                return 'audio', match.group(1)
            elif len(match.groups()) == 2:
                return match.group(1).lower(), match.group(2)
            else:
                return 'best', match.group(1)
    
    return None, None

async def telegram_download_progress(current, total, progress_tracker):
    await progress_tracker.update_telegram_download(current, total)

# ───────────────────── Telegram Handlers ────────────────────────────────
private = filters.private & filters.create(
    lambda _, client, msg: bool(msg.from_user and msg.chat.id == msg.from_user.id))
owner_callback = filters.create(
    lambda _, client, query: bool(query.message and query.message.chat.id == query.from_user.id))
menus = {}


def new_menu(uid):
    for key, (expiry, _) in list(menus.items()):
        if expiry <= time.monotonic():
            del menus[key]
    actions = {}
    menus[uid] = (time.monotonic() + 900, actions)

    def button(label, *action):
        key = "drive:" + secrets.token_hex(8)
        actions[key] = action
        return InlineKeyboardButton(label, callback_data=key)
    return button


def nav(label, page="home"):
    return InlineKeyboardButton(label, callback_data="menu:" + page)


def home_row():
    return [nav("🏠 Main menu")]


async def panel(send, text, buttons):
    return await send(text, parse_mode=ParseMode.DISABLED,
                      reply_markup=InlineKeyboardMarkup(buttons))


async def show_menu(uid, send, page="home"):
    rows = accounts(uid)
    current = rows[0] if rows and rows[0]["active"] else None
    if page == "login":
        if not DOMAIN:
            return await panel(send, "Google sign-in is unavailable. The public domain is missing.", [home_row()])
        return await panel(send, "🔐 Connect Google Drive\n\nOpen Google in your browser and approve access. "
                           "Return here with the /confirm command shown after sign-in. The link expires in 10 minutes.",
                           [[InlineKeyboardButton("🔐 Sign in with Google", url=login_url(uid))], home_row()])
    if page == "accounts":
        button = new_menu(uid)
        choices = [[button(("✓  " if r["active"] else "") + r["email"], "account", r["email"])] for r in rows]
        choices.append([nav("➕ Add account", "login")])
        if current:
            choices.append([nav("🔌 Disconnect account", "logout")])
        return await panel(send, "👥 Google accounts\n\nChoose the account for your next upload.", choices + [home_row()])
    if page == "logout" and current:
        button = new_menu(uid)
        return await panel(send, f"Disconnect {current['email']}?\n\nYour files will stay in Google Drive.",
                           [[button("🔌 Disconnect", "remove", current["email"]), nav("↩️ Cancel", "accounts")]])
    if page == "folder" and current:
        return await browse(send, current, (("root", "My Drive", True),))
    if page == "help":
        return await panel(send, "📤 Upload to Drive\n\nSend a file, photo, video or YouTube link in this chat."
                           "\n\nFor a specific quality:\n/yt 720p <link>\n/ytaudio <link>"
                           "\n\nChanging accounts or folders only affects new uploads.", [home_row()])
    if current:
        text = (f"☁️ Google Drive  ·  🟢 Connected\n\n{current['email']}\n"
                f"📁  {current['label']}\n\nSend a file or YouTube link to upload here.")
        buttons = [[nav("📁 Choose folder", "folder"), nav("👤 Accounts", "accounts")],
                   [nav("➕ Add account", "login"), nav("💡 Upload help", "help")]]
    else:
        text = "☁️ Google Drive\n\nChoose an account to start uploading." if rows else (
            "☁️ Google Drive\n\nConnect your account to save Telegram files and YouTube videos to Drive.")
        buttons = [[nav("👤 Choose account", "accounts")]] if rows else []
        buttons += [[nav("🔐 Connect Google Drive", "login")], [nav("💡 Upload help", "help")]]
    return await panel(send, text, buttons)


async def destination(message):
    rows = accounts(message.from_user.id)
    if rows and rows[0]["active"]:
        return rows[0]
    await show_menu(message.from_user.id, message.reply_text)


@bot.on_message(private & filters.command(["start", "menu", "vps", "help", "login", "accounts", "folder", "folders", "logout"]))
async def cmd_start(_, message):
    command = message.command[0].lower()
    await show_menu(message.from_user.id, message.reply_text, "folder" if command == "folders" else command)


@bot.on_callback_query(owner_callback & filters.regex("^menu:"))
async def menu_action(_, query):
    await query.answer()
    page = query.data.split(":", 1)[1]
    if page == "receipt":
        return await show_menu(query.from_user.id, query.message.reply_text)
    await show_menu(query.from_user.id, query.message.edit_text, page)


def uploaded(link):
    return InlineKeyboardMarkup([[InlineKeyboardButton("🔗 Open in Drive", url=link), nav("🏠 Main menu", "receipt")]])


@bot.on_message(private & filters.command("confirm"))
async def cmd_confirm(_, message):
    with auth_lock:
        uid = message.from_user.id
        valid = False
        for state, entry in list(pending.items()):
            if time.monotonic() >= entry["expires"]:
                del pending[state]
            elif entry["uid"] == uid and len(message.command) == 2 and entry.get("pin") == message.command[1]:
                select_account(uid, entry["email"], entry["refresh"])
                del pending[state]
                menus.pop(uid, None)
                valid = True
                break
    if not valid:
        return await panel(message.reply_text, "Confirmation expired or invalid.",
                           [[nav("Try again", "login")], home_row()])
    await show_menu(uid, message.reply_text)


def disconnect(uid, email):
    with closing(database()) as db, db:
        db.execute("DELETE FROM accounts WHERE owner=? AND email=? AND active=1", (uid, email))
    menus.pop(uid, None)
    with auth_lock:
        for state, entry in list(pending.items()):
            if entry["uid"] == uid:
                del pending[state]


def children(account, parent, token):
    return account_drive(account).files().list(
        q=f"'{parent}' in parents and trashed=false and mimeType='application/vnd.google-apps.folder'",
        orderBy="name_natural", pageSize=8, pageToken=token,
        fields="nextPageToken,files(id,name,capabilities(canAddChildren))").execute()


async def browse(send, account, path, pages=(None,)):
    parent, label, writable = path[-1]
    try:
        result = await asyncio.to_thread(children, account, parent, pages[-1])
    except Exception as exc:
        print("Folder lookup failed:", type(exc).__name__)
        return await panel(send, "Could not load folders. Check your Google Drive access.",
                           [[nav("Reconnect", "login")], home_row()])
    button = new_menu(account["owner"])
    email = account["email"]
    rows = []
    if writable:
        rows.append([button("✅ Use this folder", "save", email, parent, label)])
    for item in result.get("files", []):
        folder = (item["id"], item["name"], item["capabilities"]["canAddChildren"])
        rows.append([button("📁 " + item["name"][:55], "open", email, path + (folder,), (None,))])
    nav = []
    if len(path) > 1:
        nav.append(button("⬆️ Up", "open", email, path[:-1], (None,)))
    if len(pages) > 1:
        nav.append(button("⬅️ Previous", "open", email, path, pages[:-1]))
    if result.get("nextPageToken"):
        nav.append(button("Next ➡️", "open", email, path, pages + (result["nextPageToken"],)))
    if nav:
        rows.append(nav)
    trail = " › ".join(p[1] for p in path)[-1500:]
    await panel(send, f"Choose folder\n{email}\n\n📁  {trail}", rows + [home_row()])


@bot.on_callback_query(owner_callback & filters.regex("^drive:"))
async def drive_action(_, query):
    uid = query.from_user.id
    expires, actions = menus.get(uid, (0, {}))
    action = actions.get(query.data)
    if not action or time.monotonic() >= expires:
        await query.answer("Menu expired. Choose again.")
        return await show_menu(uid, query.message.edit_text)
    kind, email, *args = action
    rows = accounts(uid)
    if kind != "account" and not (rows and rows[0]["active"] and rows[0]["email"] == email):
        return await query.answer("Account changed. Reopen /folder.", show_alert=True)
    menus.pop(uid, None)
    await query.answer()
    if kind == "open":
        return await browse(query.message.edit_text, rows[0], *args)
    if kind == "account":
        select_account(uid, email)
    elif kind == "remove":
        disconnect(uid, email)
    elif kind == "save":
        with closing(database()) as db, db:
            db.execute("UPDATE accounts SET folder=?,label=? WHERE owner=? AND email=?",
                       (*args, uid, email))
    await show_menu(uid, query.message.edit_text)


@bot.on_callback_query(owner_callback & filters.regex("^cancel_download$"))
async def cb_cancel_download(client, callback_query):
    chat_id = callback_query.message.chat.id
    task = active_downloads.get(chat_id)
    if task and not task.done():
        task.cancel()
        await callback_query.answer("⚠️ Download cancelled!", show_alert=True)
        try:
            await callback_query.message.edit_text("❌ **Download cancelled by user.**")
        except Exception:
            pass
    else:
        await callback_query.answer("No active download found to cancel.", show_alert=True)

@bot.on_message(private & filters.text)
async def handle_youtube_url(client, message):
    account = await destination(message)
    if not account:
        return
    text = message.text.strip()
    
    # Parse quality commands
    quality, url = parse_quality_command(text)
    
    # If not a command, check if it's a direct URL
    if not quality and is_youtube_url(text):
        quality, url = "best", text
    
    if not quality or not is_youtube_url(url):
        return await show_menu(message.from_user.id, message.reply_text)

    chat_id = message.chat.id
    if chat_id in active_downloads:
        await message.reply_text("⚠️ **An active download is already running in this chat.** Please cancel it first or wait for it to finish!")
        return

    # Show initial progress with Cancel button
    progress_msg = await message.reply_text("🔍 **Analyzing video...**", reply_markup=cancel_markup)
    
    active_downloads[chat_id] = asyncio.current_task()
    try:
        with tempfile.TemporaryDirectory() as temp_dir:
            # Create downloader with quality preference
            progress_tracker = ProgressTracker(progress_msg, "Unknown Video")
            downloader = YouTubeDownloader(progress_tracker, quality)
            
            # Get video info first
            video_info = await downloader.get_video_info(url)
            
            # Show video info
            duration_min = video_info['duration'] // 60 if video_info['duration'] else 0
            duration_sec = video_info['duration'] % 60 if video_info['duration'] else 0
            available_qualities = ", ".join(video_info['qualities']) or "Unknown"
            
            await progress_msg.edit_text(
                f"📺 **Video Found!**\n\n"
                f"🎬 **Title:** {video_info['title'][:50]}{'...' if len(video_info['title']) > 50 else ''}\n"
                f"⏱ **Duration:** {duration_min}m {duration_sec}s\n"
                f"📺 **Available Qualities:** {available_qualities}\n"
                f"🎯 **Downloading:** {quality.upper()}\n\n"
                f"⬇️ **Starting download...**",
                reply_markup=cancel_markup
            )
            
            # Download video
            video_path = await downloader.download_video(url, temp_dir)
            
            if not video_path or not os.path.exists(video_path):
                raise RuntimeError("Download failed - file not found")
            
            # Get final filename and start upload
            video_filename = os.path.basename(video_path)
            progress_tracker.file_name = video_filename
            
            await progress_msg.edit_text("⬆️ **Preparing Google Drive upload...**", reply_markup=cancel_markup)
            
            # Upload to Google Drive
            drive_link = await upload_to_drive_with_progress(video_path, video_filename, progress_tracker, account)

        await progress_msg.edit_text(
            f"✅ Uploaded  ·  {quality.upper()}\n\n{video_filename}\n\n"
            f"{account['email']}\n📁 {account['label']}",
            parse_mode=ParseMode.DISABLED, reply_markup=uploaded(drive_link)
        )

    except asyncio.CancelledError:
        print(f"[cancel] YouTube download in chat {chat_id} cancelled.")
        try:
            await progress_msg.edit_text("❌ **Download cancelled by user.**")
        except Exception:
            pass
        raise
    except Exception as e:
        error_msg = f"❌ **Download failed:** {str(e)}"
        await progress_msg.edit_text(error_msg)
        print(f"[ERROR] YouTube download failed: {e}")
    finally:
        active_downloads.pop(chat_id, None)

async def parallel_download_media(client, message_media, file_path, tracker, account):
    """Download Telegram media and return its completed Drive link."""
    from pyrogram.errors import FloodWait
    from pyrogram.file_id import FileId, FileType
    from pyrogram import raw
    from pyrogram.session import Session, Auth

    file_size = int(getattr(message_media, "file_size", 0) or 0)

    # Small files do not benefit from session setup overhead.
    if file_size < 8 * MIB:
        path = await client.download_media(
            message_media, file_name=file_path, progress=telegram_download_progress,
            progress_args=(tracker,))
        if not path or not os.path.isfile(path) or (file_size and os.path.getsize(path) != file_size):
            raise RuntimeError("Incomplete Telegram file")
        return await upload_to_drive_with_progress(path, tracker.file_name, tracker, account)

    file_id_obj = FileId.decode(message_media.file_id)
    file_type = file_id_obj.file_type

    if file_type == FileType.CHAT_PHOTO:
        if file_id_obj.chat_id > 0:
            peer = raw.types.InputPeerUser(
                user_id=file_id_obj.chat_id,
                access_hash=file_id_obj.chat_access_hash
            )
        else:
            from pyrogram.utils import get_channel_id
            peer = raw.types.InputPeerChannel(
                channel_id=get_channel_id(file_id_obj.chat_id),
                access_hash=file_id_obj.chat_access_hash
            )
        location = raw.types.InputPeerPhotoFileLocation(
            peer=peer, photo_id=file_id_obj.media_id, big=True
        )
    elif file_type == FileType.PHOTO:
        location = raw.types.InputPhotoFileLocation(
            id=file_id_obj.media_id,
            access_hash=file_id_obj.access_hash,
            file_reference=file_id_obj.file_reference,
            thumb_size=file_id_obj.thumbnail_size
        )
    else:
        location = raw.types.InputDocumentFileLocation(
            id=file_id_obj.media_id,
            access_hash=file_id_obj.access_hash,
            file_reference=file_id_obj.file_reference,
            thumb_size=file_id_obj.thumbnail_size
        )

    dc_id = file_id_obj.dc_id
    own_dc = await client.storage.dc_id()
    test_mode = await client.storage.test_mode()
    key = (await client.storage.auth_key() if dc_id == own_dc
           else await Auth(client, dc_id, test_mode).create())
    count = min(MAX_SESSIONS, (file_size + 16*MIB - 1) // (16*MIB))
    sessions = [Session(client, dc_id, key, test_mode, is_media=True) for _ in range(count)]
    pipe = Transfer(file_size, tracker)
    offsets = iter(range(0, file_size, MIB))
    resume_at = 0.0

    async def download(session, fd):
        nonlocal resume_at
        for offset in offsets:
            for attempt in range(5):
                while resume_at > time.monotonic():
                    await asyncio.sleep(resume_at - time.monotonic())
                try:
                    response = await session.invoke(raw.functions.upload.GetFile(
                        location=location, offset=offset, limit=MIB), timeout=30, sleep_threshold=0)
                    if not isinstance(response, raw.types.upload.File):
                        raise RuntimeError("Unexpected Telegram file response")
                    data = response.bytes
                    if len(data) != min(MIB, file_size - offset):
                        raise IOError("Short Telegram chunk")
                    break
                except FloodWait as exc:
                    if attempt == 4:
                        raise
                    resume_at = max(resume_at, time.monotonic() + exc.value)
                except Exception:
                    if attempt == 4:
                        raise
                    await asyncio.sleep(0.5 * 2**attempt)
            written = await file_operation(os.pwrite, fd, data, offset)
            if written != len(data):
                raise IOError("Short disk write")
            await pipe.complete(offset, written)

    try:
        starts = await asyncio.gather(*(asyncio.wait_for(s.start(), 20) for s in sessions),
                                      return_exceptions=True)
        ready = [s for s, result in zip(sessions, starts) if not isinstance(result, BaseException)]
        if not ready:
            raise RuntimeError("No Telegram media sessions available") from starts[0]
        if dc_id != own_dc:
            # All media sessions share this DC's authorization key.
            exported = await client.invoke(raw.functions.auth.ExportAuthorization(dc_id=dc_id))
            await ready[0].invoke(raw.functions.auth.ImportAuthorization(
                id=exported.id, bytes=exported.bytes))
        with open(file_path, "w+b") as out:
            out.truncate(file_size)
            workers = [asyncio.create_task(download(s, out.fileno())) for s in ready for _ in range(2)]
            uploader = asyncio.create_task(upload_to_drive_with_progress(
                file_path, tracker.file_name, tracker, account, pipe))
            workers.append(uploader)
            try:
                await asyncio.gather(*workers)
                return uploader.result()
            finally:
                for task in workers:
                    task.cancel()
                await asyncio.gather(*workers, return_exceptions=True)
    finally:
        await asyncio.gather(*(s.stop() for s in sessions), return_exceptions=True)

@bot.on_message(private & (filters.document | filters.audio | filters.video | filters.photo))
async def handle_file(client, message):
    account = await destination(message)
    if not account:
        return
    chat_id = message.chat.id
    if chat_id in active_downloads:
        await message.reply_text("⚠️ **An active download is already running in this chat.** Please cancel it first or wait for it to finish!")
        return

    media = message.document or message.video or message.audio or message.photo

    if hasattr(media, "file_name") and media.file_name:
        file_name = Path(media.file_name).name or "file"
    else:
        if isinstance(media, list):
            uid = media[-1].file_unique_id
        else:
            uid = media.file_unique_id
        file_name = f"photo_{uid}.jpg"

    progress_msg = await message.reply_text("⬇️ **Downloading file...**", reply_markup=cancel_markup)

    active_downloads[chat_id] = asyncio.current_task()
    try:
        with tempfile.TemporaryDirectory() as temp_dir:
            initial_size = getattr(media, "file_size", None)
            initial_client = "Bot Parallel"
            progress_tracker = ProgressTracker(progress_msg, file_name, initial_size, client_name=initial_client)
            
            queued = transfer_slots.locked()
            if queued:
                await progress_msg.edit_text("⏳ Waiting for a transfer slot...", reply_markup=cancel_markup)
            async with transfer_slots:
                if queued:
                    await progress_msg.edit_text("⬇️ Downloading file...", reply_markup=cancel_markup)
                drive_link = await parallel_download_media(
                    client, media, os.path.join(temp_dir, "payload"), progress_tracker, account)

        await progress_msg.edit_text(
            f"✅ Uploaded\n\n{file_name}\n\n{account['email']}\n📁 {account['label']}",
            parse_mode=ParseMode.DISABLED, reply_markup=uploaded(drive_link)
        )

    except asyncio.CancelledError:
        print(f"[cancel] Direct file download in chat {chat_id} cancelled.")
        try:
            await progress_msg.edit_text("❌ **Download cancelled by user.**")
        except Exception:
            pass
        raise
    except Exception as e:
        error_msg = f"❌ **Upload failed:** {str(e)}"
        await progress_msg.edit_text(error_msg)
        print(f"[ERROR] Upload failed: {e}")
    finally:
        active_downloads.pop(chat_id, None)

# ───────────────────────────── Health Check Server ───────────────────────
class HealthCheckHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # Never log OAuth query strings.

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path in ("/health", "/"):
            status, content = 200, "OK"
        elif url.path == "/oauth2/callback":
            params = parse_qs(url.query)
            try:
                code = params.get("code", [""])[0]
                pin = code and finish_login(params.get("state", [""])[0], code)
            except Exception as exc:
                print("Google login failed:", type(exc).__name__)
                pin = None
            if pin:
                status, content = 200, (
                    "Only continue if you started this login yourself in Telegram. "
                    "Send this command to your bot only:\n\n/confirm " + pin)
            else:
                status, content = 400, "Login failed or expired. Start again with /login."
        else:
            status, content = 404, "Not found"
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(content.encode())


async def run_bot():
    async with bot:
        try:
            await bot.set_bot_commands([
                BotCommand("menu", "🏠 Open Google Drive menu"),
                BotCommand("folder", "📁 Choose upload folder"),
                BotCommand("accounts", "👤 Switch or disconnect accounts"),
                BotCommand("login", "➕ Connect another Google account"),
                BotCommand("help", "💡 Upload files and YouTube videos"),
            ])
        except Exception as exc:
            print("Telegram command menu unavailable:", type(exc).__name__)
        await idle()


if __name__ == "__main__":
    os.umask(0o077)
    init_db()
    print("Google redirect:", REDIRECT if DOMAIN else "Generate a Railway domain and redeploy")
    server = ThreadingHTTPServer(("0.0.0.0", int(env("PORT", "8080"))), HealthCheckHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    
    # Ensure FFmpeg is available for 1080p downloads (NO asyncio.run!)
    ensure_ffmpeg()
    
    try:
        print("[init] Starting bot-only mode...")
        bot.run(run_bot())
    except KeyboardInterrupt:
        print("\n[init] Bot stopped by user")
    except Exception as e:
        print(f"[ERROR] Bot crashed: {e}")
        raise

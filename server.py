#!/usr/bin/env python3
"""KahaaniX video sharing MVP using only the Python standard library."""

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
import uuid
from contextlib import contextmanager
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, unquote, urlparse
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parent
DATABASE = Path(os.environ.get("KAHAANIX_DATABASE", ROOT / "kahaanix.db"))
UPLOAD_DIR = Path(os.environ.get("KAHAANIX_UPLOAD_DIR", ROOT / "uploads"))
PORT = int(os.environ.get("PORT", "8000"))
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "")
GOOGLE_REDIRECT_URI = os.environ.get("GOOGLE_REDIRECT_URI", "")
GOOGLE_AUTH_ENABLED = all((GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, GOOGLE_REDIRECT_URI))
MAX_UPLOAD = 100 * 1024 * 1024
SESSION_AGE = 30 * 24 * 60 * 60
PASSWORD_ROUNDS = 260_000
VIDEO_TYPES = {
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
}


@contextmanager
def connect():
    db = sqlite3.connect(DATABASE, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    try:
        with db:
            yield db
    finally:
        db.close()


def initialize():
    DATABASE.parent.mkdir(parents=True, exist_ok=True)
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    with connect() as db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY,
                username TEXT NOT NULL COLLATE NOCASE UNIQUE,
                password_hash TEXT NOT NULL,
                google_sub TEXT,
                email TEXT,
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                expires_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS videos (
                id TEXT PRIMARY KEY,
                owner_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                title TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                category TEXT NOT NULL DEFAULT 'videos',
                filename TEXT NOT NULL,
                content_type TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                views INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS likes (
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                video_id TEXT NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
                PRIMARY KEY (user_id, video_id)
            );
            CREATE TABLE IF NOT EXISTS subscriptions (
                subscriber_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                channel_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                PRIMARY KEY (subscriber_id, channel_id),
                CHECK (subscriber_id != channel_id)
            );
            CREATE TABLE IF NOT EXISTS comments (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                video_id TEXT NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
                text TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS videos_created_idx ON videos(created_at DESC);
            CREATE INDEX IF NOT EXISTS comments_video_idx ON comments(video_id, created_at);
            """
        )
        columns = {row["name"] for row in db.execute("PRAGMA table_info(users)")}
        if "google_sub" not in columns:
            db.execute("ALTER TABLE users ADD COLUMN google_sub TEXT")
        if "email" not in columns:
            db.execute("ALTER TABLE users ADD COLUMN email TEXT")
        db.execute(
            """CREATE UNIQUE INDEX IF NOT EXISTS users_google_sub_idx
               ON users(google_sub) WHERE google_sub IS NOT NULL"""
        )


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


def user_summary(db, user_id):
    row = db.execute(
        """SELECT u.id, u.username, u.created_at,
                  (SELECT COUNT(*) FROM subscriptions s WHERE s.channel_id = u.id) AS subscribers
           FROM users u WHERE u.id = ?""",
        (user_id,),
    ).fetchone()
    return dict(row) if row else None


def video_summary(db, video_id, viewer_id=None):
    row = db.execute(
        """SELECT v.id, v.title, v.description, v.category, v.filename,
                  v.content_type, v.created_at, v.views, v.owner_id,
                  u.username AS channel,
                  (SELECT COUNT(*) FROM likes l WHERE l.video_id = v.id) AS likes,
                  (SELECT COUNT(*) FROM comments c WHERE c.video_id = v.id) AS comments,
                  (SELECT COUNT(*) FROM subscriptions s WHERE s.channel_id = u.id) AS subscribers
           FROM videos v JOIN users u ON u.id = v.owner_id WHERE v.id = ?""",
        (video_id,),
    ).fetchone()
    if not row:
        return None
    item = dict(row)
    item["liked"] = bool(
        viewer_id
        and db.execute(
            "SELECT 1 FROM likes WHERE user_id = ? AND video_id = ?",
            (viewer_id, video_id),
        ).fetchone()
    )
    item["subscribed"] = bool(
        viewer_id
        and db.execute(
            "SELECT 1 FROM subscriptions WHERE subscriber_id = ? AND channel_id = ?",
            (viewer_id, item["owner_id"]),
        ).fetchone()
    )
    return item


class Handler(BaseHTTPRequestHandler):
    server_version = "KahaaniX/1.0"

    def log_message(self, fmt, *args):
        print("%s - %s" % (self.address_string(), fmt % args))

    def send_json(self, status, value, headers=None):
        body = json_bytes(value)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if headers:
            for key, val in headers.items():
                self.send_header(key, val)
        self.end_headers()
        self.wfile.write(body)

    def send_redirect(self, location, cookies=()):
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Cache-Control", "no-store")
        for cookie in cookies:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()

    def google_state_cookie(self, state, max_age=600):
        secure = " Secure;" if GOOGLE_REDIRECT_URI.startswith("https://") else ""
        return (
            f"kahaani_oauth_state={state}; HttpOnly; SameSite=Lax; Path=/;"
            f" Max-Age={max_age};{secure}"
        )

    def clear_google_state_cookie(self):
        secure = " Secure;" if GOOGLE_REDIRECT_URI.startswith("https://") else ""
        return f"kahaani_oauth_state=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0;{secure}"

    def google_auth_start(self):
        if not GOOGLE_AUTH_ENABLED:
            self.send_redirect("/?auth_error=google_not_configured")
            return
        state = secrets.token_urlsafe(32)
        params = urlencode(
            {
                "client_id": GOOGLE_CLIENT_ID,
                "redirect_uri": GOOGLE_REDIRECT_URI,
                "response_type": "code",
                "scope": "openid email profile",
                "state": state,
                "prompt": "select_account",
            }
        )
        self.send_redirect(
            f"https://accounts.google.com/o/oauth2/v2/auth?{params}",
            (self.google_state_cookie(state),),
        )

    def google_auth_callback(self, params):
        cookies = self.headers.get("Cookie", "").split(";")
        cookie_state = next(
            (
                part.strip()[len("kahaani_oauth_state="):]
                for part in cookies
                if part.strip().startswith("kahaani_oauth_state=")
            ),
            "",
        )
        received_state = params.get("state", [""])[0]
        clear_cookie = self.clear_google_state_cookie()
        if not cookie_state or not received_state or not hmac.compare_digest(
            cookie_state, received_state
        ):
            self.send_redirect("/?auth_error=oauth_failed", (clear_cookie,))
            return
        if params.get("error"):
            self.send_redirect("/?auth_error=cancelled", (clear_cookie,))
            return
        code = params.get("code", [""])[0]
        if not code or not GOOGLE_AUTH_ENABLED:
            self.send_redirect("/?auth_error=google_not_configured", (clear_cookie,))
            return
        try:
            identity = self.fetch_google_identity(code)
            if (
                not isinstance(identity, dict)
                or not identity.get("sub")
                or not identity.get("email")
                or identity.get("email_verified") is not True
            ):
                raise ValueError("Google did not return a verified email.")
            with connect() as db:
                user_id = self.get_or_create_google_user(db, identity)
                session = self.create_session(db, user_id)
        except (OSError, ValueError, KeyError, json.JSONDecodeError):
            self.send_redirect("/?auth_error=google_failed", (clear_cookie,))
            return
        self.send_redirect(
            "/?auth=success",
            (self.session_cookie(session), clear_cookie),
        )

    @staticmethod
    def fetch_google_identity(code):
        token_request = Request(
            "https://oauth2.googleapis.com/token",
            data=urlencode(
                {
                    "code": code,
                    "client_id": GOOGLE_CLIENT_ID,
                    "client_secret": GOOGLE_CLIENT_SECRET,
                    "redirect_uri": GOOGLE_REDIRECT_URI,
                    "grant_type": "authorization_code",
                }
            ).encode("ascii"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urlopen(token_request, timeout=10) as response:
            token_data = json.loads(response.read(65536))
        if not isinstance(token_data, dict):
            raise ValueError("Google returned an invalid token response.")
        access_token = token_data.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise ValueError("Google did not return an access token.")
        profile_request = Request(
            "https://openidconnect.googleapis.com/v1/userinfo",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        with urlopen(profile_request, timeout=10) as response:
            profile = json.loads(response.read(65536))
        if not isinstance(profile, dict):
            raise ValueError("Google returned an invalid profile.")
        return profile

    @staticmethod
    def get_or_create_google_user(db, identity):
        subject = str(identity["sub"])
        email = str(identity["email"]).strip().lower()
        existing = db.execute(
            "SELECT id FROM users WHERE google_sub = ?", (subject,)
        ).fetchone()
        if existing:
            db.execute("UPDATE users SET email = ? WHERE id = ?", (email, existing["id"]))
            return existing["id"]

        base_name = str(identity.get("name") or email.partition("@")[0])
        username_base = re.sub(r"[^\w.-]", "-", base_name, flags=re.UNICODE).strip(".-_")
        username_base = (username_base or "creator")[:20]
        salt = secrets.token_bytes(16)
        password_hash = hashlib.pbkdf2_hmac(
            "sha256", secrets.token_bytes(32), salt, PASSWORD_ROUNDS
        )
        for _ in range(5):
            user_id = str(uuid.uuid4())
            username = f"{username_base}-{secrets.token_hex(3)}"
            try:
                db.execute(
                    """INSERT INTO users
                       (id, username, password_hash, google_sub, email, created_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (
                        user_id,
                        username,
                        f"{salt.hex()}:{password_hash.hex()}",
                        subject,
                        email,
                        int(time.time()),
                    ),
                )
                return user_id
            except sqlite3.IntegrityError:
                existing = db.execute(
                    "SELECT id FROM users WHERE google_sub = ?", (subject,)
                ).fetchone()
                if existing:
                    return existing["id"]
        raise ValueError("Could not create a unique Google account.")

    def read_body(self, limit=1024 * 1024):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise ValueError("Invalid content length.")
        if length < 0 or length > limit:
            raise OverflowError("Request is too large.")
        return self.rfile.read(length)

    def read_json(self):
        raw = self.read_body()
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValueError("Send valid JSON.")
        if not isinstance(value, dict):
            raise ValueError("Send a JSON object.")
        return value

    def current_user(self, db):
        cookie = self.headers.get("Cookie", "")
        token = next(
            (
                part.strip()[len("kahaani_session="):]
                for part in cookie.split(";")
                if part.strip().startswith("kahaani_session=")
            ),
            None,
        )
        if not token:
            return None
        digest = hashlib.sha256(token.encode("ascii", "ignore")).hexdigest()
        row = db.execute(
            """SELECT u.id, u.username FROM sessions s JOIN users u ON u.id = s.user_id
               WHERE s.token_hash = ? AND s.expires_at > ?""",
            (digest, int(time.time())),
        ).fetchone()
        return dict(row) if row else None

    def require_user(self, db):
        user = self.current_user(db)
        if not user:
            self.send_json(401, {"error": "Please sign in to continue."})
        return user

    def do_GET(self):
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        params = parse_qs(parsed.query)
        if path == "/auth/google/start":
            self.google_auth_start()
            return
        if path == "/auth/google/callback":
            self.google_auth_callback(params)
            return
        if path == "/api/auth/config":
            self.send_json(200, {"google_auth_enabled": GOOGLE_AUTH_ENABLED})
            return
        with connect() as db:
            user = self.current_user(db)
            if path == "/api/me":
                self.send_json(200, {"user": user_summary(db, user["id"]) if user else None})
                return
            if path == "/api/videos":
                self.list_videos(db, params, user)
                return
            if path.startswith("/api/videos/"):
                video_id = path.rsplit("/", 1)[-1]
                item = video_summary(db, video_id, user["id"] if user else None)
                if not item:
                    self.send_json(404, {"error": "Video not found."})
                    return
                db.execute("UPDATE videos SET views = views + 1 WHERE id = ?", (video_id,))
                item["views"] += 1
                comments = db.execute(
                    """SELECT c.id, c.text, c.created_at, u.id AS user_id, u.username
                       FROM comments c JOIN users u ON u.id = c.user_id
                       WHERE c.video_id = ? ORDER BY c.created_at DESC LIMIT 100""",
                    (video_id,),
                ).fetchall()
                item["comments_list"] = [dict(row) for row in comments]
                self.send_json(200, {"video": item})
                return
            if path.startswith("/api/channels/"):
                channel_id = path.rsplit("/", 1)[-1]
                channel = user_summary(db, channel_id)
                if not channel:
                    self.send_json(404, {"error": "Channel not found."})
                    return
                videos = db.execute(
                    "SELECT id FROM videos WHERE owner_id = ? ORDER BY created_at DESC",
                    (channel_id,),
                ).fetchall()
                channel["videos"] = [
                    video_summary(db, row["id"], user["id"] if user else None)
                    for row in videos
                ]
                channel["subscribed"] = bool(
                    user
                    and db.execute(
                        "SELECT 1 FROM subscriptions WHERE subscriber_id = ? AND channel_id = ?",
                        (user["id"], channel_id),
                    ).fetchone()
                )
                self.send_json(200, {"channel": channel})
                return
        if path.startswith("/media/"):
            self.serve_media(path.rsplit("/", 1)[-1])
            return
        if path == "/" or path == "/kahaaniX.html":
            self.serve_static(ROOT / "kahaaniX.html", "text/html; charset=utf-8")
            return
        self.send_json(404, {"error": "Not found."})

    def list_videos(self, db, params, user):
        category = params.get("category", ["all"])[0]
        query = params.get("q", [""])[0].strip()[:100]
        where, values = [], []
        if category in ("videos", "shorts"):
            where.append("v.category = ?")
            values.append(category)
        if query:
            where.append("(v.title LIKE ? OR v.description LIKE ? OR u.username LIKE ?)")
            values.extend([f"%{query}%"] * 3)
        if params.get("subscriptions", ["0"])[0] == "1":
            if not user:
                self.send_json(401, {"error": "Sign in to view subscriptions."})
                return
            where.append(
                "v.owner_id IN (SELECT channel_id FROM subscriptions WHERE subscriber_id = ?)"
            )
            values.append(user["id"])
        clause = " WHERE " + " AND ".join(where) if where else ""
        rows = db.execute(
            f"""SELECT v.id FROM videos v JOIN users u ON u.id = v.owner_id
                {clause} ORDER BY v.created_at DESC LIMIT 100""",
            values,
        ).fetchall()
        items = [video_summary(db, row["id"], user["id"] if user else None) for row in rows]
        self.send_json(200, {"videos": items})

    def serve_static(self, filepath, content_type):
        try:
            body = filepath.read_bytes()
        except OSError:
            self.send_json(404, {"error": "Page not found."})
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def serve_media(self, video_id, head_only=False):
        if not re.fullmatch(r"[a-f0-9-]{36}", video_id):
            self.send_json(404, {"error": "Video not found."})
            return
        with connect() as db:
            row = db.execute(
                "SELECT filename, content_type FROM videos WHERE id = ?", (video_id,)
            ).fetchone()
        if not row:
            self.send_json(404, {"error": "Video not found."})
            return
        filepath = UPLOAD_DIR / row["filename"]
        try:
            size = filepath.stat().st_size
            start, end, status = 0, size - 1, 200
            requested_range = self.headers.get("Range")
            if requested_range:
                match = re.fullmatch(r"bytes=(\d*)-(\d*)", requested_range.strip())
                if not match or (not match.group(1) and not match.group(2)):
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                if match.group(1):
                    start = int(match.group(1))
                    end = min(int(match.group(2)) if match.group(2) else end, end)
                else:
                    suffix = int(match.group(2))
                    start = max(size - suffix, 0)
                if start >= size or end < start:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                status = 206
            length = end - start + 1
            self.send_response(status)
            self.send_header("Content-Type", row["content_type"])
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("X-Content-Type-Options", "nosniff")
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            if head_only:
                return
            with filepath.open("rb") as media:
                media.seek(start)
                remaining = length
                while remaining:
                    chunk = media.read(min(64 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except OSError:
            self.send_json(404, {"error": "Video file not found."})

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            if path == "/api/signup":
                self.signup()
            elif path == "/api/login":
                self.login()
            elif path == "/api/logout":
                self.logout()
            elif path == "/api/videos":
                self.upload_video()
            elif re.fullmatch(r"/api/videos/[^/]+/(like|comments)", path):
                video_id, action = path.split("/")[-2:]
                if action == "like":
                    self.toggle_like(video_id)
                else:
                    self.add_comment(video_id)
            elif re.fullmatch(r"/api/channels/[^/]+/subscribe", path):
                self.toggle_subscription(path.split("/")[-2])
            else:
                self.send_json(404, {"error": "Not found."})
        except OverflowError as error:
            self.send_json(413, {"error": str(error)})
        except ValueError as error:
            self.send_json(400, {"error": str(error)})

    def signup(self):
        payload = self.read_json()
        username = str(payload.get("username", "")).strip()
        password = str(payload.get("password", ""))
        if not re.fullmatch(r"[\w.-]{3,30}", username, re.UNICODE):
            raise ValueError("Username must be 3-30 characters (letters, numbers, . or _).")
        if len(password) < 8 or len(password) > 256:
            raise ValueError("Password must be at least 8 characters.")
        salt = secrets.token_bytes(16)
        password_hash = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), salt, PASSWORD_ROUNDS
        )
        user_id, now = str(uuid.uuid4()), int(time.time())
        try:
            with connect() as db:
                db.execute(
                    "INSERT INTO users (id, username, password_hash, created_at) VALUES (?, ?, ?, ?)",
                    (user_id, username, f"{salt.hex()}:{password_hash.hex()}", now),
                )
                token = self.create_session(db, user_id)
                profile = user_summary(db, user_id)
        except sqlite3.IntegrityError:
            self.send_json(409, {"error": "That username is already taken."})
            return
        self.send_json(
            201,
            {"user": profile},
            {"Set-Cookie": self.session_cookie(token)},
        )

    def login(self):
        payload = self.read_json()
        username, password = str(payload.get("username", "")).strip(), str(
            payload.get("password", "")
        )
        if len(password) > 256:
            self.send_json(401, {"error": "Incorrect username or password."})
            return
        with connect() as db:
            row = db.execute(
                "SELECT id, password_hash FROM users WHERE username = ? COLLATE NOCASE",
                (username,),
            ).fetchone()
            valid = False
            if row:
                salt_hex, stored_hex = row["password_hash"].split(":", 1)
                candidate = hashlib.pbkdf2_hmac(
                    "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), PASSWORD_ROUNDS
                )
                valid = hmac.compare_digest(candidate.hex(), stored_hex)
            if not valid:
                self.send_json(401, {"error": "Incorrect username or password."})
                return
            token = self.create_session(db, row["id"])
            profile = user_summary(db, row["id"])
        self.send_json(200, {"user": profile}, {"Set-Cookie": self.session_cookie(token)})

    def create_session(self, db, user_id):
        token = secrets.token_urlsafe(32)
        db.execute(
            "INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
            (
                hashlib.sha256(token.encode("ascii")).hexdigest(),
                user_id,
                int(time.time()) + SESSION_AGE,
            ),
        )
        return token

    @staticmethod
    def session_cookie(token):
        secure = " Secure;" if GOOGLE_REDIRECT_URI.startswith("https://") else ""
        return (
            f"kahaani_session={token}; HttpOnly; SameSite=Lax; Path=/;"
            f" Max-Age={SESSION_AGE};{secure}"
        )

    def logout(self):
        with connect() as db:
            user = self.current_user(db)
            if user:
                token = next(
                    part.strip()[len("kahaani_session="):]
                    for part in self.headers.get("Cookie", "").split(";")
                    if part.strip().startswith("kahaani_session=")
                )
                digest = hashlib.sha256(token.encode("ascii", "ignore")).hexdigest()
                db.execute("DELETE FROM sessions WHERE token_hash = ?", (digest,))
        self.send_json(
            200,
            {"ok": True},
            {"Set-Cookie": "kahaani_session=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0"},
        )

    def upload_video(self):
        user = None
        with connect() as db:
            user = self.require_user(db)
        if not user:
            return
        content_type = self.headers.get("Content-Type", "")
        if not content_type.lower().startswith("multipart/form-data;"):
            raise ValueError("Upload a video using the upload form.")
        raw = self.read_body(MAX_UPLOAD + 1024 * 1024)
        envelope = (
            f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("ascii")
            + raw
        )
        message = BytesParser(policy=policy.default).parsebytes(envelope)
        fields, video_part = {}, None
        for part in message.iter_parts():
            name = part.get_param("name", header="content-disposition")
            if name == "video":
                video_part = part
            elif name:
                fields[name] = part.get_content()
        title = str(fields.get("title", "")).strip()[:120]
        description = str(fields.get("description", "")).strip()[:5000]
        category = str(fields.get("category", "videos"))
        if not title:
            raise ValueError("Add a title for your video.")
        if category not in ("videos", "shorts"):
            raise ValueError("Choose videos or shorts.")
        if not video_part or not video_part.get_filename():
            raise ValueError("Choose a video file.")
        data = video_part.get_payload(decode=True) or b""
        if not data or len(data) > MAX_UPLOAD:
            raise ValueError("Video file must be between 1 byte and 100 MB.")
        extension = Path(video_part.get_filename()).suffix.lower()
        expected_type = VIDEO_TYPES.get(extension)
        if not expected_type:
            raise ValueError("Supported formats: MP4, WebM, and MOV.")
        supplied_type = video_part.get_content_type()
        if supplied_type not in ("application/octet-stream", expected_type):
            raise ValueError("The uploaded file type does not match its extension.")
        video_id = str(uuid.uuid4())
        filename = f"{video_id}{extension}"
        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        (UPLOAD_DIR / filename).write_bytes(data)
        try:
            with connect() as db:
                db.execute(
                    """INSERT INTO videos
                       (id, owner_id, title, description, category, filename, content_type, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        video_id, user["id"], title, description, category, filename,
                        expected_type, int(time.time()),
                    ),
                )
                item = video_summary(db, video_id, user["id"])
        except Exception:
            (UPLOAD_DIR / filename).unlink(missing_ok=True)
            raise
        self.send_json(201, {"video": item})

    def toggle_like(self, video_id):
        with connect() as db:
            user = self.require_user(db)
            if not user:
                return
            if not db.execute("SELECT 1 FROM videos WHERE id = ?", (video_id,)).fetchone():
                self.send_json(404, {"error": "Video not found."})
                return
            exists = db.execute(
                "SELECT 1 FROM likes WHERE user_id = ? AND video_id = ?",
                (user["id"], video_id),
            ).fetchone()
            if exists:
                db.execute("DELETE FROM likes WHERE user_id = ? AND video_id = ?", (user["id"], video_id))
            else:
                db.execute("INSERT INTO likes (user_id, video_id) VALUES (?, ?)", (user["id"], video_id))
            count = db.execute("SELECT COUNT(*) FROM likes WHERE video_id = ?", (video_id,)).fetchone()[0]
        self.send_json(200, {"liked": not bool(exists), "likes": count})

    def toggle_subscription(self, channel_id):
        with connect() as db:
            user = self.require_user(db)
            if not user:
                return
            if not user_summary(db, channel_id):
                self.send_json(404, {"error": "Channel not found."})
                return
            if channel_id == user["id"]:
                self.send_json(400, {"error": "You cannot subscribe to your own channel."})
                return
            exists = db.execute(
                "SELECT 1 FROM subscriptions WHERE subscriber_id = ? AND channel_id = ?",
                (user["id"], channel_id),
            ).fetchone()
            if exists:
                db.execute(
                    "DELETE FROM subscriptions WHERE subscriber_id = ? AND channel_id = ?",
                    (user["id"], channel_id),
                )
            else:
                db.execute(
                    "INSERT INTO subscriptions (subscriber_id, channel_id) VALUES (?, ?)",
                    (user["id"], channel_id),
                )
            count = db.execute(
                "SELECT COUNT(*) FROM subscriptions WHERE channel_id = ?", (channel_id,)
            ).fetchone()[0]
        self.send_json(200, {"subscribed": not bool(exists), "subscribers": count})

    def add_comment(self, video_id):
        payload = self.read_json()
        text = str(payload.get("text", "")).strip()
        if not text or len(text) > 2000:
            raise ValueError("Comment must be between 1 and 2,000 characters.")
        with connect() as db:
            user = self.require_user(db)
            if not user:
                return
            if not db.execute("SELECT 1 FROM videos WHERE id = ?", (video_id,)).fetchone():
                self.send_json(404, {"error": "Video not found."})
                return
            comment_id, created_at = str(uuid.uuid4()), int(time.time())
            db.execute(
                "INSERT INTO comments (id, user_id, video_id, text, created_at) VALUES (?, ?, ?, ?, ?)",
                (comment_id, user["id"], video_id, text, created_at),
            )
        self.send_json(
            201,
            {"comment": {"id": comment_id, "text": text, "created_at": created_at,
                         "username": user["username"], "user_id": user["id"]}},
        )

    def do_HEAD(self):
        if self.path.startswith("/media/"):
            self.serve_media(urlparse(self.path).path.rsplit("/", 1)[-1], head_only=True)
            return
        self.send_json(404, {"error": "Not found."})

    def do_OPTIONS(self):
        self.send_json(405, {"error": "Method not allowed."})


if __name__ == "__main__":
    initialize()
    print(f"KahaaniX is running at http://localhost:{PORT}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()

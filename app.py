import anniversary
from billing import invoice_lines, parse_billing
import base64
import io
import mimetypes
import os
import time
import uuid
import bcrypt
import json
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from collections import OrderedDict
from threading import Lock
from tempfile import NamedTemporaryFile
import ssl
import re
import socket
from urllib.parse import parse_qs, quote, unquote, urlparse
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
from http.cookiejar import CookieJar
from urllib.request import build_opener, HTTPCookieProcessor, HTTPSHandler
from typing import Any, Dict, List, Optional

from catalog_tiles import PACKAGES, POSITIONS

import jwt
from jwt import PyJWKClient
from dotenv import load_dotenv
from flask import (
    abort,
    Flask,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

import twilio.jwt.access_token
import twilio.jwt.access_token.grants
from twilio.base.exceptions import TwilioRestException
from twilio.jwt.access_token import AccessToken
from twilio.jwt.access_token.grants import VideoGrant
from twilio.request_validator import RequestValidator
from twilio.http.http_client import TwilioHttpClient


try:
    from twilio.rest import Client as TwilioClient
except ImportError:
    TwilioClient = None

try:
    from supabase import Client, create_client
    try:
        # Some supabase-py versions don't accept http_client; patch to ignore it if present.
        import inspect
        from supabase.lib.client_options import ClientOptions as _ClientOptions
        from supabase.client import Client as _SupabaseClient

        if "http_client" not in inspect.signature(_ClientOptions.__init__).parameters:
            _orig_init = _ClientOptions.__init__

            def _patched_init(self, *args, http_client=None, **kwargs):  # type: ignore[override]
                return _orig_init(self, *args, **kwargs)

            _ClientOptions.__init__ = _patched_init  # type: ignore[assignment]

        # Some versions of Client do not accept proxy; patch to ignore it if missing.
        if "proxy" not in inspect.signature(_SupabaseClient.__init__).parameters:
            _orig_client_init = _SupabaseClient.__init__

            def _patched_client_init(self, *args, proxy=None, **kwargs):  # type: ignore[override]
                return _orig_client_init(self, *args, **kwargs)

            _SupabaseClient.__init__ = _patched_client_init  # type: ignore[assignment]
    except Exception:
        pass
except ImportError:
    Client = None
    create_client = None

load_dotenv(os.path.join(os.path.dirname(__file__), ".env"), override=False)

app = Flask(__name__)
app.config["SECRET_KEY"] = os.getenv("SECRET_KEY", "dev-secret-key")
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=7)

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_SERVICE_KEY = os.getenv("SUPABASE_SERVICE_KEY")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")
SUPABASE_BUCKET = os.getenv("SUPABASE_BUCKET", "Images")
SUPABASE_BOOK_BUCKET = os.getenv("SUPABASE_BOOK_BUCKET", "books")
SUPABASE_VIDEO_BUCKET = os.getenv("SUPABASE_VIDEO_BUCKET", "videos")
SUPABASE_TRUST_ENV = (os.getenv("SUPABASE_TRUST_ENV", "true").lower() in ("1", "true", "yes"))

MUX_TOKEN_ID = os.getenv("MUX_TOKEN_ID", "").strip()
MUX_TOKEN_SECRET = os.getenv("MUX_TOKEN_SECRET", "").strip()
MUX_SIGNING_KEY_ID = os.getenv("MUX_SIGNING_KEY_ID", "").strip()
MUX_SIGNING_PRIVATE_KEY = os.getenv("MUX_SIGNING_PRIVATE_KEY", "").strip()

ALLOWED_REACTIONS = {"like", "love", "wow", "clap"}
ELEVATED_ROLES = {"master", "admin"}
ALLOWED_EXPERT_STATUSES = {"shining expert", "master trainer", "master assistant", "founder", "distributor"}
MAX_VIDEO_MB = int(os.getenv("MAX_VIDEO_MB", "250"))
DISABLE_SSL_VERIFY = os.getenv("DISABLE_SSL_VERIFY", "false").lower() in ("1", "true", "yes")
DOWNLOAD_TIMEOUT_SEC = int(os.getenv("DOWNLOAD_TIMEOUT_SEC", "60"))
CLERK_PUBLISHABLE_KEY = os.getenv("CLERK_PUBLISHABLE_KEY", "")
CLERK_SECRET_KEY = os.getenv("CLERK_SECRET_KEY", "")
CLERK_ISSUER = os.getenv("CLERK_ISSUER", "")
CLERK_AUDIENCE = os.getenv("CLERK_AUDIENCE", "")
CLERK_API_VERSION = os.getenv("CLERK_API_VERSION", "")
TWILIO_KRISP_ASSETS_PATH = os.getenv("TWILIO_KRISP_ASSETS_PATH", "").strip()

RESEND_API_KEY = os.getenv("RESEND_API_KEY", "").strip()
RESEND_FROM = os.getenv("RESEND_FROM", "Shining Brows Academy <no-reply@shiningbrowsacademy.com>").strip()
ADMIN_ORDER_EMAIL = os.getenv("ADMIN_ORDER_EMAIL", "guzideacademy@gmail.com").strip()
APP_BASE_URL = os.getenv("APP_BASE_URL", "https://experts.shiningbrowsacademy.com").rstrip("/")

supabase: Optional[Client] = None
supabase_key = SUPABASE_SERVICE_KEY or SUPABASE_KEY
if SUPABASE_URL and supabase_key and create_client:
    try:
        # Disable proxy usage for Supabase if desired (common cause of proxy errors).
        supabase = create_client(SUPABASE_URL, supabase_key)
        print("Supabase client created")
    except Exception as exc:
        supabase = None
        print("Supabase client could not be created.", exc)
else:
    print("Supabase config missing or supabase-py not installed")


# ---------- Helpers ----------

def fetch_table(table: str, filters: Optional[Dict[str, Any]] = None, *, strict: bool = False) -> List[Dict[str, Any]]:
    """
    Fetch data from Supabase
    """
    if not supabase:
        if strict:
            raise RuntimeError("Student service unavailable")
        return []

    try:
        query = supabase.table(table).select("*")
        if filters is not None:
            for key, value in filters.items():
                query = query.eq(key, value)
        response = query.execute()
        if hasattr(response, "data"):
            return response.data or []
    except Exception as exc:
        if strict:
            raise
        print(f"Supabase fetch exception for {table}: {exc}")

    return []


_storage_urls = OrderedDict()
_storage_urls_lock = Lock()


def build_storage_url(path: str, bucket: str) -> Optional[str]:
    """Return a browser-friendly URL for a stored asset in a bucket."""
    if not path:
        return None
    if path.startswith("http://") or path.startswith("https://"):
        return path
    if not supabase:
        return None
    signed_error: Optional[Exception] = None
    cache_key = (bucket, path)
    with _storage_urls_lock:
        cached = _storage_urls.get(cache_key)
        if cached and cached[0] > time.monotonic():
            _storage_urls.move_to_end(cache_key)
            return cached[1]
    try:
        resp = supabase.storage.from_(bucket).create_signed_url(path, 60 * 60 * 24 * 7)
        if isinstance(resp, dict):
            url = resp.get("signedURL") or resp.get("signedUrl") or resp.get("signed_url")
            if not url and isinstance(resp.get("data"), dict):
                data = resp.get("data")
                url = data.get("signedURL") or data.get("signedUrl") or data.get("signed_url")
        else:
            data = getattr(resp, "data", None)
            url = (
                getattr(resp, "signedURL", None)
                or getattr(resp, "signedUrl", None)
                or getattr(resp, "signed_url", None)
                or (data.get("signedURL") if isinstance(data, dict) else None)
                or (data.get("signedUrl") if isinstance(data, dict) else None)
                or (data.get("signed_url") if isinstance(data, dict) else None)
            )
        if url:
            with _storage_urls_lock:
                _storage_urls[cache_key] = (time.monotonic() + 3600, url)
                _storage_urls.move_to_end(cache_key)
                while len(_storage_urls) > 512:
                    _storage_urls.popitem(last=False)
            return url
    except Exception as exc:
        signed_error = exc

    try:
        public = supabase.storage.from_(bucket).get_public_url(path)
        if public:
            return public
    except Exception as exc:
        print("Public URL fallback failed:", exc)

    if signed_error:
        print("Signed URL generation failed:", signed_error)
    return None


def build_image_url(path: str) -> Optional[str]:
    """Return a browser-friendly URL for a stored image."""
    return build_storage_url(path, SUPABASE_BUCKET)


def get_video_extension(content_type: str, source_url: str = "") -> str:
    """Infer a storage extension from the downloaded video's mime type or URL."""
    mime = (content_type or "").split(";")[0].strip().lower()
    explicit_map = {
        "video/mp4": ".mp4",
        "video/quicktime": ".mov",
        "video/x-m4v": ".m4v",
        "video/webm": ".webm",
        "video/ogg": ".ogv",
        "application/ogg": ".ogv",
    }
    if mime in explicit_map:
        return explicit_map[mime]
    guessed = mimetypes.guess_extension(mime or "")
    if guessed:
        return guessed
    if source_url:
        try:
            parsed = urlparse(source_url)
            _, ext = os.path.splitext(parsed.path)
            if ext:
                return ext.lower()
        except Exception:
            pass
    return ".mp4"


def extract_storage_key(path: str) -> Optional[str]:
    """Extract bucket-relative storage key from a URL or stored path."""
    if not path:
        return None
    if not (path.startswith("http://") or path.startswith("https://")):
        return path
    marker_public = f"/storage/v1/object/public/{SUPABASE_BUCKET}/"
    marker_signed = f"/storage/v1/object/sign/{SUPABASE_BUCKET}/"
    for marker in (marker_public, marker_signed):
        idx = path.find(marker)
        if idx != -1:
            remainder = path[idx + len(marker):]
            return remainder.split("?", 1)[0]
    return None


def extract_storage_key_for_bucket(path: str, bucket: str) -> Optional[str]:
    """Extract bucket-relative storage key from a URL or stored path for a specific bucket."""
    if not path:
        return None
    if not (path.startswith("http://") or path.startswith("https://")):
        return path
    marker_public = f"/storage/v1/object/public/{bucket}/"
    marker_signed = f"/storage/v1/object/sign/{bucket}/"
    for marker in (marker_public, marker_signed):
        idx = path.find(marker)
        if idx != -1:
            remainder = path[idx + len(marker):]
            return remainder.split("?", 1)[0]
    return None


def extract_drive_file_id(url: str) -> Optional[str]:
    if not url:
        return None
    try:
        parsed = urlparse(url)
    except Exception:
        return None
    if "drive.google.com" not in parsed.netloc:
        return None
    if parsed.path.startswith("/file/d/"):
        parts = parsed.path.split("/")
        if len(parts) >= 4:
            return parts[3]
    if parsed.path.startswith("/uc"):
        query = parse_qs(parsed.query)
        file_id = query.get("id", [None])[0]
        if file_id:
            return file_id
    if parsed.path.startswith("/open"):
        query = parse_qs(parsed.query)
        file_id = query.get("id", [None])[0]
        if file_id:
            return file_id
    return None


def _mux_request(method: str, path: str, body: Optional[dict] = None) -> dict:
    credentials = base64.b64encode(f"{MUX_TOKEN_ID}:{MUX_TOKEN_SECRET}".encode()).decode()
    data = json.dumps(body).encode() if body is not None else None
    req = Request(
        f"https://api.mux.com{path}",
        data=data,
        headers={"Authorization": f"Basic {credentials}", "Content-Type": "application/json"},
        method=method,
    )
    with urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode())


def _mux_signed_token(playback_id: str, expiry_seconds: int = 86400) -> str:
    raw_key = MUX_SIGNING_PRIVATE_KEY.replace("\\n", "\n").strip()
    if raw_key.startswith("-----BEGIN"):
        private_key_pem = raw_key
    else:
        private_key_pem = base64.b64decode(raw_key).decode()
    now = int(time.time())
    return jwt.encode(
        {"sub": playback_id, "aud": "v", "exp": now + expiry_seconds, "kid": MUX_SIGNING_KEY_ID},
        private_key_pem,
        algorithm="RS256",
    )


def _is_mux_playback_id(value: str) -> bool:
    """Return True if value looks like a Mux playback ID (no slashes, dots, spaces, or http prefix)."""
    if not value or value.startswith("http") or "/" in value or "." in value or " " in value:
        return False
    return bool(re.match(r'^[a-zA-Z0-9_\-]{8,60}$', value))


def _normalize_name(name: str) -> str:
    return " ".join((name or "").strip().lower().split())


@lru_cache(maxsize=1)
def _get_clerk_jwks_client() -> Optional[PyJWKClient]:
    if not CLERK_ISSUER:
        return None
    jwks_url = f"{CLERK_ISSUER.rstrip('/')}/.well-known/jwks.json"
    return PyJWKClient(jwks_url)


def _verify_clerk_token(token: str) -> Optional[Dict[str, Any]]:
    if not token:
        return None
    jwks_client = _get_clerk_jwks_client()
    if not jwks_client:
        return None
    try:
        signing_key = jwks_client.get_signing_key_from_jwt(token)
        options = {"verify_aud": bool(CLERK_AUDIENCE)}
        decoded = jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            issuer=CLERK_ISSUER or None,
            audience=CLERK_AUDIENCE or None,
            options=options,
        )
        return decoded
    except Exception as exc:
        print("Clerk token verify failed:", exc)
        return None


def _fetch_clerk_user(user_id: str) -> Optional[Dict[str, Any]]:
    if not user_id or not CLERK_SECRET_KEY:
        return None
    url = f"https://api.clerk.com/v1/users/{user_id}"
    headers = {
        "Authorization": f"Bearer {CLERK_SECRET_KEY}",
        "Accept": "application/json",
        "User-Agent": "Mozilla/5.0 (compatible; ClerkBackend/1.0)",
    }
    if CLERK_API_VERSION:
        headers["Clerk-Version"] = CLERK_API_VERSION
    req = Request(url, headers=headers)
    try:
        with urlopen(req, timeout=15) as resp:
            data = resp.read().decode("utf-8")
            return json.loads(data)
    except HTTPError as exc:
        headers = dict(exc.headers or {})
        error_body = exc.read().decode('utf-8')
        print(f"User fetch failed: {exc.code} - {error_body}")
    except Exception as exc:
        print("Clerk user fetch failed:", exc)
    return None


def _clerk_user_email_and_name(user: Dict[str, Any]) -> Dict[str, str]:
    email = ""
    full_name = ""
    if not user:
        return {"email": "", "full_name": ""}
    email_addresses = user.get("email_addresses") or []
    primary_email_id = user.get("primary_email_address_id")
    if primary_email_id and email_addresses:
        for addr in email_addresses:
            if addr.get("id") == primary_email_id:
                email = addr.get("email_address") or ""
                break
    if not email and email_addresses:
        email = email_addresses[0].get("email_address") or ""
    full_name = user.get("full_name") or ""
    if not full_name:
        first = user.get("first_name") or ""
        last = user.get("last_name") or ""
        full_name = f"{first} {last}".strip()
    return {"email": email.strip().lower(), "full_name": full_name.strip()}


def _clerk_guest_profile(user: Dict[str, Any]) -> Dict[str, str]:
    info = _clerk_user_email_and_name(user or {})
    email = info.get("email", "")
    full_name = info.get("full_name", "")
    username = (user or {}).get("username") or ""
    image_url = (
        (user or {}).get("image_url")
        or (user or {}).get("profile_image_url")
        or (user or {}).get("avatar_url")
        or ""
    )
    if not full_name:
        if username:
            full_name = username
        elif email and "@" in email:
            full_name = email.split("@", 1)[0]
    return {
        "name": full_name.strip() or "Misafir",
        "email": email,
        "username": username,
        "avatar_url": image_url,
    }


def _parse_steps(steps: Any) -> List[str]:
    if not steps:
        return []
    if isinstance(steps, list):
        items: List[str] = []
        for raw in steps:
            cleaned = re.sub(r"^•\s*", "", str(raw).strip())
            if cleaned:
                items.append(cleaned)
        return items
    items = []
    for raw in str(steps).splitlines():
        cleaned = re.sub(r"^•\s*", "", raw.strip())
        if cleaned:
            items.append(cleaned)
    return items


def _download_to_temp(response, content_type: str) -> Dict[str, Any]:
    with NamedTemporaryFile(delete=False) as tmp:
        total = 0
        chunk_size = 1024 * 1024
        while True:
            chunk = response.read(chunk_size)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_VIDEO_MB * 1024 * 1024:
                raise ValueError("Dosya boyutu çok büyük.")
            tmp.write(chunk)
        if total == 0:
            raise ValueError("Dosya boş görünüyor.")
        return {"path": tmp.name, "content_type": content_type or "application/octet-stream"}


def download_public_file(url: str) -> Optional[Dict[str, Any]]:
    if not url:
        return None
    req = Request(url, headers={"User-Agent": "Mozilla/5.0"})
    context = None
    if DISABLE_SSL_VERIFY:
        context = ssl._create_unverified_context()
    try:
        with urlopen(req, context=context, timeout=DOWNLOAD_TIMEOUT_SEC) as response:
            content_type = response.headers.get("Content-Type", "").split(";")[0].strip()
            length_header = response.headers.get("Content-Length")
            if length_header:
                max_bytes = MAX_VIDEO_MB * 1024 * 1024
                if int(length_header) > max_bytes:
                    raise ValueError("Dosya boyutu çok büyük.")
            if content_type.startswith("text/html"):
                raise ValueError("Link video dosyasına yönlendirmiyor.")
            return _download_to_temp(response, content_type)
    except (socket.timeout, URLError) as exc:
        raise ValueError("İndirme zaman aşımına uğradı.") from exc


def download_drive_file(file_id: str) -> Optional[Dict[str, Any]]:
    if not file_id:
        return None
    context = None
    if DISABLE_SSL_VERIFY:
        context = ssl._create_unverified_context()
    cookies = CookieJar()
    handlers = [HTTPCookieProcessor(cookies)]
    if context:
        handlers.append(HTTPSHandler(context=context))
    opener = build_opener(*handlers)
    opener.addheaders = [("User-Agent", "Mozilla/5.0")]
    base_url = f"https://drive.google.com/uc?export=download&id={file_id}"
    try:
        response = opener.open(base_url, timeout=DOWNLOAD_TIMEOUT_SEC)
        content_type = response.headers.get("Content-Type", "").split(";")[0].strip()
        if content_type.startswith("text/html"):
            html = response.read().decode("utf-8", errors="ignore")
            token = None
            for cookie in cookies:
                if cookie.name.startswith("download_warning"):
                    token = cookie.value
                    break
            if not token:
                match = re.search(r"confirm=([0-9A-Za-z_]+)", html)
                if match:
                    token = match.group(1)
            confirm_url = None
            if token:
                confirm_url = f"https://drive.google.com/uc?export=download&confirm={token}&id={file_id}"
            else:
                link_match = re.search(r'href="(/uc\?export=download[^"]+)"', html)
                if link_match:
                    confirm_url = f"https://drive.google.com{link_match.group(1)}"
                if not confirm_url:
                    form_match = re.search(r'<form[^>]+action="([^"]+)"', html)
                    if form_match:
                        action = form_match.group(1)
                        if action.startswith("/"):
                            action = f"https://drive.google.com{action}"
                        inputs = dict(re.findall(r'name="([^"]+)" value="([^"]*)"', html))
                        if "id" not in inputs:
                            inputs["id"] = file_id
                        query = "&".join(f"{key}={value}" for key, value in inputs.items() if value is not None)
                        if query:
                            confirm_url = f"{action}?{query}"
            if not confirm_url:
                confirm_url = f"https://drive.google.com/uc?export=download&confirm=t&id={file_id}"
            response = opener.open(confirm_url, timeout=DOWNLOAD_TIMEOUT_SEC)
            content_type = response.headers.get("Content-Type", "").split(";")[0].strip()
            if content_type.startswith("text/html") and not token:
                fallback_url = f"https://drive.google.com/uc?export=download&confirm=1&id={file_id}"
                response = opener.open(fallback_url, timeout=DOWNLOAD_TIMEOUT_SEC)
                content_type = response.headers.get("Content-Type", "").split(";")[0].strip()
            if content_type.startswith("text/html"):
                raise ValueError("Google Drive indirme izni alınamadı.")
        if content_type.startswith("text/html"):
            raise ValueError("Google Drive linki video dosyasına erişemedi.")
        return _download_to_temp(response, content_type)
    except (socket.timeout, URLError) as exc:
        raise ValueError("İndirme zaman aşımına uğradı.") from exc



def convert_image_if_needed(file_bytes: bytes, mimetype: str, extension: str):
    """Convert HEIC/HEIF images to JPEG for browser compatibility.

    Returns a tuple of (bytes, mimetype, extension). If conversion fails,
    the original values are returned.
    """
    ext_lower = (extension or "").lower()
    mime_lower = (mimetype or "").lower()
    is_heic = ext_lower in {".heic", ".heif"} or mime_lower in {
        "image/heic",
        "image/heif",
        "image/heic-sequence",
        "image/heif-sequence",
    }
    if not is_heic:
        return file_bytes, mimetype, extension or ".jpg"

    try:
        from pillow_heif import register_heif_opener
        from PIL import Image

        register_heif_opener()
        img = Image.open(io.BytesIO(file_bytes))
        output = io.BytesIO()
        img.convert("RGB").save(output, format="JPEG", quality=90)
        output.seek(0)
        return output.read(), "image/jpeg", ".jpg"
    except Exception as exc:
        print("HEIC conversion failed, using original bytes:", exc)
        return file_bytes, mimetype, extension or ".jpg"


def normalize_avatar_image(file_bytes: bytes, mimetype: str, extension: str):
    """Auto-orient, resize to <=1024px, and encode avatar images as JPEG."""
    file_bytes, mimetype, extension = convert_image_if_needed(file_bytes, mimetype, extension)
    try:
        from PIL import Image, ImageOps

        try:
            from pillow_heif import register_heif_opener

            register_heif_opener()
        except Exception:
            pass

        img = Image.open(io.BytesIO(file_bytes))
        img = ImageOps.exif_transpose(img)
        img.thumbnail((1024, 1024))
        output = io.BytesIO()
        img.convert("RGB").save(output, format="JPEG", quality=88, optimize=True)
        output.seek(0)
        return output.read(), "image/jpeg", ".jpg"
    except Exception as exc:
        print("Avatar normalization failed, using converted bytes:", exc)
        return file_bytes, mimetype, extension or ".jpg"


def fetch_student_by_name(full_name: str) -> Optional[Dict[str, Any]]:
    """
    Find a student by full name (case-insensitive) in the student table.
    """
    name = full_name.strip().lower()
    if not name:
        return None

    students = fetch_table("shining_brows_student_database")
    for student in students:
        if student.get("name", "").strip().lower() == name:
            return student
    return None

def get_current_student(*, strict: bool = False) -> Optional[Dict[str, Any]]:
    """
    Get currently logged-in student using numeric id stored in session.
    """
    student_id = session.get("student_id")
    if not student_id:
        return None
    results = fetch_table("shining_brows_student_database", {"id": student_id}, strict=strict)
    return results[0] if results else None


# ---------- Routes ----------

@app.route("/")
def index() -> Any:
    return redirect(url_for("dashboard" if session.get("student_id") or session.get("guest") else "login"))


@app.route("/login", methods=["GET", "POST"])
def login() -> Any:
    if request.method == "GET" and session.get("student_id"):
        return redirect(url_for("dashboard"))
    error = None

    if request.method == "POST":
        full_name = request.form.get("full_name", "").strip()
        password = (request.form.get("password") or "").strip()
        if not full_name:
            error = "Lütfen ad soyad giriniz."
        else:
            student = fetch_student_by_name(full_name)
            if student:
                saved_password = student.get("password")
                if not saved_password:
                    error = "Bu kullanıcı için şifre tanımlı değil."
                elif not password:
                    error = "Şifre gerekli."
                elif not bcrypt.checkpw(password.encode("utf-8"), saved_password.encode("utf-8")):
                    error = "Şifre hatalı."
                else:
                    session["student_id"] = student["id"]
                    return redirect(url_for("dashboard"))
            else:
                error = "Uzman bulunamadı. Bilgilerinizi kontrol edin."

    return render_template(
        "login.html",
        error=error,
        clerk_key=CLERK_PUBLISHABLE_KEY,
        clerk_issuer=CLERK_ISSUER,
    )


@app.route("/sign-up")
def sign_up() -> Any:
    return render_template(
        "sign_up.html",
        clerk_key=CLERK_PUBLISHABLE_KEY,
        clerk_issuer=CLERK_ISSUER,
    )


@app.route("/api/clerk/authorize", methods=["POST"])
def clerk_authorize() -> Any:
    payload = request.get_json() or {}
    token = (payload.get("token") or "").strip()
    decoded = _verify_clerk_token(token)
    if not decoded:
        return jsonify({"error": "invalid_token"}), 401
    user_id = decoded.get("sub") or ""
    clerk_user = _fetch_clerk_user(user_id)
    if not clerk_user:
        return jsonify({"error": "identity_service_unavailable"}), 503
    info = _clerk_user_email_and_name(clerk_user)
    email = info.get("email") or ""
    full_name = info.get("full_name") or ""
    if not email or not full_name:
        return jsonify({"error": "missing_identity"}), 400
    try:
        students = fetch_table("shining_brows_student_database", {"email": email}, strict=True)
    except Exception:
        return jsonify({"error": "student_service_unavailable"}), 503
    matched = students[0] if students else None
    session.permanent = True
    if not matched:
        session.pop("student_id", None)
        session["guest"] = True
        session["guest_profile"] = _clerk_guest_profile(clerk_user)
        return jsonify({"ok": True, "guest": True})
    session["student_id"] = matched["id"]
    session.pop("guest", None)
    if supabase and not matched.get("clerk_user_id") and user_id:
        try:
            supabase.table("shining_brows_student_database").update(
                {"clerk_user_id": user_id}
            ).eq("id", matched["id"]).execute()
        except Exception as exc:
            print("Failed to save clerk_user_id:", exc)
    return jsonify({"ok": True, "student_id": matched["id"]})


@app.route("/logout", methods=["GET", "POST"])
def logout() -> Any:
    session.clear()
    if CLERK_PUBLISHABLE_KEY:
        return render_template(
            "logout.html",
            clerk_key=CLERK_PUBLISHABLE_KEY,
            clerk_issuer=CLERK_ISSUER,
        )
    return redirect(url_for("login"))

@app.route("/guest")
def guest() -> Any:
    session.clear()
    session["guest"] = True
    return redirect(url_for("dashboard"))


@app.route("/dashboard")
def dashboard() -> Any:
    if "student_id" not in session and not session.get("guest"):
        return redirect(url_for("login"))
    return render_template(
        "dashboard.html",
        clerk_key=CLERK_PUBLISHABLE_KEY,
        clerk_issuer=CLERK_ISSUER,
        twilio_krisp_assets_path=TWILIO_KRISP_ASSETS_PATH,
    )


@app.route("/api/student")
def api_student() -> Any:
    if session.get("guest"):
        guest_profile = session.get("guest_profile") or {}
        return jsonify(
            {
                "id": None,
                "name": guest_profile.get("name") or "Misafir",
                "role": "guest",
                "email": guest_profile.get("email") or "",
                "username": guest_profile.get("username") or "",
                "phone": "",
                "has_password": True,
                "avatar_url": guest_profile.get("avatar_url") or "../static/img/logo-transparent.png",
                "expert_status": "",
            }
        )
    try:
        student = get_current_student(strict=True)
    except Exception:
        return jsonify({"error": "student_service_unavailable"}), 503
    if not student:
        session.clear()
        return jsonify({"error": "Oturum bulunamadı"}), 401
    student_copy = dict(student)
    has_password = bool(student_copy.pop("password", None))
    student_copy["has_password"] = has_password
    student_copy["show_prices"] = viewer_can_see_prices(student)
    avatar_key = student_copy.get("avatar_url", "")
    if avatar_key:
        student_copy["avatar_path"] = avatar_key
        avatar_url = build_image_url(avatar_key)
        if avatar_url:
            student_copy["avatar_url"] = avatar_url
    return jsonify(student_copy)


# @app.route("/api/auth/check")
# def api_auth_check() -> Any:
#     full_name = (request.args.get("full_name") or "").strip()
#     if not full_name:
#         return jsonify({"found": False, "requires_password": False}), 200
#     student = fetch_student_by_name(full_name)
#     if not student:
#         return jsonify({"found": False, "requires_password": False}), 200
#     return jsonify({"found": True, "requires_password": bool(student.get("password"))}), 200


@app.route("/service-worker.js")
def service_worker() -> Any:
    return send_from_directory(os.path.join(app.root_path, "static", "js"), "service-worker.js")


@app.route("/manifest.json")
def web_manifest() -> Any:
    return send_from_directory(os.path.join(app.root_path, "static"), "manifest.json")


@app.route("/.well-known/assetlinks.json")
def assetlinks() -> Any:
    return send_from_directory(os.path.join(app.root_path, ".well-known"), "assetlinks.json")


# ---------- Support ----------

@app.route("/api/support", methods=["POST"])
def api_support() -> Any:
    student = get_current_student()
    if not student:
        return jsonify({"error": "Oturum bulunamadı"}), 401

    payload = request.get_json() or {}
    subject = payload.get("subject", "").strip()
    message = payload.get("message", "").strip()

    if not subject or not message:
        return jsonify({"error": "Lütfen konu ve mesaj girin."}), 400

    record = {
        "student_id": student["id"],
        "subject": subject,
        "message": message,
        "created_at": datetime.now(UTC).isoformat(),
        "status": "open",
    }

    if supabase:
        try:
            supabase.table("support_requests").insert(record).execute()
        except Exception as exc:
            print("Support insert failed:", exc)
            return jsonify({"error": "Destek kaydı oluşturulamadı."}), 500
    else:
        return jsonify({"Supabase Error": "Supabase bağlantı hatası."})

    return jsonify({"ok": True})

# ---------- Orders ----------

def send_resend_email(to: str, subject: str, html: str) -> Dict[str, Any]:
    """Send one email through Resend. Logs and returns status; never raises."""
    status: Dict[str, Any] = {"ok": False, "to": to or "", "subject": subject}
    if not RESEND_API_KEY:
        print("Resend skipped (no RESEND_API_KEY):", subject)
        status["error"] = "missing_api_key"
        return status
    if not to:
        print("Resend skipped (no recipient):", subject)
        status["error"] = "missing_recipient"
        return status
    payload = json.dumps({"from": RESEND_FROM, "to": [to], "subject": subject, "html": html}).encode()
    req = Request(
        "https://api.resend.com/emails",
        data=payload,
        headers={
            "Authorization": f"Bearer {RESEND_API_KEY}",
            "Content-Type": "application/json",
            "User-Agent": "shining-brows-experts/1.0",
        },
        method="POST",
    )
    try:
        # timeout is mandatory: this runs inline in the order request
        with urlopen(req, timeout=10) as resp:
            response_body = resp.read().decode("utf-8", "replace")
            response_json = json.loads(response_body) if response_body else {}
            status.update({"ok": True, "id": response_json.get("id"), "status_code": resp.status})
            print(f"Resend email sent to {to}: {subject} ({status.get('id') or resp.status})")
            return status
    except HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", "replace")
        except Exception:
            pass
        print(f"Resend email failed ({exc.code}) to {to}:", body)
        status.update({"status_code": exc.code, "error": body or str(exc)})
        return status
    except Exception as exc:
        print(f"Resend email failed to {to}:", exc)
        status["error"] = str(exc)
        return status


def _parse_price(value: Any) -> Optional[float]:
    """products.price may be numeric or text ('1.250,00 ₺'); return None when unusable."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    cleaned = re.sub(r"[^\d,.\-]", "", str(value)).strip()
    if not cleaned:
        return None
    if "," in cleaned and "." in cleaned:
        cleaned = cleaned.replace(".", "").replace(",", ".")
    elif "," in cleaned:
        cleaned = cleaned.replace(",", ".")
    try:
        return float(cleaned)
    except ValueError:
        return None


def viewer_can_see_prices(student: Optional[Dict[str, Any]]) -> bool:
    if not student or student.get("role") == "guest":
        return False
    # country is set by admins in Supabase (see migration 20261208000000); KKTC shares +90, so phone can't decide
    return student.get("role") in ELEVATED_ROLES or str(student.get("country") or "").strip().upper() == "TR"


def current_viewer_can_see_prices() -> bool:
    if session.get("guest") or "student_id" not in session:
        return False
    try:
        return viewer_can_see_prices(get_current_student())
    except Exception:
        return False  # fail closed: no prices when the expert can't be loaded


def strip_prices(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [{k: v for k, v in row.items() if k != "price"} for row in rows]


def format_try(value: Optional[float]) -> str:
    if value is None:
        return "-"
    formatted = f"{value:,.2f}".replace(",", " ").replace(".", ",").replace(" ", ".")
    return f"{formatted} ₺"


def format_order_number(order_id: Any) -> str:
    if order_id is None:
        return "-"
    raw = str(order_id).strip()
    if not raw:
        return "-"
    compact = re.sub(r"[^A-Za-z0-9]", "", raw).upper()
    if not compact:
        return raw.upper()
    return f"SB-{compact[-8:]}"


def price_order_items(items: List[Dict[str, Any]]) -> tuple:
    """Resolve each line's name and unit price from the products table, never from the client."""
    rows = [item for item in items if isinstance(item, dict)]
    product_map: Dict[str, Dict[str, Any]] = {}
    product_ids = [item.get("product_id") for item in rows if item.get("product_id") is not None]
    if product_ids and supabase:
        try:
            response = (
                supabase.table("products")
                .select("id,name,price")
                .in_("id", product_ids)
                .execute()
            )
            for row in getattr(response, "data", []) or []:
                product_map[str(row.get("id"))] = row
        except Exception as exc:
            print("Product price lookup failed:", exc)

    priced: List[Dict[str, Any]] = []
    subtotal = 0.0
    for item in rows:
        try:
            qty = max(1, int(item.get("qty") or 1))
        except (TypeError, ValueError):
            qty = 1
        product = product_map.get(str(item.get("product_id")))
        if product is None:
            print("Unknown product in order:", item.get("product_id"))
            unit_price = None
            name = item.get("name") or "Ürün"
        else:
            unit_price = _parse_price(product.get("price"))
            name = product.get("name") or item.get("name") or "Ürün"
        line_total = unit_price * qty if unit_price is not None else None
        if line_total is not None:
            subtotal += line_total
        priced.append(
            {
                "product_id": item.get("product_id"),
                "name": name,
                "qty": qty,
                "unit_price": unit_price,
                "line_total": line_total,
            }
        )
    return priced, subtotal


def notify_invoice_sms(number, invoice, paid):
    # No fallback recipient for sensitive invoice details.
    phone = os.getenv("ADMIN_ORDER_PHONE", "").strip()
    sid = os.getenv("TWILIO_ACCOUNT_SID")
    token = os.getenv("TWILIO_AUTH_TOKEN")
    sender = os.getenv("TWILIO_SMS_NUMBER")
    if not (TwilioClient and sid and token and sender and re.fullmatch(r"\+[1-9][0-9]{7,14}", phone)):
        app.logger.warning("Invoice SMS unavailable. Check ADMIN_ORDER_PHONE and Twilio configuration.")
        return False
    try:
        status = "Ödendi" if paid else "Ödeme bekleniyor"
        lines = [f"Shining Brows · {number} · {status}"]
        lines.extend(f"{label}: {value}" for label, value in invoice_lines(invoice))
        TwilioClient(sid, token, http_client=TwilioHttpClient(timeout=5)).messages.create(
            from_=sender, to=phone, body="\n".join(lines))
        return True
    except Exception:
        app.logger.warning("Admin invoice SMS failed for %s", number)
        return False


def _order_app_url(order_id: Any = None) -> str:
    raw = str(order_id or "").strip()
    if raw and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", raw):
        return f"{APP_BASE_URL}/app/orders?orderId={raw}"
    return f"{APP_BASE_URL}/app/orders"


@app.route("/app/orders", methods=["GET"])
def open_app_orders() -> Any:
    raw = str(request.args.get("orderId") or "").strip()
    if raw and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", raw):
        deep_link = f"shiningbrows://history?orderId={raw}"
    else:
        deep_link = "shiningbrows://history"
    return render_template(
        "open_app.html",
        deep_link=deep_link,
        logo_url=f"{APP_BASE_URL}/static/img/sb-logo.png",
    )


def send_order_emails(
    order_id: Any,
    student: Dict[str, Any],
    items: List[Dict[str, Any]],
    subtotal: float,
    total_qty: int,
) -> Dict[str, Any]:
    """Customer receipt + admin notification. Never raises; email must not fail an order."""
    result: Dict[str, Any] = {"customer": {"ok": False}, "admin": {"ok": False}}
    try:
        points_used = int(student.get("order_points_used") or 0)
        points_discount = float(student.get("order_points_discount") or 0)
        is_full_points = points_used > 0 and subtotal <= 0
        display_subtotal = subtotal + points_discount if points_used > 0 else subtotal
        context = {
            "order_id": format_order_number(order_id),
            "raw_order_id": order_id if order_id is not None else "-",
            "order_date": datetime.now(UTC).strftime("%d.%m.%Y %H:%M"),
            "customer_name": student.get("name") or "-",
            "customer_email": student.get("email") or "-",
            "customer_phone": student.get("phone") or "-",
            "paid_delivery": student.get("paid_delivery"),
            "points_used": points_used,
            "points_used_text": f"{points_used:,}".replace(",", "."),
            "points_discount_text": format_try(points_discount),
            "is_full_points": is_full_points,
            "items": [
                {
                    "name": item["name"],
                    "qty": item["qty"],
                    "unit_price_text": format_try(item["unit_price"]),
                    "line_total_text": format_try(item["line_total"]),
                }
                for item in items
            ],
            "subtotal_text": format_try(display_subtotal),
            "total_text": format_try(subtotal),
            "total_qty": total_qty,
            "cta_url": _order_app_url(order_id),
            "logo_url": f"{APP_BASE_URL}/static/img/sb-logo.png",
        }
    except Exception as exc:
        print("Order email context build failed:", exc)
        result["error"] = str(exc)
        return result

    try:
        html = render_template("emails/order_customer.html", **context)
        result["customer"] = send_resend_email(
            student.get("email") or "",
            f"Siparişiniz alındı - #{context['order_id']}",
            html,
        )
    except Exception as exc:
        print("Customer order email failed:", exc)
        result["customer"] = {"ok": False, "error": str(exc)}

    invoice = student.get("order_billing")
    if invoice:
        result["invoice_sms"] = notify_invoice_sms(context["order_id"], invoice, bool(student.get("paid_delivery")))
    try:
        html = render_template("emails/order_admin.html", invoice=invoice_lines(invoice) if invoice else [], **context)
        result["admin"] = send_resend_email(
            ADMIN_ORDER_EMAIL,
            f"Yeni sipariş #{context['order_id']} - {context['customer_name']}",
            html,
        )
    except Exception as exc:
        print("Admin order email failed:", exc)
        result["admin"] = {"ok": False, "error": str(exc)}

    return result


ORDER_STATUS_MAP = {
    "new": "preparing",
    "pending": "preparing",
    "preparing": "preparing",
    "hazırlanıyor": "preparing",
    "hazirlaniyor": "preparing",
    "shipped": "shipped",
    "kargoda": "shipped",
    "kargoya verildi": "shipped",
    "kargoya_verildi": "shipped",
    "delivered": "delivered",
    "completed": "delivered",
    "ulaşıldı": "delivered",
    "ulasildi": "delivered",
    "teslim edildi": "delivered",
    "cancelled": "cancelled",
    "canceled": "cancelled",
    "iptal": "cancelled",
}


ORDER_STATUS_NOTIFICATIONS = {
    "shipped": {
        "table": "expert_shipment_notifications",
        "template": "emails/order_shipped.html",
        "subject": "Siparişiniz kargoya verildi! · {number}",
        "push_title": "Siparişin kargoya verildi!",
        "push_body": "{number} numaralı siparişini kargo firmasına teslim ettik.",
        "push_type": "order_shipped",
        "label": "Shipment",
    },
    "delivered": {
        "table": "expert_delivery_notifications",
        "template": "emails/order_delivered.html",
        "subject": "Siparişiniz teslim edildi! · {number}",
        "push_title": "Siparişin teslim edildi!",
        "push_body": "{number} numaralı siparişin teslim edildi. Ürünlerini keyifle kullan!",
        "push_type": "order_delivered",
        "label": "Delivery",
    },
}


def _extract_order_email_items(order: Dict[str, Any]) -> List[Dict[str, Any]]:
    raw_items = order.get("items")
    if isinstance(raw_items, list) and raw_items:
        parsed = []
        for entry in raw_items:
            if isinstance(entry, dict) and entry.get("name"):
                parsed.append({"name": str(entry["name"]), "qty": entry.get("qty")})
        if parsed:
            return parsed
    text = str(order.get("order_text") or "").strip()
    if not text:
        return []
    out = []
    for line in text.splitlines():
        clean = line.strip()
        if not clean:
            continue
        m = re.match(r"^(\d+)\s*[×xX]\s*(.+)$", clean)
        if m:
            out.append({"name": m.group(2).strip(), "qty": int(m.group(1))})
        else:
            out.append({"name": clean, "qty": None})
    return out


def _order_status_delivery(event, channel, student_id, order):
    """Return provider acceptance, not a claim of delivery to the device."""
    spec = ORDER_STATUS_NOTIFICATIONS[event]
    number = order["order_number"]
    order_id = str(order["id"])
    if channel == "email":
        rows = (supabase.table("shining_brows_student_database").select("name,email")
                .eq("id", student_id).limit(1).execute().data or [])
        email = (rows[0].get("email") or "").strip() if rows else ""
        if not email:
            return "skipped"
        html = render_template(
            spec["template"],
            number=number,
            name=rows[0].get("name"),
            items=_extract_order_email_items(order),
            status_date=datetime.now(UTC).strftime("%d.%m.%Y %H:%M"),
            cta_url=_order_app_url(order_id),
            logo_url=f"{APP_BASE_URL}/static/img/sb-logo.png",
        )
        result = send_resend_email(email, spec["subject"].format(number=number), html)
        return "accepted" if result.get("ok") else "unconfirmed"

    from iyzico_checkout import EXPO_TOKEN_RE, send_expo_push
    rows = (supabase.table("expert_campaign_choices").select("push_token")
            .eq("student_id", student_id).eq("push", True).limit(1).execute().data or [])
    token = rows[0].get("push_token") if rows else None
    if not isinstance(token, str) or not EXPO_TOKEN_RE.fullmatch(token):
        return "skipped"
    sent, _, _ = send_expo_push(
        [token],
        spec["push_title"],
        spec["push_body"].format(number=number),
        {"type": spec["push_type"], "orderId": order_id},
    )
    return "accepted" if sent == 1 else "unconfirmed"


def notify_order_status(order, event):
    spec = ORDER_STATUS_NOTIFICATIONS.get(event)
    student_id = order.get("student_id")
    if not spec or student_id is None:
        return
    order_id = str(order["id"])
    table_name = spec["table"]
    label = spec["label"]
    for channel in ("email", "push"):
        try:
            def change_state(values, expected):
                return (supabase.table(table_name).update(values)
                        .eq("order_id", order_id).eq("channel", channel)
                        .eq("student_id", student_id).eq("state", expected).execute().data)

            # PostgreSQL serializes competing claims. Never replay a claim after
            # a timeout: the provider may have received it even if we lost the reply.
            if not change_state({"state": "claimed", "claimed_at": datetime.now(UTC).isoformat()}, "pending"):
                continue
            outcome = "unconfirmed"
            try:
                outcome = _order_status_delivery(event, channel, student_id, order)
            finally:
                change_state({"state": outcome}, "claimed")
            if outcome != "accepted":
                app.logger.warning("%s %s %s for order %s", label, channel, outcome, order_id)
        except Exception as exc:
            app.logger.error("%s %s error for order %s (%s)", label, channel, order_id, type(exc).__name__)


def notify_shipment(order):
    notify_order_status(order, "shipped")


@app.route("/api/orders/<order_id>/status", methods=["POST"])
def api_order_update_status(order_id: str) -> Any:
    student = get_current_student()
    if not student:
        return jsonify({"error": "Oturum bulunamadı"}), 401
    if student.get("role") not in ELEVATED_ROLES:
        return jsonify({"error": "Yetkisiz işlem"}), 403
    if not supabase:
        return jsonify({"error": "Supabase yapılandırması eksik."}), 500
    clean_order_id = str(order_id or "").strip()
    if not clean_order_id:
        return jsonify({"error": "Geçersiz sipariş numarası."}), 400
    payload = request.get_json() or {}
    raw = str(payload.get("status") or "").strip().lower()
    normalized = ORDER_STATUS_MAP.get(raw)
    if not normalized:
        return jsonify({"error": "Geçersiz sipariş durumu."}), 400
    try:
        response = (
            supabase.table("orders")
            .update({"status": normalized})
            .eq("id", clean_order_id)
            .execute()
        )
        updated = getattr(response, "data", []) or []
        if not updated:
            return jsonify({"error": "Sipariş bulunamadı."}), 404
        row = dict(updated[0])
        row["order_number"] = format_order_number(row.get("id"))
        if normalized in ORDER_STATUS_NOTIFICATIONS:
            notify_order_status(row, normalized)
        return jsonify(row), 200
    except Exception as exc:
        print("Order status update failed:", exc)
        return jsonify({"error": "Sipariş durumu güncellenemedi."}), 500


@app.route("/api/orders", methods=["POST", "GET"])
def api_orders() -> Any:
    if request.method == "GET":
        student = get_current_student()
        if not student:
            return jsonify({"items": [], "page": 1, "page_size": 10, "has_more": False}), 200
        if not supabase:
            return jsonify({"error": "Supabase yapılandırması eksik."}), 500
        is_admin = student.get("role") in ELEVATED_ROLES
        try:
            page = int(request.args.get("page", "1"))
        except ValueError:
            page = 1
        try:
            page_size = int(request.args.get("page_size", "10"))
        except ValueError:
            page_size = 10
        page = max(page, 1)
        page_size = min(max(page_size, 1), 50)
        start = (page - 1) * page_size
        end = start + page_size - 1
        try:
            query = (
                supabase.table("orders")
                .select("id,student_id,phone,order_text,total_qty,status,created_at" + (",billing" if student.get("role") == "admin" else ""))
                .order("created_at", desc=True)
                .range(start, end)
            )
            if not is_admin:
                query = query.eq("student_id", student["id"])
            response = query.execute()
            items = getattr(response, "data", []) or []
            for item in items:
                item["order_number"] = format_order_number(item.get("id"))
            if items:
                try:
                    try:
                        payments = (
                            supabase.table("expert_payments")
                            .select("order_id,student_id,delivery,amount,points_used,points_discount")
                            .eq("mode", "live")
                            .eq("state", "paid")
                            .in_("order_id", [str(i["id"]) for i in items])
                            .execute()
                            .data
                        )
                    except Exception:
                        payments = (
                            supabase.table("expert_payments")
                            .select("order_id,student_id,delivery,amount")
                            .eq("mode", "live")
                            .eq("state", "paid")
                            .in_("order_id", [str(i["id"]) for i in items])
                            .execute()
                            .data
                        )
                    paid = {p["order_id"]: p for p in payments}
                    for item in items:
                        payment = paid.get(str(item["id"]))
                        if payment and (student.get("role") == "admin" or payment["student_id"] == student["id"]):
                            shipping = dict(payment["delivery"])
                            invoice = shipping.pop("billing", None)
                            item.update(
                                delivery=shipping,
                                paid_amount=payment["amount"],
                                points_used=int(payment.get("points_used") or 0),
                                points_discount=float(payment.get("points_discount") or 0),
                            )
                            if student.get("role") == "admin" and invoice:
                                item["billing"] = invoice
                except Exception:
                    app.logger.warning("Payment details unavailable for order history")
            if is_admin and items:
                student_ids = {item.get("student_id") for item in items if item.get("student_id") is not None}
                if student_ids:
                    try:
                        student_response = (
                            supabase.table("shining_brows_student_database")
                            .select("id,name,email,phone")
                            .in_("id", list(student_ids))
                            .execute()
                        )
                        student_rows = getattr(student_response, "data", []) or []
                        student_map = {row.get("id"): row for row in student_rows}
                        for item in items:
                            sid = item.get("student_id")
                            if sid in student_map:
                                row = student_map[sid]
                                item["student_name"] = row.get("name")
                                item["student_email"] = row.get("email")
                                item["student_phone"] = row.get("phone") or item.get("phone")
                    except Exception as exc:
                        print("Order student lookup failed:", exc)
            has_more = len(items) == page_size
            return jsonify(
                {"items": items, "page": page, "page_size": page_size, "has_more": has_more, "admin": is_admin}
            ), 200, {"Cache-Control": "private, no-store"}
        except Exception as exc:
            print("Order history fetch failed:", exc)
            return jsonify({"error": "Siparişler yüklenemedi."}), 500
    student = get_current_student()
    if not student:
        return jsonify({"error": "Oturum bulunamadı"}), 401
    phone = (student.get("phone") or "").strip()
    if not phone:
        return jsonify({"error": "missing_phone"}), 400
    payload = request.get_json() or {}
    invoice = parse_billing(payload.get("billing"))
    order = (payload.get("order") or "").strip()
    items = payload.get("items") or []
    total_qty = payload.get("total_qty")
    if not order:
        return jsonify({"error": "Sipariş içeriği gerekli."}), 400
    if not supabase:
        return jsonify({"error": "Supabase yapılandırması eksik."}), 500

    account_sid = os.getenv("TWILIO_ACCOUNT_SID", "")
    auth_token = os.getenv("TWILIO_AUTH_TOKEN", "")
    from_sms = os.getenv("TWILIO_SMS_NUMBER", "")
    admin_phone = os.getenv("ADMIN_ORDER_PHONE", "+905544610207")

    if total_qty is None:
        try:
            total_qty = sum(int(item.get("qty", 0)) for item in items if isinstance(item, dict))
        except Exception:
            total_qty = 0

    body = (
        "Siparişiniz alındı!\n"
        f"Sipariş içeriğiniz: {order}.\n"
        f"Toplam adet: {total_qty}.\n"
        "Shining Brows ile güzellikte fark yaratın."
    )
    # prices come from the products table, never from the client payload
    items, subtotal = price_order_items(items)
    if viewer_can_see_prices(student) and items and anniversary.active():
        percent = anniversary.rate(supabase, student)
        if any(i["line_total"] is None for i in items):
            abort(409)
        cents = round(subtotal * 100)
        discount = anniversary.savings(cents, percent)
        items = discount_lines(items, cents, discount)
        subtotal = (cents - discount) / 100

    try:
        order_record = {
            "student_id": student["id"],
            "phone": phone,
            "order_text": order,
            "items": items,
            "status": "new",
            "created_at": datetime.now(UTC).isoformat(),
            "notes": None,
            "total_qty": total_qty,
        }
        if invoice:
            order_record["billing"] = invoice
        inserted = getattr(supabase.table("orders").insert(order_record).execute(), "data", []) or []
        order_id = inserted[0].get("id") if inserted else None
        order_number = format_order_number(order_id)
    except Exception as exc:
        print("Order insert failed:", exc)
        return jsonify({"error": "Sipariş kaydedilemedi."}), 500

    # order is saved; everything below is best-effort notification
    email_status = send_order_emails(order_id, dict(student, order_billing=invoice), items, subtotal, total_qty)

    if TwilioClient is None or not account_sid or not auth_token or not from_sms:
        print("Order SMS skipped: Twilio not configured")
        return jsonify({"ok": True, "order_id": order_id, "order_number": order_number, "sms": False, "email": email_status})

    try:
        client = TwilioClient(account_sid, auth_token)
        message = client.messages.create(
            from_=from_sms,
            to=phone,
            body=body,
        )
        admin_body = (
            f"Yeni sipariş: {student.get('name', '')} ({phone}).\n"
            f"İçerik: {order}.\n"
            f"Toplam adet: {total_qty}."
        )
        client.messages.create(
            from_=from_sms,
            to=admin_phone,
            body=admin_body,
        )
        return jsonify({"ok": True, "order_id": order_id, "order_number": order_number, "sms": True, "sid": message.sid, "email": email_status})
    except Exception as exc:
        # The order row already exists; a 500 here made the client keep the cart and re-submit.
        print("Order SMS failed:", exc)
        return jsonify({"ok": True, "order_id": order_id, "order_number": order_number, "sms": False, "email": email_status})

# ---------- Books ----------

@app.route("/api/books", methods=["GET"])
def api_books_get() -> Any:
    if not supabase:
        return jsonify([])
    try:
        response = (
            supabase.table("books")
            .select("id,title,pdf_path,pdf_url,created_at")
            .order("created_at", desc=True)
            .execute()
        )
        books = getattr(response, "data", []) or []
        return jsonify(books)
    except Exception as exc:
        print("Books fetch failed:", exc)
        return jsonify([])


# ---------- Videos ----------

@app.route("/api/videos", methods=["GET"])
def api_videos_get() -> Any:
    if not supabase:
        return jsonify([])
    try:
        response = (
            supabase.table("videos")
            .select("id,title,video_url,created_at,student_id")
            .order("created_at", desc=True)
            .execute()
        )
        videos = getattr(response, "data", []) or []
        for video in videos:
            stored_value = video.get("video_url", "")
            video["video_path"] = stored_value
            if _is_mux_playback_id(stored_value):
                video["playback_id"] = stored_value
                if MUX_SIGNING_KEY_ID and MUX_SIGNING_PRIVATE_KEY:
                    try:
                        video["token"] = _mux_signed_token(stored_value)
                    except Exception as exc:
                        print("Mux token generation failed:", exc)
                video["video_url"] = f"https://stream.mux.com/{stored_value}.m3u8"
            else:
                url = build_storage_url(stored_value, SUPABASE_VIDEO_BUCKET) if stored_value else None
                if url and url.startswith("http"):
                    video["video_url"] = url
                elif not (stored_value or "").startswith("http"):
                    video["video_url"] = None
                    video["broken"] = True
        return jsonify(videos)
    except Exception as exc:
        print("Videos fetch failed:", exc)
        return jsonify([])


@app.route("/api/videos/import", methods=["POST"])
def api_videos_import() -> Any:
    student = get_current_student()
    if not student:
        return jsonify({"error": "Oturum bulunamadı"}), 401
    if student.get("role") not in ELEVATED_ROLES:
        return jsonify({"error": "Yetkisiz işlem"}), 403
    if not supabase:
        return jsonify({"error": "Supabase yapılandırması eksik."}), 500

    payload = request.get_json() or {}
    url = (payload.get("url") or "").strip()
    title = (payload.get("title") or "Video").strip()
    if not url:
        return jsonify({"error": "Mux Playback ID veya video linki gerekli."}), 400

    if _is_mux_playback_id(url):
        playback_id = url
    else:
        if not MUX_TOKEN_ID or not MUX_TOKEN_SECRET:
            return jsonify({"error": "Mux yapılandırması eksik."}), 500
        try:
            policy = "signed" if MUX_SIGNING_KEY_ID else "public"
            mux_resp = _mux_request("POST", "/video/v1/assets", {
                "input": [{"url": url}],
                "playback_policy": [policy],
            })
            asset = mux_resp.get("data", {})
            playback_ids = asset.get("playback_ids", [])
            if not playback_ids:
                return jsonify({"error": "Mux playback ID alınamadı."}), 500
            playback_id = playback_ids[0]["id"]
        except Exception as exc:
            print("Mux asset creation failed:", exc)
            return jsonify({"error": "Video linki geçersiz veya Mux'a ulaşılamadı. Mux Playback ID'nizi doğrudan yapıştırmayı deneyin."}), 500

    record: Dict[str, Any] = {
        "title": title,
        "video_url": playback_id,
        "student_id": student["id"],
        "created_at": datetime.now(UTC).isoformat(),
    }
    try:
        db_response = supabase.table("videos").insert(record).execute()
        inserted = getattr(db_response, "data", []) or []
        if inserted:
            record.update(inserted[0])
    except Exception as exc:
        print("Video DB insert failed:", exc)

    record["playback_id"] = playback_id
    if MUX_SIGNING_KEY_ID and MUX_SIGNING_PRIVATE_KEY:
        try:
            record["token"] = _mux_signed_token(playback_id)
        except Exception as exc:
            print("Mux token generation failed:", exc)
    record["video_url"] = f"https://stream.mux.com/{playback_id}.m3u8"
    record["video_path"] = playback_id
    return jsonify(record), 201


@app.route("/api/videos/<int:video_id>", methods=["PUT", "DELETE"])
def api_videos_update_delete(video_id: int) -> Any:
    student = get_current_student()
    if not student:
        return jsonify({"error": "Oturum bulunamadı"}), 401
    if student.get("role") not in ELEVATED_ROLES:
        return jsonify({"error": "Yetkisiz işlem"}), 403
    if not supabase:
        return jsonify({"error": "Supabase yapılandırması eksik."}), 500

    if request.method == "PUT":
        payload = request.get_json() or {}
        title = (payload.get("title") or "").strip()
        if not title:
            return jsonify({"error": "Başlık gerekli."}), 400
        try:
            response = (
                supabase.table("videos")
                .update({"title": title})
                .eq("id", video_id)
                .execute()
            )
            updated = getattr(response, "data", []) or []
            if not updated:
                return jsonify({"error": "Video bulunamadı."}), 404
            video = updated[0]
            stored_value = video.get("video_url", "")
            video["video_path"] = stored_value
            url = build_storage_url(stored_value, SUPABASE_VIDEO_BUCKET) if stored_value else None
            if url:
                video["video_url"] = url
            return jsonify(video)
        except Exception as exc:
            print("Video update failed:", exc)
            return jsonify({"error": "Video güncellenemedi."}), 500

    try:
        response = supabase.table("videos").select("id,video_url").eq("id", video_id).execute()
        rows = getattr(response, "data", []) or []
        if not rows:
            return jsonify({"error": "Video bulunamadı."}), 404
        video = rows[0]
    except Exception as exc:
        print("Video lookup failed:", exc)
        return jsonify({"error": "Video bulunamadı."}), 404

    stored_value = video.get("video_url", "")
    storage_key = extract_storage_key_for_bucket(stored_value, SUPABASE_VIDEO_BUCKET)
    if storage_key:
        try:
            supabase.storage.from_(SUPABASE_VIDEO_BUCKET).remove([storage_key])
        except Exception as exc:
            print("Video storage delete failed:", exc)

    try:
        supabase.table("videos").delete().eq("id", video_id).execute()
    except Exception as exc:
        print("Video delete failed:", exc)
        return jsonify({"error": "Video silinemedi."}), 500

    return jsonify({"ok": True})

###* Live Meetings

TWILIO_VIDEO_STATUS_CALLBACK_URL = os.getenv("TWILIO_VIDEO_STATUS_CALLBACK_URL", "").strip()
TWILIO_VIDEO_TOKEN_TTL = int(os.getenv("TWILIO_VIDEO_TOKEN_TTL", "3600"))
TWILIO_VALIDATE_WEBHOOK_SIGNATURE = (
    os.getenv("TWILIO_VALIDATE_WEBHOOK_SIGNATURE", "false").lower() in ("1", "true", "yes")
)


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _slugify(value: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", (value or "").strip().lower())
    return cleaned.strip("-") or "workshop"


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _live_workshop_select() -> str:
    return (
        "id,title,instructor,date,location,image_url,"
        "live_room_name,live_room_sid,live_status,live_started_at,live_ended_at,"
        "live_host_identity,live_recording_enabled,live_last_event,live_last_event_at"
    )


def _serialize_live_workshop(workshop: Dict[str, Any]) -> Dict[str, Any]:
    room_name = (workshop.get("live_room_name") or "").strip()
    status = (workshop.get("live_status") or "idle").strip() or "idle"
    return {
        "id": workshop.get("id"),
        "title": workshop.get("title"),
        "date": workshop.get("date"),
        "location": workshop.get("location"),
        "live_room_name": room_name,
        "live_room_sid": workshop.get("live_room_sid"),
        "live_status": status,
        "live_started_at": workshop.get("live_started_at"),
        "live_ended_at": workshop.get("live_ended_at"),
        "live_host_identity": workshop.get("live_host_identity"),
        "live_recording_enabled": _as_bool(workshop.get("live_recording_enabled"), False),
        "live_last_event": workshop.get("live_last_event"),
        "live_last_event_at": workshop.get("live_last_event_at"),
        "can_join": bool(room_name and status == "live"),
    }


def _validate_twilio_video_config(require_auth_token: bool = False) -> Optional[str]:
    if TwilioClient is None:
        return "Twilio SDK yüklü değil."
    required = {
        "TWILIO_ACCOUNT_SID": os.getenv("TWILIO_ACCOUNT_SID", "").strip(),
        "TWILIO_API_KEY_SID": os.getenv("TWILIO_API_KEY_SID", "").strip(),
        "TWILIO_API_KEY_SECRET": os.getenv("TWILIO_API_KEY_SECRET", "").strip(),
    }
    if require_auth_token:
        required["TWILIO_AUTH_TOKEN"] = os.getenv("TWILIO_AUTH_TOKEN", "").strip()
    missing = [key for key, value in required.items() if not value]
    if missing:
        return f"Eksik Twilio ayarları: {', '.join(missing)}"
    return None


def _build_workshop_room_name(workshop: Dict[str, Any]) -> str:
    title_part = _slugify(str(workshop.get("title") or "workshop"))
    return f"workshop-{workshop.get('id')}-{title_part}-{int(datetime.now(UTC).timestamp())}"


def _get_current_identity(student: Dict[str, Any]) -> str:
    if not student:
        return "guest"
    student_id = student.get("id")
    name = (student.get("name") or student.get("full_name") or "guest").strip()
    encoded_name = quote(name, safe="")
    if student_id is not None:
        return f"student:{student_id}:{encoded_name}"
    return f"user:{encoded_name}"


def _parse_identity(identity: str) -> Dict[str, Any]:
    raw = (identity or "").strip()
    parsed: Dict[str, Any] = {"identity": raw, "student_id": None, "participant_name": raw}
    if raw.startswith("student:"):
        parts = raw.split(":")
        if len(parts) >= 2 and parts[1].isdigit():
            parsed["student_id"] = int(parts[1])
            if len(parts) >= 3 and parts[2]:
                parsed["participant_name"] = unquote(":".join(parts[2:])).strip()
            else:
                parsed["participant_name"] = f"Student {parts[1]}"
    elif raw.startswith("user:"):
        parsed["participant_name"] = unquote(raw.split("user:", 1)[1]).strip() or raw
    return parsed


def _get_workshop_by_id(workshop_id: int) -> Optional[Dict[str, Any]]:
    if not supabase:
        return None
    last_exc: Optional[Exception] = None
    for _ in range(2):
        try:
            response = (
                supabase.table("workshops")
                .select(_live_workshop_select())
                .eq("id", workshop_id)
                .limit(1)
                .execute()
            )
            rows = getattr(response, "data", []) or []
            return rows[0] if rows else None
        except Exception as exc:
            last_exc = exc
    raise last_exc  # type: ignore[misc]


def _get_workshop_by_room(room_sid: str = "", room_name: str = "") -> Optional[Dict[str, Any]]:
    if not supabase:
        return None
    if room_sid:
        response = (
            supabase.table("workshops")
            .select(_live_workshop_select())
            .eq("live_room_sid", room_sid)
            .limit(1)
            .execute()
        )
        rows = getattr(response, "data", []) or []
        if rows:
            return rows[0]
    if room_name:
        response = (
            supabase.table("workshops")
            .select(_live_workshop_select())
            .eq("live_room_name", room_name)
            .limit(1)
            .execute()
        )
        rows = getattr(response, "data", []) or []
        if rows:
            return rows[0]
    return None


def _update_workshop_live_state(workshop_id: int, updates: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not supabase:
        return None
    response = (
        supabase.table("workshops")
        .update(updates)
        .eq("id", workshop_id)
        .execute()
    )
    rows = getattr(response, "data", []) or []
    return rows[0] if rows else None


def get_twilio_client():
    config_error = _validate_twilio_video_config()
    if config_error:
        raise RuntimeError(config_error)
    account_sid = os.environ["TWILIO_ACCOUNT_SID"]
    api_key = os.environ["TWILIO_API_KEY_SID"]
    api_secret = os.environ["TWILIO_API_KEY_SECRET"]
    client = TwilioClient(api_key, api_secret, account_sid)
    return client, account_sid, api_key, api_secret


def find_or_create_room(room_name):
    client, _, _, _ = get_twilio_client()
    try:
        return client.video.rooms(room_name).fetch()
    except TwilioRestException as e:
        if e.status == 404:
            return client.video.rooms.create(unique_name=room_name, type="group")
        raise

def get_access_token(room_name, identity):
    _, account_sid, api_key, api_secret = get_twilio_client()
    token = AccessToken(account_sid, api_key, api_secret, identity=str(identity), ttl=TWILIO_VIDEO_TOKEN_TTL)
    token.add_grant(VideoGrant(room=room_name))
    jwt_token = token.to_jwt()
    return jwt_token.decode("utf-8") if isinstance(jwt_token, bytes) else jwt_token

def _create_live_room_for_workshop(workshop: Dict[str, Any], host_identity: str):
    client, _, _, _ = get_twilio_client()
    existing_name = (workshop.get("live_room_name") or "").strip()
    live_status = (workshop.get("live_status") or "").strip()
    if existing_name and live_status == "live":
        try:
            room = client.video.rooms(existing_name).fetch()
            if getattr(room, "status", "") != "completed":
                return room
        except TwilioRestException as exc:
            if exc.status != 404:
                raise

    room_name = _build_workshop_room_name(workshop)
    create_kwargs: Dict[str, Any] = {
        "unique_name": room_name,
        "type": "group",
    }
    if TWILIO_VIDEO_STATUS_CALLBACK_URL:
        create_kwargs["status_callback"] = TWILIO_VIDEO_STATUS_CALLBACK_URL
        create_kwargs["status_callback_method"] = "POST"
    if _as_bool(workshop.get("live_recording_enabled"), False):
        create_kwargs["record_participants_on_connect"] = True

    room = client.video.rooms.create(**create_kwargs)
    now_iso = _utc_now_iso()
    _update_workshop_live_state(
        int(workshop["id"]),
        {
            "live_room_name": room_name,
            "live_room_sid": getattr(room, "sid", None),
            "live_status": "live",
            "live_started_at": now_iso,
            "live_ended_at": None,
            "live_host_identity": host_identity,
            "live_last_event": "room-created",
            "live_last_event_at": now_iso,
        },
    )
    return room


def _complete_twilio_room(workshop: Dict[str, Any]) -> None:
    client, _, _, _ = get_twilio_client()
    room_sid = (workshop.get("live_room_sid") or "").strip()
    room_name = (workshop.get("live_room_name") or "").strip()
    if room_sid:
        client.video.rooms(room_sid).update(status="completed")
        return
    if room_name:
        client.video.rooms(room_name).update(status="completed")


def _record_workshop_attendance(
    workshop_id: int,
    room_sid: str,
    room_name: str,
    event: str,
    participant_identity: str,
    participant_sid: str = "",
    participant_status: str = "",
    participant_duration: Optional[int] = None,
    event_timestamp: str = "",
) -> None:
    if not supabase or not participant_identity:
        return

    identity_data = _parse_identity(participant_identity)
    response = (
        supabase.table("workshop_live_attendance")
        .select("id,joined_at")
        .eq("workshop_id", workshop_id)
        .eq("room_sid", room_sid)
        .eq("participant_identity", participant_identity)
        .limit(1)
        .execute()
    )
    rows = getattr(response, "data", []) or []
    timestamp = event_timestamp or _utc_now_iso()
    payload: Dict[str, Any] = {
        "workshop_id": workshop_id,
        "room_sid": room_sid,
        "room_name": room_name,
        "participant_identity": participant_identity,
        "participant_sid": participant_sid,
        "participant_status": participant_status,
        "participant_name": identity_data.get("participant_name"),
        "student_id": identity_data.get("student_id"),
        "last_event": event,
        "updated_at": timestamp,
    }
    if participant_duration is not None:
        payload["duration_seconds"] = participant_duration
    if event == "participant-connected":
        payload["joined_at"] = timestamp
    if event == "participant-disconnected":
        payload["left_at"] = timestamp

    if rows:
        record_id = rows[0].get("id")
        updates = dict(payload)
        if event == "participant-connected" and rows[0].get("joined_at"):
            updates.pop("joined_at", None)
        supabase.table("workshop_live_attendance").update(updates).eq("id", record_id).execute()
        return

    insert_payload = dict(payload)
    if "joined_at" not in insert_payload:
        insert_payload["joined_at"] = timestamp
    insert_payload["created_at"] = timestamp
    supabase.table("workshop_live_attendance").insert(insert_payload).execute()


def _validate_twilio_webhook_request() -> bool:
    if not TWILIO_VALIDATE_WEBHOOK_SIGNATURE:
        return True
    auth_token = os.getenv("TWILIO_AUTH_TOKEN", "").strip()
    signature = request.headers.get("X-Twilio-Signature", "")
    if not auth_token or not signature:
        return False
    validator = RequestValidator(auth_token)
    return validator.validate(request.url, request.form.to_dict(flat=True), signature)


@app.route("/api/workshops/<int:workshop_id>/live", methods=["GET"])
def workshop_live_state(workshop_id: int) -> Any:
    student = get_current_student()
    if not student:
        return jsonify({"error": "Oturum bulunamadı"}), 401
    if not supabase:
        return jsonify({"error": "Supabase yapılandırması eksik."}), 500

    try:
        workshop = _get_workshop_by_id(workshop_id)
    except Exception as exc:
        print("Workshop live lookup failed:", exc)
        workshop = None
    if not workshop:
        return jsonify({"error": "Workshop bulunamadı."}), 404

    room_name = (workshop.get("live_room_name") or "").strip()
    if room_name and (workshop.get("live_status") or "") == "live":
        config_error = _validate_twilio_video_config()
        if not config_error:
            try:
                client, _, _, _ = get_twilio_client()
                room = client.video.rooms(room_name).fetch()
                if getattr(room, "status", "") == "completed":
                    now_iso = _utc_now_iso()
                    workshop = _update_workshop_live_state(
                        workshop_id,
                        {
                            "live_status": "ended",
                            "live_ended_at": now_iso,
                            "live_last_event": "room-ended",
                            "live_last_event_at": now_iso,
                        },
                    ) or workshop
            except TwilioRestException as exc:
                if exc.status == 404:
                    now_iso = _utc_now_iso()
                    workshop = _update_workshop_live_state(
                        workshop_id,
                        {
                            "live_status": "ended",
                            "live_ended_at": now_iso,
                            "live_last_event": "room-ended",
                            "live_last_event_at": now_iso,
                        },
                    ) or workshop
                else:
                    print("Workshop live room verify failed:", exc)

    live_data = _serialize_live_workshop(workshop)
    live_data["can_start"] = student.get("role") in ELEVATED_ROLES
    return jsonify(live_data)


@app.route("/api/workshops/<int:workshop_id>/start-room", methods=["POST"])
def start_workshop_room(workshop_id: int) -> Any:
    student = get_current_student()
    if not student:
        return jsonify({"error": "Oturum bulunamadı"}), 401
    if student.get("role") not in ELEVATED_ROLES:
        return jsonify({"error": "Yetkisiz işlem"}), 403
    if not supabase:
        return jsonify({"error": "Supabase yapılandırması eksik."}), 500

    config_error = _validate_twilio_video_config()
    if config_error:
        return jsonify({"error": config_error}), 500

    try:
        workshop = _get_workshop_by_id(workshop_id)
        if not workshop:
            return jsonify({"error": "Workshop bulunamadı."}), 404

        host_identity = _get_current_identity(student)
        room = _create_live_room_for_workshop(workshop, host_identity)
        room_name = getattr(room, "unique_name", None) or (workshop.get("live_room_name") or "")
        token = get_access_token(room_name, host_identity)
        refreshed = _get_workshop_by_id(workshop_id) or workshop
        return jsonify(
            {
                "room_name": room_name,
                "room_sid": getattr(room, "sid", refreshed.get("live_room_sid")),
                "token": token,
                "identity": host_identity,
                "workshop": _serialize_live_workshop(refreshed),
            }
        )
    except Exception as exc:
        print("Workshop room start failed:", exc)
        return jsonify({"error": "Canlı oda başlatılamadı."}), 500


@app.route("/api/workshops/<int:workshop_id>/join-token", methods=["POST"])
def join_workshop_room(workshop_id: int) -> Any:
    student = get_current_student()
    if not student:
        return jsonify({"error": "Oturum bulunamadı"}), 401
    if not supabase:
        return jsonify({"error": "Supabase yapılandırması eksik."}), 500

    config_error = _validate_twilio_video_config()
    if config_error:
        return jsonify({"error": config_error}), 500

    try:
        workshop = _get_workshop_by_id(workshop_id)
        if not workshop:
            return jsonify({"error": "Workshop bulunamadı."}), 404
        room_name = (workshop.get("live_room_name") or "").strip()
        if not room_name or (workshop.get("live_status") or "") != "live":
            return jsonify({"error": "Workshop canlı değil."}), 409

        client, _, _, _ = get_twilio_client()
        try:
            room = client.video.rooms(room_name).fetch()
        except TwilioRestException as exc:
            if exc.status == 404:
                now_iso = _utc_now_iso()
                _update_workshop_live_state(
                    workshop_id,
                    {
                        "live_status": "ended",
                        "live_ended_at": now_iso,
                        "live_last_event": "room-ended",
                        "live_last_event_at": now_iso,
                    },
                )
                return jsonify({"error": "Canlı oda sona ermiş."}), 409
            raise

        identity = _get_current_identity(student)
        token = get_access_token(room_name, identity)
        return jsonify(
            {
                "room_name": room_name,
                "room_sid": getattr(room, "sid", workshop.get("live_room_sid")),
                "token": token,
                "identity": identity,
                "workshop": _serialize_live_workshop(workshop),
            }
        )
    except Exception as exc:
        print("Workshop join token failed:", exc)
        return jsonify({"error": "Canlı oda için token üretilemedi."}), 500


@app.route("/api/workshops/<int:workshop_id>/end-room", methods=["POST"])
def end_workshop_room(workshop_id: int) -> Any:
    student = get_current_student()
    if not student:
        return jsonify({"error": "Oturum bulunamadı"}), 401
    if student.get("role") not in ELEVATED_ROLES:
        return jsonify({"error": "Yetkisiz işlem"}), 403
    if not supabase:
        return jsonify({"error": "Supabase yapılandırması eksik."}), 500

    config_error = _validate_twilio_video_config()
    if config_error:
        return jsonify({"error": config_error}), 500

    try:
        workshop = _get_workshop_by_id(workshop_id)
        if not workshop:
            return jsonify({"error": "Workshop bulunamadı."}), 404
        if not (workshop.get("live_room_name") or "").strip():
            return jsonify({"error": "Aktif canlı oda bulunamadı."}), 404

        try:
            _complete_twilio_room(workshop)
        except TwilioRestException as exc:
            if exc.status != 404:
                raise

        now_iso = _utc_now_iso()
        refreshed = _update_workshop_live_state(
            workshop_id,
            {
                "live_status": "ended",
                "live_ended_at": now_iso,
                "live_last_event": "room-ended",
                "live_last_event_at": now_iso,
            },
        ) or workshop
        return jsonify({"ok": True, "workshop": _serialize_live_workshop(refreshed)})
    except Exception as exc:
        print("Workshop room end failed:", exc)
        return jsonify({"error": "Canlı oda kapatılamadı."}), 500


@app.route("/webhooks/twilio/video", methods=["POST"])
def twilio_video_webhook() -> Any:
    if not supabase:
        return jsonify({"ok": True}), 200
    if not _validate_twilio_webhook_request():
        return jsonify({"error": "Geçersiz imza."}), 403

    payload = request.form.to_dict(flat=True)
    event = (payload.get("StatusCallbackEvent") or "").strip()
    room_sid = (payload.get("RoomSid") or "").strip()
    room_name = (payload.get("RoomName") or "").strip()
    timestamp = (payload.get("Timestamp") or "").strip() or _utc_now_iso()

    try:
        workshop = _get_workshop_by_room(room_sid=room_sid, room_name=room_name)
    except Exception as exc:
        print("Workshop webhook lookup failed:", exc)
        workshop = None
    if not workshop:
        return jsonify({"ok": True}), 200

    workshop_id = int(workshop["id"])
    updates: Dict[str, Any] = {
        "live_last_event": event,
        "live_last_event_at": timestamp,
    }
    if room_sid:
        updates["live_room_sid"] = room_sid

    if event == "room-created":
        updates["live_status"] = "live"
        updates["live_started_at"] = workshop.get("live_started_at") or timestamp
    elif event == "room-ended":
        updates["live_status"] = "ended"
        updates["live_ended_at"] = timestamp
    elif event == "recording-started":
        updates["live_status"] = "recording"
    elif event in {"participant-connected", "participant-disconnected"}:
        participant_identity = (payload.get("ParticipantIdentity") or "").strip()
        participant_sid = (payload.get("ParticipantSid") or "").strip()
        participant_status = (payload.get("ParticipantStatus") or "").strip()
        duration_raw = (payload.get("ParticipantDuration") or "").strip()
        participant_duration = int(duration_raw) if duration_raw.isdigit() else None
        try:
            _record_workshop_attendance(
                workshop_id=workshop_id,
                room_sid=room_sid or str(workshop.get("live_room_sid") or ""),
                room_name=room_name or str(workshop.get("live_room_name") or ""),
                event=event,
                participant_identity=participant_identity,
                participant_sid=participant_sid,
                participant_status=participant_status,
                participant_duration=participant_duration,
                event_timestamp=timestamp,
            )
        except Exception as exc:
            print("Workshop attendance update failed:", exc)

    try:
        _update_workshop_live_state(workshop_id, updates)
    except Exception as exc:
        print("Workshop live state update failed:", exc)

    return jsonify({"ok": True}), 200

###*

@app.route("/api/books/upload", methods=["POST"])
def api_books_upload() -> Any:
    student = get_current_student()
    if not student:
        return jsonify({"error": "Oturum bulunamadı"}), 401
    if student.get("role") not in ELEVATED_ROLES:
        return jsonify({"error": "Yetkisiz işlem"}), 403
    if not supabase:
        return jsonify({"error": "Supabase yapılandırması eksik."}), 500

    if "book" not in request.files:
        return jsonify({"error": "PDF dosyası bulunamadı"}), 400

    book_file = request.files["book"]
    title = (request.form.get("title") or book_file.filename or "Kitap").strip()
    mimetype = book_file.mimetype or "application/octet-stream"
    if mimetype not in ("application/pdf", "application/octet-stream") and not mimetype.endswith("pdf"):
        return jsonify({"error": "Sadece PDF yükleyebilirsiniz."}), 400

    file_bytes = book_file.read()
    if not file_bytes:
        return jsonify({"error": "Dosya boş görünüyor."}), 400

    storage_key = f"books/{uuid.uuid4().hex}.pdf"
    try:
        supabase.storage.from_(SUPABASE_BOOK_BUCKET).upload(
            path=storage_key,
            file=file_bytes,
            file_options={"content-type": "application/pdf", "upsert": "false"},
        )
        file_url = supabase.storage.from_(SUPABASE_BOOK_BUCKET).get_public_url(storage_key)
    except Exception as exc:
        print("Book upload failed:", exc)
        return jsonify({"error": "PDF yüklenemedi."}), 500

    record = {
        "title": title,
        "url": file_url,
        "created_at": datetime.now(UTC).isoformat(),
    }
    try:
        db_response = supabase.table("books").insert(record).execute()
        inserted = getattr(db_response, "data", []) or []
        if inserted:
            record.update(inserted[0])
    except Exception as exc:
        print("Book DB insert failed:", exc)
    return jsonify(record), 201

# ---------- Photos ----------

@app.route("/api/photos", methods=["GET"])
def api_photos_get() -> Any:
    student = get_current_student()
    if not student:
        return jsonify({"error": "Oturum bulunamadı"}), 401

    photos = fetch_table("photos", {"student_id": student["id"]})
    for p in photos:
        storage_key = p.get("image_url", "")
        p["image_path"] = storage_key
        url = build_image_url(storage_key)
        if url:
            p["image_url"] = url
    return jsonify(photos)


@app.route("/api/photos", methods=["POST"])
def api_photos_post() -> Any:
    student = get_current_student()
    if not student:
        return jsonify({"error": "Oturum bulunamadı"}), 401

    if "photo" not in request.files:
        return jsonify({"error": "Fotoğraf yüklenemedi"}), 400

    photo = request.files["photo"]

    if not supabase:
        return jsonify({"error": "Supabase yapılandırması eksik. Lütfen .env değerlerini girin."}), 500

    filename = photo.filename or ""
    extension = os.path.splitext(filename)[1] or ".jpg"
    mimetype = photo.mimetype or "application/octet-stream"
    if not mimetype.startswith("image/") and extension.lower() not in {".heic", ".heif"}:
        return jsonify({"error": "Lütfen geçerli bir resim dosyası yükleyin."}), 400

    file_bytes = photo.read()
    if not file_bytes:
        return jsonify({"error": "Dosya boş görünüyor."}), 400

    # Reject MP4/QuickTime video payloads even if disguised with an image filename or MIME type.
    if len(file_bytes) >= 12 and file_bytes[4:8] == b"ftyp" and file_bytes[8:12] in {
        b"isom", b"iso2", b"iso5", b"iso6", b"mp41", b"mp42", b"avc1", b"M4V ", b"qt  "
    }:
        return jsonify({"error": "Video dosyası yüklenemez. Lütfen yalnızca fotoğraf yükleyin."}), 400

    file_bytes, mimetype, extension = convert_image_if_needed(file_bytes, mimetype, extension)
    storage_key = f"{student['id']}/{uuid.uuid4().hex}{extension}"

    try:
        # Ensure header values are strings; some http clients choke on bool values.
        supabase.storage.from_(SUPABASE_BUCKET).upload(
            path=storage_key,
            file=file_bytes,
            file_options={"content-type": mimetype, "upsert": "false"},
        )
        image_url = build_image_url(storage_key) or storage_key
    except Exception as exc:
        print("Photo upload failed:", exc)
        return jsonify({"error": f"Yükleme başarısız: {exc}"}), 500

    record = {
        "student_id": student["id"],
        "image_url": storage_key,
        "feedback": None,
        "is_monthly_winner": False,
        "created_at": datetime.now(UTC).isoformat(),
    }

    if supabase:
        try:
            db_response = supabase.table("photos").insert(record).execute()
            if getattr(db_response, "data", None):
                record["id"] = db_response.data[0].get("id", record.get("id"))
        except Exception as exc:
            print("Photo DB insert failed:", exc)
            return jsonify({"error": f"Veritabanı kaydı başarısız: {exc}"}), 500
    else:
        return jsonify({"error": "Supabase bağlantı hatası."})
    response_record = dict(record)
    response_record["image_url"] = image_url
    response_record["image_path"] = storage_key
    return jsonify(response_record), 201


@app.route("/api/photos/feed", methods=["GET"])
def api_photos_feed() -> Any:
    is_guest = bool(session.get("guest"))
    student = get_current_student()
    if not student and not is_guest:
        return jsonify({"error": "Oturum bulunamadı"}), 401

    if not supabase:
        return jsonify([])

    try:
        response = (
            supabase.table("photos")
            .select("id,student_id,image_url,feedback,is_monthly_winner,created_at")
            .order("created_at", desc=True)
            .execute()
        )
        photos = getattr(response, "data", []) or []
    except Exception as exc:
        print("Photo feed fetch failed:", exc)
        return jsonify({"error": "Fotoğraf akışı alınamadı."}), 500

    return jsonify(enrich_photo_posts(photos, student, is_guest))


def enrich_photo_posts(
    photos: List[Dict[str, Any]],
    student: Optional[Dict[str, Any]],
    is_guest: bool,
) -> List[Dict[str, Any]]:
    photo_ids = [p.get("id") for p in photos if p.get("id") is not None]
    reaction_counts: Dict[int, Dict[str, int]] = {}
    my_reactions: Dict[int, str] = {}
    feedback_map: Dict[int, List[Dict[str, Any]]] = {}
    guest_reactions = session.get("guest_photo_reactions") or {}
    if photo_ids:
        try:
            reaction_response = (
                supabase.table("photo_reactions")
                .select("photo_id,student_id,reaction")
                .in_("photo_id", photo_ids)
                .execute()
            )
            reaction_rows = getattr(reaction_response, "data", []) or []
            for row in reaction_rows:
                pid = row.get("photo_id")
                kind = row.get("reaction")
                if pid is None or kind not in ALLOWED_REACTIONS:
                    continue
                reaction_counts.setdefault(pid, {}).setdefault(kind, 0)
                reaction_counts[pid][kind] += 1
                if student and row.get("student_id") == student["id"]:
                    my_reactions[pid] = kind
        except Exception as exc:
            print("Reaction fetch failed:", exc)
        try:
            feedback_response = (
                supabase.table("photo_feedbacks")
                .select(
                    "id,photo_id,student_id,feedback,created_at,parent_id"
                    if feedback_has_parent()
                    else "id,photo_id,student_id,feedback,created_at"
                )
                .in_("photo_id", photo_ids)
                .order("created_at", desc=True)
                .execute()
            )
            feedback_rows = getattr(feedback_response, "data", []) or []
            for row in feedback_rows:
                pid = row.get("photo_id")
                if pid is None:
                    continue
                feedback_map.setdefault(pid, []).append(row)
        except Exception as exc:
            print("Feedback fetch failed:", exc)

    if is_guest and isinstance(guest_reactions, dict):
        for raw_photo_id, reaction in guest_reactions.items():
            try:
                pid = int(raw_photo_id)
            except (TypeError, ValueError):
                continue
            if reaction not in ALLOWED_REACTIONS:
                continue
            reaction_counts.setdefault(pid, {}).setdefault(reaction, 0)
            reaction_counts[pid][reaction] += 1
            my_reactions[pid] = reaction

    try:
        student_ids = {item.get("student_id") for item in photos if item.get("student_id")}
        for f_list in feedback_map.values():
            for f in f_list:
                sid = f.get("student_id")
                if sid is not None:
                    student_ids.add(sid)
        student_ids_list = list(student_ids)
        names: Dict[int, str] = {}
        avatars: Dict[int, str] = {}
        if student_ids_list:
            name_response = (
                supabase.table("shining_brows_student_database")
                .select("id,name,avatar_url")
                .in_("id", student_ids_list)
                .execute()
            )
            for row in getattr(name_response, "data", []) or []:
                sid = row.get("id")
                if sid is not None:
                    names[int(sid)] = row.get("name", "")
                    avatar_key = row.get("avatar_url") or ""
                    avatar_url = build_image_url(avatar_key) or avatar_key
                    if avatar_url:
                        avatars[int(sid)] = avatar_url
        for photo in photos:
            student_id = photo.get("student_id")
            photo["student_name"] = names.get(student_id, "Uzman")
            photo["student_avatar_url"] = avatars.get(student_id, "")
            pid = photo.get("id")
            photo["reactions"] = reaction_counts.get(pid, {})
            photo["my_reaction"] = my_reactions.get(pid)
            photo_feedbacks = feedback_map.get(pid, [])
            for fb in photo_feedbacks:
                fb_student_id = fb.get("student_id")
                fb["student_name"] = names.get(fb_student_id, "Uzman")
            photo["feedbacks"] = photo_feedbacks
            storage_key = photo.get("image_url", "")
            photo["image_path"] = storage_key
            url = build_image_url(storage_key)
            if url:
                photo["image_url"] = url
    except Exception as exc:
        print("Student lookup failed:", exc)

    return photos


_HAS_FEEDBACK_PARENT: Optional[bool] = None


def feedback_has_parent() -> bool:
    """Whether the photo_feedbacks.parent_id migration has been applied.

    Probed once per process, so a fresh deploy can't break plain comments if the
    migration hasn't run yet. Restart the app after applying it to pick up replies.
    """
    global _HAS_FEEDBACK_PARENT
    if _HAS_FEEDBACK_PARENT is None:
        try:
            supabase.table("photo_feedbacks").select("parent_id").limit(1).execute()
            _HAS_FEEDBACK_PARENT = True
        except Exception:
            print("photo_feedbacks.parent_id missing; replies disabled until the migration runs")
            _HAS_FEEDBACK_PARENT = False
    return _HAS_FEEDBACK_PARENT


def _reaction_state(photo_id: int, student_id: Optional[int]) -> Dict[str, Any]:
    """Authoritative reaction counts + my_reaction for one photo, guest session included."""
    counts: Dict[str, int] = {}
    mine: Optional[str] = None
    try:
        response = (
            supabase.table("photo_reactions")
            .select("student_id,reaction")
            .eq("photo_id", photo_id)
            .execute()
        )
        for row in getattr(response, "data", []) or []:
            kind = row.get("reaction")
            if kind not in ALLOWED_REACTIONS:
                continue
            counts[kind] = counts.get(kind, 0) + 1
            if student_id is not None and row.get("student_id") == student_id:
                mine = kind
    except Exception as exc:
        print("Reaction state fetch failed:", exc)

    if student_id is None:
        guest_reactions = session.get("guest_photo_reactions") or {}
        guest_reaction = guest_reactions.get(str(photo_id)) if isinstance(guest_reactions, dict) else None
        if guest_reaction in ALLOWED_REACTIONS:
            counts[guest_reaction] = counts.get(guest_reaction, 0) + 1
            mine = guest_reaction

    return {"reactions": counts, "my_reaction": mine}


@app.route("/api/photos/reaction", methods=["POST"])
def api_photos_reaction() -> Any:
    is_guest = bool(session.get("guest"))
    student = get_current_student()
    if not student and not is_guest:
        return jsonify({"error": "Oturum bulunamadı"}), 401
    if not supabase:
        return jsonify({"error": "Supabase yapılandırması eksik."}), 500

    payload = request.get_json() or {}
    photo_id = payload.get("photo_id")
    reaction = (payload.get("reaction") or "").strip()

    if not photo_id or reaction not in ALLOWED_REACTIONS:
        return jsonify({"error": "Geçersiz istek."}), 400

    if is_guest:
        guest_reactions = session.get("guest_photo_reactions") or {}
        guest_reactions[str(photo_id)] = reaction
        session["guest_photo_reactions"] = guest_reactions
        session.modified = True
        return jsonify({"ok": True, "guest": True, **_reaction_state(int(photo_id), None)})

    try:
        existing = (
            supabase.table("photo_reactions")
            .select("id")
            .eq("photo_id", photo_id)
            .eq("student_id", student["id"])
            .execute()
        )
        has_reaction = bool(getattr(existing, "data", []) or [])
        record = {
            "photo_id": photo_id,
            "student_id": student["id"],
            "reaction": reaction,
            "created_at": datetime.now(UTC).isoformat(),
        }
        if has_reaction:
            supabase.table("photo_reactions").update(record).eq("photo_id", photo_id).eq("student_id", student["id"]).execute()
        else:
            supabase.table("photo_reactions").insert(record).execute()
    except Exception as exc:
        print("Reaction save failed:", exc)
        return jsonify({"error": "Reaksiyon kaydedilemedi."}), 500

    return jsonify({"ok": True, **_reaction_state(int(photo_id), student["id"])})


@app.route("/api/photos/<int:photo_id>", methods=["DELETE"])
def api_photos_delete(photo_id: int) -> Any:
    student = get_current_student()
    if not student:
        return jsonify({"error": "Oturum bulunamadı"}), 401
    if not supabase:
        return jsonify({"error": "Supabase yapılandırması eksik."}), 500

    try:
        response = supabase.table("photos").select("id,student_id,image_url").eq("id", photo_id).execute()
        rows = getattr(response, "data", []) or []
        if not rows:
            return jsonify({"error": "Fotoğraf bulunamadı."}), 404
        photo = rows[0]
    except Exception as exc:
        print("Photo lookup failed:", exc)
        return jsonify({"error": "Fotoğraf bulunamadı."}), 404

    is_owner = photo.get("student_id") == student.get("id")
    can_delete = is_owner or student.get("role") in ELEVATED_ROLES
    if not can_delete:
        return jsonify({"error": "Yetkisiz işlem"}), 403

    storage_key = extract_storage_key(photo.get("image_url", ""))
    if storage_key:
        try:
            supabase.storage.from_(SUPABASE_BUCKET).remove([storage_key])
        except Exception as exc:
            print("Storage delete failed:", exc)

    try:
        supabase.table("photo_reactions").delete().eq("photo_id", photo_id).execute()
        supabase.table("photo_feedbacks").delete().eq("photo_id", photo_id).execute()
        supabase.table("photos").delete().eq("id", photo_id).execute()
    except Exception as exc:
        print("Photo delete failed:", exc)
        return jsonify({"error": "Fotoğraf silinemedi."}), 500

    return jsonify({"ok": True})


@app.route("/api/photos/feedback", methods=["POST"])
def api_photos_feedback() -> Any:
    student = get_current_student()
    if not student:
        return jsonify({"error": "Oturum bulunamadı"}), 401
    if student.get("role") == "guest":
        return jsonify({"error": "Misafir hesaplar yorum bırakamaz."}), 403
    if student.get("role") not in {"student", *ELEVATED_ROLES}:
        return jsonify({"error": "Yetkisiz işlem"}), 403
    if not supabase:
        return jsonify({"error": "Supabase yapılandırması eksik."}), 500

    payload = request.get_json() or {}
    photo_id = payload.get("photo_id")
    feedback = (payload.get("feedback") or "").strip()
    parent_id = payload.get("parent_id")

    if not photo_id or not feedback:
        return jsonify({"error": "Geçersiz istek."}), 400

    if parent_id and not feedback_has_parent():
        return jsonify({"error": "Yanıtlar için veritabanı güncellemesi bekleniyor."}), 400

    if parent_id:
        # One nesting level only: a reply's parent must itself be top level.
        try:
            parent_response = (
                supabase.table("photo_feedbacks")
                .select("id,photo_id,parent_id")
                .eq("id", parent_id)
                .limit(1)
                .execute()
            )
            parent_rows = getattr(parent_response, "data", []) or []
        except Exception as exc:
            print("Parent feedback lookup failed:", exc)
            return jsonify({"error": "Yanıt kaydedilemedi."}), 500
        if not parent_rows:
            return jsonify({"error": "Yanıtlanacak yorum bulunamadı."}), 400
        parent = parent_rows[0]
        if str(parent.get("photo_id")) != str(photo_id) or parent.get("parent_id"):
            return jsonify({"error": "Geçersiz yanıt."}), 400
    else:
        parent_id = None

    record = {
        "photo_id": photo_id,
        "student_id": student["id"],
        "feedback": feedback,
        "created_at": datetime.now(UTC).isoformat(),
    }
    if feedback_has_parent():
        record["parent_id"] = parent_id

    try:
        response = supabase.table("photo_feedbacks").insert(record).execute()
        rows = getattr(response, "data", []) or []
    except Exception as exc:
        print("Feedback save failed:", exc)
        return jsonify({"error": "Feedback kaydedilemedi."}), 500

    comment = dict(rows[0]) if rows else {
        "photo_id": photo_id,
        "student_id": student["id"],
        "feedback": feedback,
        "parent_id": parent_id,
        "created_at": datetime.now(UTC).isoformat(),
    }
    comment["student_name"] = student.get("name") or "Uzman"
    return jsonify({"ok": True, "comment": comment})


@app.route("/api/photos/monthly_winner", methods=["POST"])
def api_photos_monthly_winner() -> Any:
    student = get_current_student()
    if not student:
        return jsonify({"error": "Oturum bulunamadı"}), 401
    if student.get("role") != "admin":
        return jsonify({"error": "Yetkisiz işlem"}), 403
    if not supabase:
        return jsonify({"error": "Supabase yapılandırması eksik."}), 500

    payload = request.get_json() or {}
    photo_id = payload.get("photo_id")
    if not photo_id:
        return jsonify({"error": "Geçersiz istek."}), 400

    try:
        supabase.table("photos").update({"is_monthly_winner": False}).eq("is_monthly_winner", True).execute()
        supabase.table("photos").update({"is_monthly_winner": True}).eq("id", photo_id).execute()
    except Exception as exc:
        print("Monthly winner update failed:", exc)
        return jsonify({"error": "Aylık kazanan seçilemedi."}), 500

    return jsonify({"ok": True})

@app.route("/api/quick-tips", methods=["POST", "GET"])
def quick_tips() -> Any:
    if not supabase:
        return jsonify([]), 200

    try:
        if request.method == "POST":
            payload = request.get_json() or {}
            tip = (payload.get("tip") or "").strip()
            if not tip:
                return jsonify({"error": "Problem ve çözüm giriniz."}), 400
            record = {
                "tip": tip,
                "created_at": datetime.now(UTC).isoformat(),
            }
            response = supabase.table("quick_tips").insert(record).execute()
            inserted = getattr(response, "data", []) or []
            return jsonify(inserted[0] if inserted else record), 201

        response = (
            supabase.table("quick_tips")
            .select("id,tip,created_at")
            .order("created_at", desc=True)
            .execute()
        )
        tips = getattr(response, "data", []) or []
        return jsonify(tips), 200
    except Exception as exc:
        print("Quick tips fetch failed:", exc)
        return jsonify([]), 200
    

@app.route("/api/rules", methods=["POST", "GET"])
def rules():
    if not supabase:
        return jsonify([]), 200
    
    try:
        if request.method == "POST":
            payload = request.get_json() or {}
            title = (payload.get("title") or "").strip()
            description = (payload.get("description") or "").strip()
            if not title or not description:
                return jsonify({"error": "Kurallar kısmı bulunamadı."}), 400
            record = {
                "title": title,
                "description": description
            }
            response = supabase.table("rules").insert(record).execute()
            inserted = getattr(response, "data", []) or []
            return jsonify(inserted[0 if inserted else record]), 201
        response = (
            supabase.table("rules")
            .select("id,title,description")
            .execute()
        )
        rules = getattr(response, "data", []) or []
        return jsonify(rules), 200
    except Exception as e:
        print("Failed to fetch ", e)
        return jsonify([]), 500


@app.route("/api/banners", methods=["GET", "POST"])
def api_banners() -> Any:
    if not supabase:
        return jsonify([]), 200

    try:
        if request.method == "POST":
            student = get_current_student()
            if not student:
                return jsonify({"error": "Oturum bulunamadı"}), 401
            if student.get("role") not in ELEVATED_ROLES:
                return jsonify({"error": "Yetkisiz işlem"}), 403
            payload = request.get_json() if request.is_json else request.form
            title = (payload.get("title") or "").strip()
            subtitle = (payload.get("subtitle") or "").strip()
            badge = (payload.get("badge") or "").strip()
            action_route = (payload.get("action_route") or "").strip()
            pure_image = _as_bool(payload.get("pure_image"), False)
            is_active = _as_bool(payload.get("is_active"), True)
            audience = (payload.get("audience") or "all").strip().lower()
            if audience not in {"all", "experts", "guests"}:
                audience = "all"
            try:
                display_order = int(payload.get("display_order") or 0)
            except (TypeError, ValueError):
                display_order = 0

            image_key = (payload.get("image_url") or "").strip()
            image = request.files.get("image")
            if image:
                filename = image.filename or ""
                extension = os.path.splitext(filename)[1] or ".jpg"
                mimetype = image.mimetype or "application/octet-stream"
                if not mimetype.startswith("image/") and extension.lower() not in {".heic", ".heif"}:
                    return jsonify({"error": "Lütfen geçerli bir resim dosyası yükleyin."}), 400
                file_bytes = image.read()
                if not file_bytes:
                    return jsonify({"error": "Dosya boş görünüyor."}), 400
                file_bytes, mimetype, extension = convert_image_if_needed(file_bytes, mimetype, extension)
                image_key = f"banners/{uuid.uuid4().hex}{extension}"
                try:
                    supabase.storage.from_(SUPABASE_BUCKET).upload(
                        path=image_key,
                        file=file_bytes,
                        file_options={"content-type": mimetype, "upsert": "false"},
                    )
                except Exception as exc:
                    print("Banner image upload failed:", exc)
                    return jsonify({"error": "Banner görseli yüklenemedi."}), 500

            if not image_key:
                return jsonify({"error": "Banner görseli gerekli."}), 400

            record = {
                "title": title,
                "subtitle": subtitle,
                "badge": badge,
                "image_url": image_key,
                "action_route": action_route,
                "pure_image": pure_image,
                "audience": audience,
                "display_order": display_order,
                "is_active": is_active,
            }
            response = supabase.table("banners").insert(record).execute()
            inserted = getattr(response, "data", []) or []
            row = dict(inserted[0] if inserted else record)
            if row.get("image_url"):
                row["image_path"] = row["image_url"]
                row["image_url"] = build_image_url(row["image_url"]) or row["image_url"]
            return jsonify(row), 201

        viewer = get_current_student()
        is_elevated = bool(viewer and viewer.get("role") in ELEVATED_ROLES)
        include_all = is_elevated and request.args.get("all") == "1"
        is_guest = not viewer or viewer.get("role") == "guest"

        query = (
            supabase.table("banners")
            .select("*")
            .order("display_order", desc=False)
            .order("id", desc=False)
        )
        if not include_all:
            query = query.eq("is_active", True)
        response = query.execute()
        rows = getattr(response, "data", []) or []
        results = []
        for item in rows:
            if (item.get("image_url") or "").endswith(anniversary.BANNER):
                if not anniversary.active() or (not include_all and not viewer_can_see_prices(viewer)):
                    continue
            aud = (item.get("audience") or "all").strip().lower()
            if not include_all:
                if is_guest and aud == "experts":
                    continue
                if not is_guest and aud == "guests":
                    continue
            row = dict(item)
            storage_key = row.get("image_url") or ""
            if storage_key:
                row["image_path"] = storage_key
                row["image_url"] = build_image_url(storage_key) or storage_key
            results.append(row)
        return jsonify(results), 200
    except Exception as exc:
        print("Failed to handle banners:", exc)
        return jsonify([]), 500


@app.route("/api/banners/<int:banner_id>", methods=["PUT", "DELETE"])
def api_banner_update_delete(banner_id: int) -> Any:
    student = get_current_student()
    if not student:
        return jsonify({"error": "Oturum bulunamadı"}), 401
    if student.get("role") not in ELEVATED_ROLES:
        return jsonify({"error": "Yetkisiz işlem"}), 403
    if not supabase:
        return jsonify({"error": "Supabase yapılandırması eksik."}), 500

    existing_resp = supabase.table("banners").select("*").eq("id", banner_id).limit(1).execute()
    existing_rows = getattr(existing_resp, "data", []) or []
    if not existing_rows:
        return jsonify({"error": "Banner bulunamadı."}), 404
    existing = existing_rows[0]

    if request.method == "DELETE":
        try:
            supabase.table("banners").delete().eq("id", banner_id).execute()
            old_key = extract_storage_key_for_bucket(existing.get("image_url") or "", SUPABASE_BUCKET)
            if old_key and old_key.startswith("banners/"):
                try:
                    supabase.storage.from_(SUPABASE_BUCKET).remove([old_key])
                except Exception as exc:
                    print("Banner image delete failed:", exc)
            return jsonify({"ok": True})
        except Exception as exc:
            print("Banner delete failed:", exc)
            return jsonify({"error": "Banner silinemedi."}), 500

    payload = request.get_json() if request.is_json else request.form
    updates: Dict[str, Any] = {}
    for field in ("title", "subtitle", "badge", "action_route"):
        if field in payload:
            updates[field] = (payload.get(field) or "").strip()
    if "pure_image" in payload:
        updates["pure_image"] = _as_bool(payload.get("pure_image"), False)
    if "is_active" in payload:
        updates["is_active"] = _as_bool(payload.get("is_active"), True)
    if "audience" in payload:
        aud = (payload.get("audience") or "all").strip().lower()
        if aud in {"all", "experts", "guests"}:
            updates["audience"] = aud
    if "display_order" in payload:
        try:
            updates["display_order"] = int(payload.get("display_order") or 0)
        except (TypeError, ValueError):
            pass

    image = request.files.get("image")
    if image:
        filename = image.filename or ""
        extension = os.path.splitext(filename)[1] or ".jpg"
        mimetype = image.mimetype or "application/octet-stream"
        if not mimetype.startswith("image/") and extension.lower() not in {".heic", ".heif"}:
            return jsonify({"error": "Lütfen geçerli bir resim dosyası yükleyin."}), 400
        file_bytes = image.read()
        if not file_bytes:
            return jsonify({"error": "Dosya boş görünüyor."}), 400
        file_bytes, mimetype, extension = convert_image_if_needed(file_bytes, mimetype, extension)
        new_key = f"banners/{uuid.uuid4().hex}{extension}"
        try:
            supabase.storage.from_(SUPABASE_BUCKET).upload(
                path=new_key,
                file=file_bytes,
                file_options={"content-type": mimetype, "upsert": "false"},
            )
            updates["image_url"] = new_key
            old_key = extract_storage_key_for_bucket(existing.get("image_url") or "", SUPABASE_BUCKET)
            if old_key and old_key.startswith("banners/") and old_key != new_key:
                try:
                    supabase.storage.from_(SUPABASE_BUCKET).remove([old_key])
                except Exception:
                    pass
        except Exception as exc:
            print("Banner image update failed:", exc)
            return jsonify({"error": "Banner görseli yüklenemedi."}), 500

    try:
        response = supabase.table("banners").update(updates).eq("id", banner_id).execute()
        updated = getattr(response, "data", []) or []
        row = dict(updated[0] if updated else {**existing, **updates})
        if row.get("image_url"):
            row["image_path"] = row["image_url"]
            row["image_url"] = build_image_url(row["image_url"]) or row["image_url"]
        return jsonify(row)
    except Exception as exc:
        print("Banner update failed:", exc)
        return jsonify({"error": "Banner güncellenemedi."}), 500


@app.route("/api/campaigns", methods=["POST", "GET"])
def campaigns() -> Any:
    if not supabase:
        return jsonify([]), 200

    try:
        if request.method == "POST":
            student = get_current_student()
            if not student:
                return jsonify({"error": "Oturum bulunamadı"}), 401
            if student.get("role") not in ELEVATED_ROLES:
                return jsonify({"error": "Yetkisiz işlem"}), 403
            payload = request.get_json() if request.is_json else request.form
            name = (payload.get("name") or payload.get("title") or "").strip()
            description = (payload.get("description") or "").strip()
            starts_at = (payload.get("starts_at") or payload.get("valid_from") or "").strip()
            ends_at = (payload.get("ends_at") or payload.get("valid_to") or "").strip()
            if not name or not description or not starts_at or not ends_at:
                return jsonify({"error": "Kampanya bilgileri eksik."}), 400

            image_key = (payload.get("image_url") or "").strip()
            image = request.files.get("image")
            if image:
                filename = image.filename or ""
                extension = os.path.splitext(filename)[1] or ".jpg"
                mimetype = image.mimetype or "application/octet-stream"
                if not mimetype.startswith("image/") and extension.lower() not in {".heic", ".heif"}:
                    return jsonify({"error": "Lütfen geçerli bir resim dosyası yükleyin."}), 400
                file_bytes = image.read()
                if not file_bytes:
                    return jsonify({"error": "Dosya boş görünüyor."}), 400
                file_bytes, mimetype, extension = convert_image_if_needed(file_bytes, mimetype, extension)
                image_key = f"campaigns/{uuid.uuid4().hex}{extension}"
                try:
                    supabase.storage.from_(SUPABASE_BUCKET).upload(
                        path=image_key,
                        file=file_bytes,
                        file_options={"content-type": mimetype, "upsert": "false"},
                    )
                except Exception as exc:
                    print("Campaign image upload failed:", exc)
                    return jsonify({"error": "Kampanya görseli yüklenemedi."}), 500

            record: Dict[str, Any] = {
                "name": name,
                "description": description,
                "starts_at": starts_at,
                "ends_at": ends_at,
            }
            if image_key:
                record["image_url"] = image_key
            try:
                response = supabase.table("campaigns").insert(record).execute()
            except Exception as exc:
                if "image_url" in record and "image_url" in str(exc):
                    record.pop("image_url", None)
                    response = supabase.table("campaigns").insert(record).execute()
                else:
                    raise
            inserted = getattr(response, "data", []) or []
            row = dict(inserted[0] if inserted else record)
            if row.get("image_url"):
                row["image_path"] = row["image_url"]
                row["image_url"] = build_image_url(row["image_url"]) or row["image_url"]
            return jsonify(row), 201

        response = (
            supabase.table("campaigns")
            .select("*")
            .order("starts_at", desc=False)
            .execute()
        )
        rows = getattr(response, "data", []) or []
        formatted = []
        for item in rows:
            entry = dict(item)
            if entry.get("image_url"):
                entry["image_path"] = entry["image_url"]
                entry["image_url"] = build_image_url(entry["image_url"]) or entry["image_url"]
            formatted.append(entry)
        return jsonify(formatted), 200
    except Exception as e:
        print("Failed to fetch campaigns", e)
        return jsonify([]), 500


@app.route("/api/campaigns/<int:campaign_id>", methods=["PUT", "DELETE"])
def campaigns_update_delete(campaign_id: int) -> Any:
    student = get_current_student()
    if not student:
        return jsonify({"error": "Oturum bulunamadı"}), 401
    if student.get("role") not in ELEVATED_ROLES:
        return jsonify({"error": "Yetkisiz işlem"}), 403
    if not supabase:
        return jsonify({"error": "Supabase yapılandırması eksik."}), 500

    if request.method == "PUT":
        payload = request.get_json() if request.is_json else request.form
        name = (payload.get("name") or payload.get("title") or "").strip()
        description = (payload.get("description") or "").strip()
        starts_at = (payload.get("starts_at") or payload.get("valid_from") or "").strip()
        ends_at = (payload.get("ends_at") or payload.get("valid_to") or "").strip()
        if not name or not description or not starts_at or not ends_at:
            return jsonify({"error": "Kampanya bilgileri eksik."}), 400
        updates: Dict[str, Any] = {
            "name": name,
            "description": description,
            "starts_at": starts_at,
            "ends_at": ends_at,
        }
        image = request.files.get("image")
        if image:
            filename = image.filename or ""
            extension = os.path.splitext(filename)[1] or ".jpg"
            mimetype = image.mimetype or "application/octet-stream"
            if not mimetype.startswith("image/") and extension.lower() not in {".heic", ".heif"}:
                return jsonify({"error": "Lütfen geçerli bir resim dosyası yükleyin."}), 400
            file_bytes = image.read()
            if not file_bytes:
                return jsonify({"error": "Dosya boş görünüyor."}), 400
            file_bytes, mimetype, extension = convert_image_if_needed(file_bytes, mimetype, extension)
            image_key = f"campaigns/{uuid.uuid4().hex}{extension}"
            try:
                supabase.storage.from_(SUPABASE_BUCKET).upload(
                    path=image_key,
                    file=file_bytes,
                    file_options={"content-type": mimetype, "upsert": "false"},
                )
            except Exception as exc:
                print("Campaign image upload failed:", exc)
                return jsonify({"error": "Kampanya görseli yüklenemedi."}), 500
            updates["image_url"] = image_key
        try:
            try:
                response = (
                    supabase.table("campaigns")
                    .update(updates)
                    .eq("id", campaign_id)
                    .execute()
                )
            except Exception as exc:
                if "image_url" in updates and "image_url" in str(exc):
                    updates.pop("image_url", None)
                    response = (
                        supabase.table("campaigns")
                        .update(updates)
                        .eq("id", campaign_id)
                        .execute()
                    )
                else:
                    raise
            updated = getattr(response, "data", []) or []
            if not updated:
                return jsonify({"error": "Kampanya bulunamadı."}), 404
            row = dict(updated[0])
            if row.get("image_url"):
                row["image_path"] = row["image_url"]
                row["image_url"] = build_image_url(row["image_url"]) or row["image_url"]
            return jsonify(row)
        except Exception as exc:
            print("Campaign update failed:", exc)
            return jsonify({"error": "Kampanya güncellenemedi."}), 500

    try:
        response = supabase.table("campaigns").delete().eq("id", campaign_id).execute()
        deleted = getattr(response, "data", []) or []
        if not deleted:
            return jsonify({"error": "Kampanya bulunamadı."}), 404
    except Exception as exc:
        print("Campaign delete failed:", exc)
        return jsonify({"error": "Kampanya silinemedi."}), 500

    return jsonify({"ok": True})


@app.route("/api/workshops", methods=["POST", "GET"])
def workshops():
    if not supabase:
        return jsonify([]), 200
    
    try:
        if request.method == "POST":
            student = get_current_student()
            if not student:
                return jsonify({"error": "Oturum bulunamadı"}), 401
            if student.get("role") not in ELEVATED_ROLES:
                return jsonify({"error": "Yetkisiz işlem"}), 403
            payload = request.get_json() if request.is_json else request.form
            workshop = (payload.get("title") or payload.get("workshop") or "").strip()
            instructor = (payload.get("instructor") or "").strip()
            location = (payload.get("location") or "").strip()
            date = (payload.get("date") or "").strip()
            live_recording_enabled = _as_bool(payload.get("live_recording_enabled"), False)
            if not workshop or not instructor:
                return jsonify({"error": "Workshop bilgileri eksik."}), 400
            image_key = None
            image = request.files.get("image")
            if image:
                filename = image.filename or ""
                extension = os.path.splitext(filename)[1] or ".jpg"
                mimetype = image.mimetype or "application/octet-stream"
                if not mimetype.startswith("image/") and extension.lower() not in {".heic", ".heif"}:
                    return jsonify({"error": "Lütfen geçerli bir resim dosyası yükleyin."}), 400
                file_bytes = image.read()
                if not file_bytes:
                    return jsonify({"error": "Dosya boş görünüyor."}), 400
                file_bytes, mimetype, extension = convert_image_if_needed(file_bytes, mimetype, extension)
                image_key = f"workshops/{uuid.uuid4().hex}{extension}"
                try:
                    supabase.storage.from_(SUPABASE_BUCKET).upload(
                        path=image_key,
                        file=file_bytes,
                        file_options={"content-type": mimetype, "upsert": "false"},
                    )
                except Exception as exc:
                    print("Workshop image upload failed:", exc)
                    return jsonify({"error": "Workshop görseli yüklenemedi."}), 500
            record = {
                "title": workshop,
                "instructor": instructor,
                "location": location,
                "date": date,
                "live_recording_enabled": live_recording_enabled,
            }
            if image_key:
                record["image_url"] = image_key
            response = supabase.table("workshops").insert(record).execute()
            inserted = getattr(response, "data", []) or []
            return jsonify(inserted[0] if inserted else record), 201
        response = (
            supabase.table("workshops")
            .select("*")
            .order("date", desc=False)
            .execute()
        )
        workshops = getattr(response, "data", []) or []
        for workshop in workshops:
            storage_key = workshop.get("image_url", "")
            if storage_key:
                workshop["image_path"] = storage_key
                image_url = build_image_url(storage_key)
                if image_url:
                    workshop["image_url"] = image_url
        return jsonify(workshops), 200
    except Exception as e:
        print("Failed to fetch ", e)
        return jsonify([]), 500


@app.route("/api/workshops/<int:workshop_id>", methods=["PUT", "DELETE"])
def workshops_update_delete(workshop_id: int) -> Any:
    student = get_current_student()
    if not student:
        return jsonify({"error": "Oturum bulunamadı"}), 401
    if student.get("role") not in ELEVATED_ROLES:
        return jsonify({"error": "Yetkisiz işlem"}), 403
    if not supabase:
        return jsonify({"error": "Supabase yapılandırması eksik."}), 500

    if request.method == "PUT":
        payload = request.get_json() if request.is_json else request.form
        workshop = (payload.get("title") or payload.get("workshop") or "").strip()
        instructor = (payload.get("instructor") or "").strip()
        location = (payload.get("location") or "").strip()
        date = (payload.get("date") or "").strip()
        if not workshop or not instructor:
            return jsonify({"error": "Workshop bilgileri eksik."}), 400

        try:
            response = (
                supabase.table("workshops")
                .select("id,image_url,live_recording_enabled")
                .eq("id", workshop_id)
                .execute()
            )
            rows = getattr(response, "data", []) or []
            if not rows:
                return jsonify({"error": "Workshop bulunamadı."}), 404
            existing = rows[0]
        except Exception as exc:
            print("Workshop lookup failed:", exc)
            return jsonify({"error": "Workshop bulunamadı."}), 404

        live_recording_enabled = (
            _as_bool(payload.get("live_recording_enabled"), False)
            if "live_recording_enabled" in payload
            else _as_bool(existing.get("live_recording_enabled"), False)
        )
        updates = {
            "title": workshop,
            "instructor": instructor,
            "location": location,
            "date": date,
            "live_recording_enabled": live_recording_enabled,
        }

        image = request.files.get("image")
        if image:
            filename = image.filename or ""
            extension = os.path.splitext(filename)[1] or ".jpg"
            mimetype = image.mimetype or "application/octet-stream"
            if not mimetype.startswith("image/") and extension.lower() not in {".heic", ".heif"}:
                return jsonify({"error": "Lütfen geçerli bir resim dosyası yükleyin."}), 400
            file_bytes = image.read()
            if not file_bytes:
                return jsonify({"error": "Dosya boş görünüyor."}), 400
            file_bytes, mimetype, extension = convert_image_if_needed(file_bytes, mimetype, extension)
            image_key = f"workshops/{uuid.uuid4().hex}{extension}"
            try:
                supabase.storage.from_(SUPABASE_BUCKET).upload(
                    path=image_key,
                    file=file_bytes,
                    file_options={"content-type": mimetype, "upsert": "false"},
                )
            except Exception as exc:
                print("Workshop image upload failed:", exc)
                return jsonify({"error": "Workshop görseli yüklenemedi."}), 500

            old_key = extract_storage_key(existing.get("image_url", ""))
            if old_key:
                try:
                    supabase.storage.from_(SUPABASE_BUCKET).remove([old_key])
                except Exception as exc:
                    print("Workshop image delete failed:", exc)
            updates["image_url"] = image_key

        try:
            response = (
                supabase.table("workshops")
                .update(updates)
                .eq("id", workshop_id)
                .execute()
            )
            updated = getattr(response, "data", []) or []
            if not updated:
                return jsonify({"error": "Workshop bulunamadı."}), 404
            return jsonify(updated[0])
        except Exception as exc:
            print("Workshop update failed:", exc)
            return jsonify({"error": "Workshop güncellenemedi."}), 500

    try:
        response = supabase.table("workshops").select("id,image_url").eq("id", workshop_id).execute()
        rows = getattr(response, "data", []) or []
        if not rows:
            return jsonify({"error": "Workshop bulunamadı."}), 404
        workshop = rows[0]
    except Exception as exc:
        print("Workshop lookup failed:", exc)
        return jsonify({"error": "Workshop bulunamadı."}), 404

    storage_key = extract_storage_key(workshop.get("image_url", ""))
    if storage_key:
        try:
            supabase.storage.from_(SUPABASE_BUCKET).remove([storage_key])
        except Exception as exc:
            print("Workshop image delete failed:", exc)

    try:
        response = supabase.table("workshops").delete().eq("id", workshop_id).execute()
        deleted = getattr(response, "data", []) or []
        if not deleted:
            return jsonify({"error": "Workshop bulunamadı."}), 404
    except Exception as exc:
        print("Workshop delete failed:", exc)
        return jsonify({"error": "Workshop silinemedi."}), 500

    return jsonify({"ok": True})


@app.route("/api/workshops/signup", methods=["POST"])
def workshops_signup() -> Any:
    payload = request.get_json() or {}
    name = (payload.get("name") or "").strip()
    phone = (payload.get("phone") or "").strip()
    title = (payload.get("title") or "").strip()
    date = (payload.get("date") or "").strip()
    location = (payload.get("location") or "").strip()
    if not name or not phone or not title:
        return jsonify({"error": "Eksik bilgi."}), 400
    if TwilioClient is None:
        return jsonify({"error": "SMS servisi yapılandırılmadı."}), 500
    if not supabase:
        return jsonify({"error": "Supabase yapılandırması eksik."}), 500

    account_sid = os.getenv("TWILIO_ACCOUNT_SID", "")
    auth_token = os.getenv("TWILIO_AUTH_TOKEN", "")
    from_number = os.getenv("TWILIO_WHATSAPP_NUMBER", "")
    sms_number = os.getenv("TWILIO_SMS_NUMBER", "")
    if not account_sid or not auth_token or (not from_number and not sms_number):
        return jsonify({"error": "SMS servis bilgileri eksik."}), 500

    def normalize_whatsapp(number: str) -> str:
        number = (number or "").strip()
        if not number:
            return ""
        return number if number.startswith("whatsapp:") else f"whatsapp:{number}"

    def strip_whatsapp(number: str) -> str:
        number = (number or "").strip()
        if number.startswith("whatsapp:"):
            return number.split("whatsapp:", 1)[1]
        return number

    def normalize_workshop_date(raw_date: str) -> str:
        raw_date = (raw_date or "").strip()
        if not raw_date:
            return ""
        if "." in raw_date:
            parts = raw_date.split(".")
            if len(parts) == 3:
                day, month, year = [p.zfill(2) for p in parts]
                if len(year) == 4:
                    return f"{year}-{month}-{day}"
        return raw_date

    normalized_date = normalize_workshop_date(date)

    body = (
        "Workshop başvurusu alındı.\n"
        f"İsim: {name}\n"
        f"Telefon: {phone}\n"
        f"Workshop: {title}\n"
        f"Tarih: {date}\n"
        f"Konum: {location}"
    )
    try:
        supabase.table("workshop_signups").insert(
            {
                "name": name,
                "phone": phone,
                "title": title,
                "date": normalized_date,
                "location": location,
                "created_at": datetime.now(UTC).isoformat(),
            }
        ).execute()
    except Exception as exc:
        print("Workshop signup insert failed:", exc)
        return jsonify({"error": "Başvuru kaydedilemedi."}), 500

    try:
        client = TwilioClient(account_sid, auth_token)
        admin_numbers = ["whatsapp:+905465330367", "whatsapp:+905544610207"]
        send_errors = []
        whatsapp_from = normalize_whatsapp(from_number)
        if whatsapp_from:
            try:
                for admin in admin_numbers:
                    client.messages.create(
                        from_=whatsapp_from,
                        to=normalize_whatsapp(admin),
                        body=body,
                    )
            except Exception as exc:
                send_errors.append(f"whatsapp: {exc}")
        if sms_number:
            try:
                for admin in admin_numbers:
                    client.messages.create(
                        from_=sms_number,
                        to=strip_whatsapp(admin),
                        body=body,
                    )
            except Exception as exc:
                send_errors.append(f"sms: {exc}")
        if send_errors:
            print("Workshop signup SMS failed:", "; ".join(send_errors))
            return jsonify({"error": "Başvuru gönderilemedi."}), 500
        return jsonify({"ok": True})
    except Exception as exc:
        print("Workshop signup SMS failed:", exc)
        return jsonify({"error": "Başvuru gönderilemedi."}), 500


@app.route("/api/account/password", methods=["POST"])
def update_password() -> Any:
    student = get_current_student()
    if not student:
        return jsonify({"error": "Oturum bulunamadı"}), 401
    if not supabase:
        return jsonify({"error": "Supabase yapılandırması eksik."}), 500

    payload = request.get_json() or {}
    password = (payload.get("password") or "").strip()
    if len(password) < 6:
        return jsonify({"error": "Şifre en az 6 karakter olmalı."}), 400

    try:
        hashed = generate_password_hash(password)
        supabase.table("shining_brows_student_database").update({"password": hashed}).eq("id", student["id"]).execute()
        return jsonify({"ok": True})
    except Exception as exc:
        print("Password update failed:", exc)
        return jsonify({"error": "Şifre kaydedilemedi."}), 500


@app.route("/api/account/profile", methods=["POST"])
def update_profile() -> Any:
    student = get_current_student()
    if not student:
        return jsonify({"error": "Oturum bulunamadı"}), 401
    if not supabase:
        return jsonify({"error": "Supabase yapılandırması eksik."}), 500

    payload = request.get_json() or {}
    expert_status = (payload.get("expert_status") or "").strip().lower()
    phone = payload.get("phone")

    updates: Dict[str, Any] = {}
    if expert_status:
        # Public profile ranks are managed through the existing admin route.
        if student.get("role") != "admin":
            return jsonify({"error": "Yetkisiz işlem."}), 403
        if expert_status not in ALLOWED_EXPERT_STATUSES:
            return jsonify({"error": "Geçersiz uzmanlık durumu."}), 400
        updates["expert_status"] = expert_status
    if phone is not None:
        updates["phone"] = str(phone).strip()

    if not updates:
        return jsonify({"error": "Güncellenecek bilgi bulunamadı."}), 400

    try:
        supabase.table("shining_brows_student_database").update(updates).eq("id", student["id"]).execute()
    except Exception as exc:
        print("Profile update failed:", exc)
        return jsonify({"error": "Profil güncellenemedi."}), 500

    return jsonify({"ok": True, **updates})


@app.route("/api/experts/<expert_id>/status", methods=["POST"])
def update_expert_status(expert_id: str) -> Any:
    student = get_current_student()
    if not student:
        return jsonify({"error": "Oturum bulunamadı"}), 401
    if student.get("role") != "admin":
        return jsonify({"error": "Bu işlem için yetkiniz yok."}), 403
    if not supabase:
        return jsonify({"error": "Supabase yapılandırması eksik."}), 500

    payload = request.get_json() or {}
    expert_status = (payload.get("expert_status") or "").strip().lower()
    if expert_status not in ALLOWED_EXPERT_STATUSES:
        return jsonify({"error": "Geçersiz uzmanlık durumu."}), 400

    try:
        response = (
            supabase.table("shining_brows_student_database")
            .update({"expert_status": expert_status})
            .eq("id", expert_id)
            .execute()
        )
        updated = getattr(response, "data", []) or []
    except Exception as exc:
        print("Expert status update failed:", exc)
        return jsonify({"error": "Uzmanlık güncellenemedi."}), 500

    if not updated:
        return jsonify({"error": "Uzman bulunamadı."}), 404

    return jsonify({"ok": True, "expert_status": expert_status})


@app.route("/api/experts/<expert_id>", methods=["DELETE"])
def delete_expert(expert_id: str) -> Any:
    student = get_current_student()
    if not student:
        return jsonify({"error": "Oturum bulunamadı"}), 401
    if student.get("role") != "admin":
        return jsonify({"error": "Bu işlem için yetkiniz yok."}), 403
    if not supabase:
        return jsonify({"error": "Supabase yapılandırması eksik."}), 500
    if str(student.get("id")) == str(expert_id):
        return jsonify({"error": "Kendinizi silemezsiniz."}), 400

    try:
        response = (
            supabase.table("shining_brows_student_database")
            .delete()
            .eq("id", expert_id)
            .execute()
        )
        deleted = getattr(response, "data", []) or []
    except Exception as exc:
        print("Expert delete failed:", exc)
        return jsonify({"error": "Uzman silinemedi."}), 500

    if not deleted:
        return jsonify({"error": "Uzman bulunamadı."}), 404

    return jsonify({"ok": True})


@app.route("/api/account/avatar", methods=["POST"])
def update_avatar() -> Any:
    student = get_current_student()
    if not student:
        return jsonify({"error": "Oturum bulunamadı"}), 401
    if not supabase:
        return jsonify({"error": "Supabase yapılandırması eksik."}), 500
    if "avatar" not in request.files:
        return jsonify({"error": "Fotoğraf yüklenemedi"}), 400

    avatar = request.files["avatar"]
    filename = avatar.filename or ""
    extension = os.path.splitext(filename)[1] or ".jpg"
    mimetype = avatar.mimetype or "application/octet-stream"
    if not mimetype.startswith("image/") and extension.lower() not in {".heic", ".heif"}:
        return jsonify({"error": "Lütfen geçerli bir resim dosyası yükleyin."}), 400

    file_bytes = avatar.read()
    if not file_bytes:
        return jsonify({"error": "Dosya boş görünüyor."}), 400

    file_bytes, mimetype, extension = normalize_avatar_image(file_bytes, mimetype, extension)
    storage_key = f"avatars/{student['id']}/{uuid.uuid4().hex}{extension}"

    try:
        supabase.storage.from_(SUPABASE_BUCKET).upload(
            path=storage_key,
            file=file_bytes,
            file_options={"content-type": mimetype, "upsert": "false"},
        )
        avatar_url = build_image_url(storage_key) or storage_key
    except Exception as exc:
        print("Avatar upload failed:", exc)
        return jsonify({"error": "Fotoğraf yüklenemedi."}), 500

    try:
        supabase.table("shining_brows_student_database").update({"avatar_url": storage_key}).eq("id", student["id"]).execute()
    except Exception as exc:
        print("Avatar DB update failed:", exc)
        return jsonify({"error": "Profil fotoğrafı kaydedilemedi."}), 500

    return jsonify({"ok": True, "avatar_url": avatar_url, "avatar_path": storage_key})


@app.route("/api/experts", methods=["GET"])
def api_experts() -> Any:
    if not supabase:
        return jsonify([])
    try:
        response = (
            supabase.table("shining_brows_student_database")
            .select("id,name,expert_status,city,avatar_url")
            .order("name", desc=False)
            .execute()
        )
        students = getattr(response, "data", []) or []
    except Exception as exc:
        print("Experts fetch failed:", exc)
        return jsonify([])

    results = []
    for student in students:
        student_copy = dict(student)
        avatar_key = student_copy.get("avatar_url", "")
        if avatar_key:
            student_copy["avatar_path"] = avatar_key
            avatar_url = build_image_url(avatar_key)
            if avatar_url:
                student_copy["avatar_url"] = avatar_url
        results.append(student_copy)
    return jsonify(results)


@app.route("/api/experts/<expert_id>", methods=["GET"])
def api_expert_detail(expert_id: str) -> Any:
    is_guest = bool(session.get("guest"))
    viewer = get_current_student()
    if not viewer and not is_guest:
        return jsonify({"error": "Oturum bulunamadı"}), 401
    if not supabase:
        return jsonify({"error": "Supabase yapılandırması eksik."}), 500

    try:
        response = (
            supabase.table("shining_brows_student_database")
            .select("id,name,expert_status,city,avatar_url,email")
            .eq("id", expert_id)
            .limit(1)
            .execute()
        )
        rows = getattr(response, "data", []) or []
    except Exception as exc:
        print("Expert detail fetch failed:", exc)
        return jsonify({"error": "Uzman bilgisi alınamadı."}), 500

    if not rows:
        return jsonify({"error": "Uzman bulunamadı."}), 404

    expert = dict(rows[0])
    if not (viewer and viewer.get("role") in ELEVATED_ROLES):
        expert.pop("email", None)
    avatar_key = expert.get("avatar_url") or ""
    if avatar_key:
        expert["avatar_url"] = build_image_url(avatar_key) or avatar_key

    photos: List[Dict[str, Any]] = []
    try:
        photo_response = (
            supabase.table("photos")
            .select("id,student_id,image_url,feedback,is_monthly_winner,created_at")
            .eq("student_id", expert_id)
            .order("created_at", desc=True)
            .execute()
        )
        photos = enrich_photo_posts(getattr(photo_response, "data", []) or [], viewer, is_guest)
    except Exception as exc:
        print("Expert photos fetch failed:", exc)

    expert["photos"] = photos
    return jsonify(expert)


@app.route("/api/faqs", methods=["POST", "GET"])
def faqs():
    if not supabase:
        return jsonify([]), 200
    
    try:
        if request.method == "POST":
            payload = request.get_json() or {}
            question = (payload.get("question") or "").strip()
            answer = (payload.get("answer") or "").strip()
            category = (payload.get("category") or "").strip()
            if not question or not answer:
                return jsonify({"error": "question kısmı bulunamadı."}), 400
            record = {
                "question": question,
                "answer": answer,
                "category": category,
            }
            response = supabase.table("question").insert(record).execute()
            inserted = getattr(response, "data", []) or []
            return jsonify(inserted[0 if inserted else record]), 201
        response = (
            supabase.table("faqs")
            .select("id,question,answer,category")
            .execute()
        )
        question = getattr(response, "data", []) or []
        return jsonify(question), 200
    except Exception as e:
        print("Failed to fetch ", e)
        return jsonify([]), 500
    
@app.route("/api/education", methods=["POST", "GET"])
def education():
    if not supabase:
        return jsonify([]), 200
    
    try:
        if request.method == "POST":
            payload = request.get_json() or {}
            title = (payload.get("title") or "").strip()
            content = (payload.get("content") or "").strip()
            category = (payload.get("category") or "").strip()
            if not title or not content:
                return jsonify({"error": "title kısmı bulunamadı."}), 400
            record = {
                "title": title,
                "content": content,
                "category": category,
            }
            response = supabase.table("product_contents").insert(record).execute()
            inserted = getattr(response, "data", []) or []
            print(inserted)
            return jsonify(inserted[0 if inserted else record]), 201
        response = (
            supabase.table("product_contents")
            .select("id,title,content,category")
            .execute()
        )
        education = getattr(response, "data", []) or []
        return jsonify(education), 200
    except Exception as e:
        print("Failed to fetch ", e)
        return jsonify([]), 500
    
@app.get("/catalog/v1/<name>.webp")
def catalog_package(name):
    if name not in PACKAGES:
        return "", 404
    return send_from_directory(app.static_folder, f"img/product-images/{name}.webp")


@app.route("/api/products", methods=["POST", "GET"])
def products():
    if not supabase:
        return jsonify([]), 200
    
    try:
        if request.method == "POST":
            payload = request.get_json() or {}
            name = (payload.get("name") or "").strip()
            short_description = (payload.get("short_description") or "").strip()
            steps = (payload.get("steps") or "").strip()
            usage = (payload.get("usage") or "").strip()
            price = payload.get("price")
            if not name or not short_description:
                return jsonify({"error": "name kısmı bulunamadı."}), 400
            record = {
                "name": name,
                "short_description": short_description,
                "steps": steps,
                "usage": usage,
                "price": price,
            }
            response = supabase.table("products").insert(record).execute()
            inserted = getattr(response, "data", []) or []
            return jsonify(inserted[0 if inserted else record]), 201
        try:
            response = (
                supabase.table("products")
                .select("id,name,short_description,steps,price,usage,image_urls")
                .execute()
            )
        except Exception:
            response = (
                supabase.table("products")
                .select("id,name,short_description,steps,price,usage")
                .execute()
            )
        question = getattr(response, "data", []) or []
        static_img_dir = os.path.join(app.root_path, "static", "img", "product-images")
        static_files = sorted(os.listdir(static_img_dir)) if os.path.isdir(static_img_dir) else []
        for product in question:
            name = product.get("name") or ""
            product["category"] = ("3+1 Paketler" if name.startswith("3+1 ") else
                                   "5+1 Paketler" if name.startswith("5+1 ") else "Tekli Ürünler")
            if name in PACKAGES:
                product["image_url"] = APP_BASE_URL + url_for("static", filename=f"img/product-images/{name}.webp", v=2)
            # Build ordered, deduplicated image_urls from primary image + DB image_urls + numbered static files (e.g. "<name> 2.webp")
            gallery: List[str] = []
            # Mirror the native encodeURIComponent fallback (notably the ampersand in Saç & Kaş).
            primary = product.get("image_url") or (
                APP_BASE_URL + "/static/img/product-images/" + quote(name, safe="!~*'()") + ".webp" if name else ""
            )
            if primary:
                gallery.append(primary)
            raw_extra = product.get("image_urls")
            if isinstance(raw_extra, list):
                for entry in raw_extra:
                    if isinstance(entry, str) and entry.strip():
                        resolved = entry.strip()
                        if not resolved.startswith(("http://", "https://")):
                            resolved = build_image_url(resolved) or resolved
                        if resolved and resolved not in gallery:
                            gallery.append(resolved)
            if name and static_files:
                prefix_lower = name.lower()
                for fname in static_files:
                    stem, ext = os.path.splitext(fname)
                    if ext.lower() not in {".webp", ".jpg", ".jpeg", ".png"}:
                        continue
                    stem_lower = stem.lower()
                    if stem_lower.startswith(prefix_lower) and stem_lower != prefix_lower:
                        suffix = stem_lower[len(prefix_lower):].strip()
                        if suffix.startswith(("-", "_")):
                            suffix = suffix[1:].strip()
                        if suffix.isdigit():
                            extra_url = APP_BASE_URL + url_for("static", filename=f"img/product-images/{fname}")
                            if extra_url not in gallery:
                                gallery.append(extra_url)
            product["image_urls"] = gallery
        question.sort(key=lambda p: POSITIONS.get(p.get("name"), len(POSITIONS)))
        if not current_viewer_can_see_prices():
            question = strip_prices(question)
        return jsonify(question), 200
    except Exception as e:
        print("Failed to fetch ", e)
        return jsonify([]), 500


@app.route("/product/<product_id>")
def product_detail(product_id: str) -> Any:
    if "student_id" not in session and not session.get("guest"):
        return redirect(url_for("login"))
    if not supabase:
        return jsonify({"error": "Supabase yapılandırması eksik."}), 500
    try:
        response = (
            supabase.table("products")
            .select("id,name,short_description,steps,price,usage")
            .eq("id", product_id)
            .limit(1)
            .execute()
        )
        data = getattr(response, "data", []) or []
        if not data:
            return jsonify({"error": "Ürün bulunamadı."}), 404
        product = data[0]
        steps = _parse_steps(product.get("steps") or "")
        related: List[Dict[str, Any]] = []
        usage = product.get("usage")
        if usage:
            try:
                rel_resp = (
                    supabase.table("products")
                    .select("id,name,short_description,price,usage")
                    .eq("usage", usage)
                    .neq("id", product_id)
                    .limit(4)
                    .execute()
                )
                related = getattr(rel_resp, "data", []) or []
            except Exception as exc:
                print("Related products fetch failed:", exc)
        if not current_viewer_can_see_prices():
            product = strip_prices([product])[0]
            related = strip_prices(related)
        return render_template(
            "product.html",
            product=product,
            steps=steps,
            related=related,
            image_filename=f"img/product-images/{product.get('name','')}.webp",
        )
    except Exception as exc:
        print("Product detail fetch failed:", exc)
        return jsonify({"error": "Ürün yüklenemedi."}), 500
    


from iyzico_checkout import discount_lines, register as register_checkout
register_checkout(app, lambda: get_current_student(strict=True), lambda: supabase,
                  viewer_can_see_prices, send_order_emails, format_order_number)

from rewards import register as register_rewards
register_rewards(app, lambda: get_current_student(strict=True), lambda: supabase)

from portfolio import register as register_portfolio
register_portfolio(app, lambda: supabase, lambda: get_current_student(), build_image_url)

if __name__ == "__main__":
    app.run(debug=True)

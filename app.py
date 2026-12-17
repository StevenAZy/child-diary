import os
import hmac
import time
import secrets
import sqlite3
import subprocess
import shutil
import threading
import logging
from logging.handlers import RotatingFileHandler
from flask import Flask, render_template, request, jsonify, send_from_directory, redirect, session, Response, g, has_app_context
from werkzeug.utils import secure_filename
from datetime import datetime, timedelta
from dotenv import load_dotenv
from markupsafe import Markup, escape
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import generate_password_hash, check_password_hash

try:
    from pillow_heif import register_heif_opener
    register_heif_opener()
    from PIL import Image
    HAS_PIL = True
except ImportError:
    HAS_PIL = False

app = Flask(__name__)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, '.env'))

# 必须在 load_dotenv 之后导入：nas_summary 的配置从环境读取（.env / compose）
from nas_summary import generate_summary, extract_gps, reverse_geocode, grid_key  # noqa: E402

def _resolve_path(value, default):
    """Resolve a configured path: absolute as-is, relative to BASE_DIR."""
    value = (value or '').strip() or default
    return value if os.path.isabs(value) else os.path.join(BASE_DIR, value)

# Configurable via .env / environment (see .env.example)
app.config['UPLOAD_FOLDER'] = _resolve_path(os.environ.get('UPLOAD_FOLDER'), 'uploads')
app.config['DATABASE'] = _resolve_path(os.environ.get('DATABASE_PATH'), 'diary.db')
app.config['MAX_CONTENT_LENGTH'] = 500 * 1024 * 1024

# When running behind a reverse proxy (e.g. Cloudflare Tunnel), trust its
# X-Forwarded-* headers so remote_addr / is_secure are reported correctly.
if os.environ.get('TRUST_PROXY'):
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_port=1)

def get_or_create_secret_key():
    """Get secret key from environment or generate and persist one"""
    env_key = os.environ.get('SECRET_KEY')
    if env_key:
        return env_key
    
    # Try to read from file
    secret_file = os.path.join(BASE_DIR, '.secret_key')
    try:
        with open(secret_file, 'r') as f:
            return f.read().strip()
    except FileNotFoundError:
        pass
    
    # Generate new key and save it
    new_key = os.urandom(32).hex()
    try:
        with open(secret_file, 'w') as f:
            f.write(new_key)
        os.chmod(secret_file, 0o600)  # Only owner can read/write
    except Exception:
        pass
    return new_key

app.secret_key = get_or_create_secret_key()

# Session configuration
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=30)
app.config['SESSION_COOKIE_HTTPONLY'] = True  # Prevent JavaScript access
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'  # CSRF protection
# Behind an HTTPS reverse proxy (TRUST_PROXY), mark the cookie Secure so it
# is never sent over plain HTTP. Left off for local HTTP development.
app.config['SESSION_COOKIE_SECURE'] = bool(os.environ.get('TRUST_PROXY'))

# Configure logging
log_file = os.path.join(BASE_DIR, 'app.log')
file_handler = RotatingFileHandler(
    log_file, 
    maxBytes=1024 * 1024,  # 1MB
    backupCount=10
)
file_handler.setFormatter(logging.Formatter(
    '%(asctime)s %(levelname)s: %(message)s [in %(pathname)s:%(lineno)d]'
))
file_handler.setLevel(logging.INFO)
app.logger.addHandler(file_handler)
app.logger.setLevel(logging.INFO)
app.logger.info('Child Diary startup')

# CSRF protection
def generate_csrf_token():
    if 'csrf_token' not in session:
        session['csrf_token'] = os.urandom(24).hex()
    return session['csrf_token']

app.jinja_env.globals['csrf_token'] = generate_csrf_token

# Per-request CSP nonce: inline scripts must carry nonce="{{ csp_nonce() }}"
@app.before_request
def _set_csp_nonce():
    g.csp_nonce = secrets.token_urlsafe(16)

def csp_nonce():
    return getattr(g, 'csp_nonce', '')

app.jinja_env.globals['csp_nonce'] = csp_nonce

def nl2br(value):
    """Escape HTML and turn newlines into <br> for safe display."""
    return Markup('<br>'.join(escape(value).split('\n')))

app.jinja_env.filters['nl2br'] = nl2br

def validate_csrf():
    """Validate CSRF token for POST/PUT/DELETE requests"""
    if request.method in ('POST', 'PUT', 'DELETE'):
        token = session.get('csrf_token')
        if not token:
            return False
        
        # Check form data, JSON, or header
        request_token = None
        
        # Check form data
        if request.form:
            request_token = request.form.get('csrf_token')
        
        # Check JSON body
        if not request_token and request.is_json:
            request_token = request.json.get('csrf_token')
        
        # Check header
        if not request_token:
            request_token = request.headers.get('X-CSRF-Token')
        
        if not request_token:
            return False
        return hmac.compare_digest(request_token, token)
    return True

# Rate limiting for login attempts, persisted in SQLite so limits apply
# across gunicorn workers and survive restarts. Expired rows are purged on
# every check, so the table cannot grow unbounded.
MAX_LOGIN_ATTEMPTS = 5
LOGIN_BLOCK_TIME = 300  # 5 minutes

def is_rate_limited(ip):
    now = time.time()
    db = connect_db(app.config['DATABASE'])
    try:
        db.execute('DELETE FROM login_attempts WHERE ts < ?', (now - LOGIN_BLOCK_TIME,))
        count = db.execute('SELECT COUNT(*) FROM login_attempts WHERE ip=?', (ip,)).fetchone()[0]
        db.commit()
        return count >= MAX_LOGIN_ATTEMPTS
    finally:
        db.close()

def record_failed_login(ip):
    db = connect_db(app.config['DATABASE'])
    try:
        db.execute('INSERT INTO login_attempts (ip, ts) VALUES (?,?)', (ip, time.time()))
        db.commit()
    finally:
        db.close()

def clear_login_attempts(ip):
    db = connect_db(app.config['DATABASE'])
    try:
        db.execute('DELETE FROM login_attempts WHERE ip=?', (ip,))
        db.commit()
    finally:
        db.close()

# Password hashing uses werkzeug.security (imported at top).

# Admin password hash. No default password is shipped — it must be provided via
# ADMIN_PASSWORD_HASH (in .env or the environment). If it is missing, admin login
# is disabled until configured.
ADMIN_PASSWORD_HASH = os.environ.get('ADMIN_PASSWORD_HASH')
if not ADMIN_PASSWORD_HASH:
    ADMIN_PASSWORD_HASH = generate_password_hash(os.urandom(32).hex())
    app.logger.warning('ADMIN_PASSWORD_HASH is not set; admin login is disabled until configured.')

# Optional read-only viewer password (family access). If unset, only the
# admin password works. Viewers can browse the timeline and media but get
# no admin/edit/API-write permissions.
VIEWER_PASSWORD_HASH = os.environ.get('VIEWER_PASSWORD_HASH') or None

def is_logged_in():
    """True for admin or viewer sessions."""
    return bool(session.get('auth')) or session.get('role') == 'viewer'

ALLOWED_EXT = {'png','jpg','jpeg','gif','mp4','webm','mov','heic','heif'}
VIDEO_EXT = {'mp4','webm','mov'}

# Magic bytes for file type validation
FILE_SIGNATURES = {
    'png': [b'\x89PNG\r\n\x1a\n'],
    'jpg': [b'\xff\xd8\xff'],
    'jpeg': [b'\xff\xd8\xff'],
    'gif': [b'GIF87a', b'GIF89a'],
    'webm': [b'\x1a\x45\xdf\xa3'],
}

# ISO Base Media files (HEIC/HEIF and MP4/MOV) start with a 4-byte size field,
# then 'ftyp', then a 4-byte "major brand" identifying the container format.
HEIC_BRANDS = {b'heic', b'heix', b'heif', b'heim', b'heis', b'hevx', b'hevm', b'mif1', b'msf1'}
MP4_BRANDS = {b'isom', b'iso2', b'avc1', b'mp41', b'mp42', b'qt  ', b'M4V ', b'M4A ', b'3gp4', b'3gp5'}

def allowed_file(fn):
    return '.' in fn and fn.rsplit('.',1)[1].lower() in ALLOWED_EXT

def _ftyp_brand(file_data):
    """Return the major brand of an ISO BMFF file, or None if not ftyp-based."""
    if len(file_data) < 12 or file_data[4:8] != b'ftyp':
        return None
    return file_data[8:12]

def validate_file_content(file_data, expected_ext):
    """Validate file content matches expected type using magic bytes."""
    if not file_data or len(file_data) < 8:
        return False
    
    expected_ext = (expected_ext or '').lower()
    
    if expected_ext in FILE_SIGNATURES:
        signatures = FILE_SIGNATURES[expected_ext]
        return any(file_data.startswith(sig) for sig in signatures)
    
    if expected_ext in ('heic', 'heif'):
        return _ftyp_brand(file_data) in HEIC_BRANDS
    
    if expected_ext in ('mp4', 'mov'):
        return _ftyp_brand(file_data) in MP4_BRANDS
    
    # Unknown extension, allow by default
    return True

# NOTE: User content is stored as-is. XSS is prevented at render time by
# Jinja2 autoescape and the nl2br filter (which escapes before inserting <br>).
# Do not add input-side blacklist sanitization: it is bypassable and corrupts
# legitimate text containing angle brackets.

def extract_image_date(file_path, allow_fallback=True):
    """Extract capture date from image EXIF data.

    allow_fallback=False (NAS sync): EXIF + bounded filename date only.
    No timestamp/ctime fallbacks — a copied old file must never be
    mistaken for a new photo (docs/NAS_AUTO_IMPORT.md §6).
    """
    if not HAS_PIL:
        return None
    
    try:
        img = Image.open(file_path)
        
        # Try to get EXIF data
        exif_data = img.getexif()
        if exif_data:
            # DateTimeOriginal (36867) and DateTimeDigitized (36868) live in the
            # Exif sub-IFD (0x8769), not the top-level IFD0 returned by getexif().
            # DateTime (306) lives in IFD0.
            exif_ifd = exif_data.get_ifd(0x8769)
            candidates = [
                exif_ifd.get(36867),  # DateTimeOriginal (capture time)
                exif_ifd.get(36868),  # DateTimeDigitized
                exif_data.get(306),   # DateTime
            ]
            for date_str in candidates:
                if not date_str:
                    continue
                # Parse date format: 'YYYY:MM:DD HH:MM:SS'
                try:
                    dt = datetime.strptime(str(date_str).strip(), '%Y:%m:%d %H:%M:%S')
                    return dt.strftime('%Y-%m-%d')
                except ValueError:
                    continue
        
        # Fallback: try to get from filename if it contains date pattern
        filename = os.path.basename(file_path)
        import re
        
        # Look for patterns like IMG_20240101_123456 or 20240101_123456
        # Strict mode requires digit boundaries so long digit runs
        # (e.g. millisecond timestamps) are not misread as dates.
        if allow_fallback:
            date_pattern = r'(20\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])'
        else:
            date_pattern = r'(?<!\d)(20\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?!\d)'
        date_match = re.search(date_pattern, filename)
        if date_match:
            year, month, day = date_match.groups()
            return f'{year}-{month}-{day}'
        
        if not allow_fallback:
            return None
        
        # Look for timestamp patterns like 155746885575_IMG_8430.jpg
        # This could be a Unix timestamp in various formats
        timestamp_match = re.match(r'(\d{10,13})_', filename)
        if timestamp_match:
            try:
                ts_str = timestamp_match.group(1)
                ts = int(ts_str)
                
                # Try different interpretations
                for divisor in [1, 1000, 1000000]:
                    try:
                        dt = datetime.fromtimestamp(ts / divisor)
                        # Only return if the date is reasonable (2000-2100)
                        if 2000 <= dt.year <= 2100:
                            return dt.strftime('%Y-%m-%d')
                    except (ValueError, OSError, OverflowError):
                        continue
            except (ValueError, OSError):
                pass
        
        # Final fallback: use file creation date
        try:
            # Get file creation date (birth time on macOS, change time on Linux)
            stat = os.stat(file_path)
            
            # Try to get birth time (creation time)
            creation_time = None
            
            # On macOS, st_birthtime is available
            if hasattr(stat, 'st_birthtime'):
                creation_time = stat.st_birthtime
            else:
                # On Linux, we need to use a different approach
                # Try to get birth time from file system
                try:
                    import subprocess
                    result = subprocess.run(
                        ['stat', '-c', '%W', file_path],
                        capture_output=True,
                        text=True,
                        timeout=5
                    )
                    if result.returncode == 0 and result.stdout.strip().isdigit():
                        creation_time = int(result.stdout.strip())
                except Exception:
                    pass
                
                # Fall back to change time
                if creation_time is None:
                    creation_time = stat.st_ctime
            
            dt = datetime.fromtimestamp(creation_time)
            # Only return if the date is reasonable (after 2020)
            if dt.year >= 2020:
                return dt.strftime('%Y-%m-%d')
        except Exception:
            pass
        
        return None
    except Exception as e:
        app.logger.error(f'Error extracting image date: {e}')
        return None

def extract_video_date(file_path):
    """Extract creation date from video metadata using ffprobe.

    ffprobe 在 sshfs 等慢挂载上可能超时/失败；绝不能因此跳过文件名日期兜底
    （否则 NAS 视频大量被误判为 no_date，docs §6）。
    """
    try:
        # Use ffprobe to get video metadata
        result = subprocess.run(
            ['ffprobe', '-v', 'quiet', '-print_format', 'json', '-show_format', file_path],
            capture_output=True,
            text=True,
            timeout=10
        )
        
        if result.returncode == 0:
            import json
            metadata = json.loads(result.stdout)
            
            # Try to get creation_time from format tags
            if 'format' in metadata and 'tags' in metadata['format']:
                tags = metadata['format']['tags']
                
                # Try different tag names
                for tag_name in ['creation_time', 'date', 'date_time']:
                    if tag_name in tags:
                        date_str = tags[tag_name]
                        try:
                            # Try ISO format: 2024-01-01T12:34:56.000000Z
                            if 'T' in date_str:
                                dt = datetime.fromisoformat(date_str.replace('Z', '+00:00'))
                                return dt.strftime('%Y-%m-%d')
                            # Try other formats
                            for fmt in ['%Y-%m-%d %H:%M:%S', '%Y/%m/%d %H:%M:%S', '%Y-%m-%d']:
                                try:
                                    dt = datetime.strptime(date_str[:19], fmt)
                                    return dt.strftime('%Y-%m-%d')
                                except ValueError:
                                    continue
                        except Exception:
                            continue
    except Exception as e:
        # ffprobe 缺失/超时/解析失败：落到下面的文件名日期兜底，不中断。
        app.logger.warning('ffprobe date extract failed for %s: %s', file_path, e)

    # Fallback: try to get from filename (strict digit boundaries, like
    # extract_image_date 的 strict 模式，避免误读长数字串)。
    filename = os.path.basename(file_path)
    import re
    date_match = re.search(r'(?<!\d)(20\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?!\d)', filename)
    if date_match:
        year, month, day = date_match.groups()
        return f'{year}-{month}-{day}'

    return None

def extract_media_date(file_path, file_ext):
    """Extract date from media file (image or video)"""
    if file_ext in {'jpg', 'jpeg', 'png', 'gif', 'heic', 'heif'}:
        return extract_image_date(file_path)
    elif file_ext in {'mp4', 'mov', 'webm'}:
        return extract_video_date(file_path)
    return None

def compress_image(src_path, max_size=1200, quality=80):
    """Compress image on server side for faster loading.

    PNG and JPEG are re-encoded in their own format; animated GIFs are left
    untouched to preserve animation.
    """
    if not HAS_PIL:
        return src_path
    
    tmp_path = src_path + '.tmp'
    try:
        ext = os.path.splitext(src_path)[1].lower()
        if ext == '.gif':
            # Re-encoding would destroy animation; leave GIFs as-is.
            return src_path
        
        img = Image.open(src_path)
        exif_data = img.info.get('exif')
        
        width, height = img.size
        if width > max_size or height > max_size:
            ratio = min(max_size / width, max_size / height)
            new_size = (int(width * ratio), int(height * ratio))
            img = img.resize(new_size, Image.Resampling.LANCZOS)
        
        if ext == '.png':
            # Keep PNG transparency; convert palette images first.
            if img.mode not in ('RGB', 'RGBA'):
                img = img.convert('RGBA')
            img.save(tmp_path, 'PNG', optimize=True)
        else:
            # JPEG path (also the default for unknown image types).
            if img.mode in ('RGBA', 'LA', 'P'):
                background = Image.new('RGB', img.size, (255, 255, 255))
                if img.mode == 'P':
                    img = img.convert('RGBA')
                background.paste(img, mask=img.split()[-1] if img.mode == 'RGBA' else None)
                img = background
            save_kwargs = {'quality': quality, 'optimize': True}
            if exif_data:
                save_kwargs['exif'] = exif_data
            img.save(tmp_path, 'JPEG', **save_kwargs)
        
        # Atomic replace: never truncate the original in place (crash safety,
        # and hardlinked backups keep the old inode untouched).
        os.replace(tmp_path, src_path)
        app.logger.info(f'Compressed image: {os.path.basename(src_path)} ({width}x{height} -> {img.size[0]}x{img.size[1]})')
        return src_path
    except Exception as e:
        app.logger.error(f'Image compression failed: {e}')
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        return src_path

def generate_thumbnail(src_path, thumb_path, size=400):
    """Generate thumbnail for faster timeline loading"""
    if not HAS_PIL:
        return None
    
    try:
        img = Image.open(src_path)
        
        # Convert RGBA to RGB if needed
        if img.mode in ('RGBA', 'LA', 'P'):
            background = Image.new('RGB', img.size, (255, 255, 255))
            if img.mode == 'P':
                img = img.convert('RGBA')
            background.paste(img, mask=img.split()[-1] if img.mode == 'RGBA' else None)
            img = background
        
        # Create thumbnail
        img.thumbnail((size, size), Image.Resampling.LANCZOS)
        img.save(thumb_path, 'JPEG', quality=75, optimize=True)
        app.logger.info(f'Generated thumbnail: {os.path.basename(thumb_path)}')
        return thumb_path
    except Exception as e:
        app.logger.error(f'Thumbnail generation failed: {e}')
        return None

def connect_db(db_path):
    """Open a SQLite connection with safe concurrency settings.

    WAL mode allows readers and writers to proceed concurrently (request
    threads + video-conversion threads); busy_timeout avoids immediate
    'database is locked' errors under write contention.
    """
    db = sqlite3.connect(db_path, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys = ON')
    db.execute('PRAGMA journal_mode = WAL')
    db.execute('PRAGMA busy_timeout = 5000')
    return db

def get_db():
    """Request-scoped connection, cached on flask.g and closed by teardown.

    Outside an app context (startup scripts) returns a standalone connection
    that the caller must close.
    """
    if not has_app_context():
        return connect_db(app.config['DATABASE'])
    path = app.config['DATABASE']
    db = g.get('db')
    if db is None or g.get('db_path') != path:
        if db is not None:
            db.close()
        g.db = connect_db(path)
        g.db_path = path
    return g.db

@app.teardown_appcontext
def close_db(exc):
    db = g.pop('db', None)
    if db is not None:
        db.close()

def init_db():
    db = connect_db(app.config['DATABASE'])
    db.execute('''CREATE TABLE IF NOT EXISTS entries (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL, content TEXT NOT NULL,
        entry_date TEXT NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS media (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        entry_id INTEGER NOT NULL, filename TEXT NOT NULL,
        filepath TEXT NOT NULL, media_type TEXT NOT NULL,
        poster TEXT DEFAULT '',
        status TEXT NOT NULL DEFAULT 'ready',
        FOREIGN KEY (entry_id) REFERENCES entries(id) ON DELETE CASCADE
    )''')
    
    # Migration: add status column to existing databases
    cols = [r[1] for r in db.execute('PRAGMA table_info(media)')]
    if 'status' not in cols:
        db.execute("ALTER TABLE media ADD COLUMN status TEXT NOT NULL DEFAULT 'ready'")
    
    # NAS auto-import migrations (docs/NAS_AUTO_IMPORT.md §5, additive only)
    ecols = [r[1] for r in db.execute('PRAGMA table_info(entries)')]
    if 'source' not in ecols:
        db.execute("ALTER TABLE entries ADD COLUMN source TEXT NOT NULL DEFAULT 'manual'")
    if 'status' not in ecols:
        db.execute("ALTER TABLE entries ADD COLUMN status TEXT NOT NULL DEFAULT 'published'")
    if 'trashed_at' not in ecols:
        db.execute('ALTER TABLE entries ADD COLUMN trashed_at TIMESTAMP')
    if 'content_auto' not in ecols:
        db.execute('ALTER TABLE entries ADD COLUMN content_auto INTEGER NOT NULL DEFAULT 0')
    if 'source_hash' not in cols:
        db.execute("ALTER TABLE media ADD COLUMN source_hash TEXT DEFAULT ''")
    if 'source_path' not in cols:
        db.execute("ALTER TABLE media ADD COLUMN source_path TEXT DEFAULT ''")
    if 'phash' not in cols:
        db.execute("ALTER TABLE media ADD COLUMN phash TEXT DEFAULT ''")
    db.execute('CREATE INDEX IF NOT EXISTS idx_entries_status ON entries(status)')
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_media_source_hash "
               "ON media(source_hash) WHERE source_hash != ''")
    db.execute('''CREATE TABLE IF NOT EXISTS nas_face_refs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        label TEXT DEFAULT '',
        embedding BLOB NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS nas_face_cache (
        source_hash TEXT PRIMARY KEY,
        source_path TEXT DEFAULT '',
        has_face INTEGER NOT NULL,
        matched INTEGER NOT NULL,
        similarity REAL DEFAULT 0,
        embeddings BLOB DEFAULT '',
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS nas_sync_state (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        last_scan_at TIMESTAMP,
        last_success_at TIMESTAMP,
        cursor TEXT DEFAULT '',
        status TEXT DEFAULT 'idle',
        message TEXT DEFAULT '',
        imported_total INTEGER DEFAULT 0,
        skipped_total INTEGER DEFAULT 0,
        last_notify_at TIMESTAMP,
        last_full_scan_at TIMESTAMP
    )''')
    scols = [r[1] for r in db.execute('PRAGMA table_info(nas_sync_state)')]
    if 'last_notify_at' not in scols:
        db.execute('ALTER TABLE nas_sync_state ADD COLUMN last_notify_at TIMESTAMP')
    if 'last_full_scan_at' not in scols:
        db.execute('ALTER TABLE nas_sync_state ADD COLUMN last_full_scan_at TIMESTAMP')
    db.execute('''CREATE TABLE IF NOT EXISTS nas_import_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_path TEXT NOT NULL,
        source_hash TEXT NOT NULL,
        entry_id INTEGER,
        action TEXT NOT NULL,
        detail TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )''')
    db.execute('CREATE INDEX IF NOT EXISTS idx_nas_import_log_hash ON nas_import_log(source_hash)')

    # AI 情景总结：坐标→地名缓存（docs §13.2，M2 地点线预留）
    db.execute('''CREATE TABLE IF NOT EXISTS nas_geo_cache (
        geo_key TEXT PRIMARY KEY,      -- lat/lon 按 ~100m 网格取整
        place TEXT NOT NULL,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )''')

    # M3 管理：可调配置（阈值等）+ 手动触发标志（docs §9.2）
    db.execute('''CREATE TABLE IF NOT EXISTS nas_settings (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )''')
    mcols = [r[1] for r in db.execute('PRAGMA table_info(nas_sync_state)')]
    if 'manual_trigger' not in mcols:
        db.execute('ALTER TABLE nas_sync_state ADD COLUMN manual_trigger INTEGER NOT NULL DEFAULT 0')
    db.execute('''CREATE TABLE IF NOT EXISTS nas_ref_queue (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        path TEXT NOT NULL,
        label TEXT DEFAULT '',
        status TEXT DEFAULT 'pending',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )''')
    
    # Add indexes for better performance
    db.execute('CREATE INDEX IF NOT EXISTS idx_entries_entry_date ON entries(entry_date)')
    db.execute('CREATE INDEX IF NOT EXISTS idx_media_entry_id ON media(entry_id)')
    db.execute('CREATE INDEX IF NOT EXISTS idx_media_filepath ON media(filepath)')
    
    # Login rate limiting (shared across workers/processes)
    db.execute('''CREATE TABLE IF NOT EXISTS login_attempts (
        ip TEXT NOT NULL, ts REAL NOT NULL
    )''')
    db.execute('CREATE INDEX IF NOT EXISTS idx_login_attempts_ip ON login_attempts(ip)')
    
    db.commit(); db.close()

def convert_heic(src_path):
    jpg_path = src_path.rsplit('.',1)[0] + '.jpg'
    if HAS_PIL:
        try:
            from PIL import ImageOps
            img = Image.open(src_path)
            # Apply EXIF orientation (no-op if the decoder already rotated)
            # so portrait photos are never saved sideways.
            img = ImageOps.exif_transpose(img)
            if img.mode not in ('RGB', 'L'):
                img = img.convert('RGB')
            # Preserve EXIF (capture date, camera info) in the JPEG output.
            save_kwargs = {'quality': 90}
            exif = img.info.get('exif')
            if exif:
                save_kwargs['exif'] = exif
            img.save(jpg_path, 'JPEG', **save_kwargs)
            os.remove(src_path)
            return jpg_path
        except Exception:
            pass
    try:
        r = subprocess.run(['convert', src_path, '-quality', '90', jpg_path], capture_output=True, timeout=30)
        if r.returncode == 0 and os.path.exists(jpg_path):
            os.remove(src_path)
            return jpg_path
    except Exception:
        pass
    return None

def convert_video(src_path, mp4_path):
    try:
        r = subprocess.run([
            'ffmpeg', '-i', src_path,
            '-c:v', 'libx264', '-preset', 'fast', '-crf', '23',
            '-vf', 'scale=min(1920\\,iw):min(1080\\,ih):force_original_aspect_ratio=decrease',
            '-c:a', 'aac', '-b:a', '128k',
            '-movflags', '+faststart',
            '-y', mp4_path
        ], capture_output=True, timeout=600)
        if r.returncode == 0 and os.path.exists(mp4_path):
            os.remove(src_path)
            return True
    except Exception as e:
        app.logger.warning(f'Video convert failed: {e}')
    return False

def generate_thumb(video_path, thumb_path):
    try:
        r = subprocess.run(['ffmpeg', '-i', video_path, '-ss', '00:00:01', '-vframes', '1', '-q:v', '2', '-y', thumb_path],
                          capture_output=True, timeout=30)
        return r.returncode == 0 and os.path.exists(thumb_path)
    except Exception:
        return False

def extract_thumb_async(video_path):
    """Generate thumbnail for video files (non-MOV)"""
    try:
        # Generate thumbnail path
        base, ext = os.path.splitext(video_path)
        thumb_path = base + '_thumb.jpg'
        
        if generate_thumb(video_path, thumb_path):
            # Update database with poster path
            edir = os.path.dirname(video_path)
            eid = os.path.basename(edir)
            thumb_fn = os.path.basename(thumb_path)
            poster = f'{eid}/{thumb_fn}'
            
            # Find the media record by filepath
            video_fn = os.path.basename(video_path)
            db = connect_db(app.config['DATABASE'])
            db.execute('UPDATE media SET poster=? WHERE filepath=?',
                       (poster, f'{eid}/{video_fn}'))
            db.commit()
            db.close()
    except Exception as e:
        app.logger.error(f'Error extracting thumbnail: {e}')

def convert_video_async(src_path, mp4_path, db_path, media_id):
    """Convert MOV->MP4 and update the media record.

    The record keeps pointing at the original file until conversion
    succeeds, so a failure or process restart never leaves a dangling
    filepath. status: pending -> ready | failed.
    """
    try:
        if os.path.exists(src_path):
            success = convert_video(src_path, mp4_path)
        else:
            # Source already gone (e.g. converted before a crash): trust mp4 if present
            success = os.path.exists(mp4_path)
        db = connect_db(db_path)
        try:
            if success:
                mp4_fn = os.path.basename(mp4_path)
                edir = os.path.dirname(mp4_path)
                eid = os.path.basename(edir)
                thumb_fn = mp4_fn.rsplit('.', 1)[0] + '_thumb.jpg'
                thumb_path = os.path.join(edir, thumb_fn)
                poster = ''
                if generate_thumb(mp4_path, thumb_path):
                    poster = f'{eid}/{thumb_fn}'
                db.execute('UPDATE media SET filepath=?, media_type=?, poster=?, status=? WHERE id=?',
                           (f'{eid}/{mp4_fn}', 'video', poster, 'ready', media_id))
            else:
                app.logger.error(f'Video conversion failed for media {media_id}: {src_path}')
                db.execute('UPDATE media SET status=? WHERE id=?', ('failed', media_id))
            db.commit()
        finally:
            db.close()
    except Exception as e:
        app.logger.error(f'Video conversion error for media {media_id}: {e}')
        try:
            db = connect_db(db_path)
            db.execute('UPDATE media SET status=? WHERE id=?', ('failed', media_id))
            db.commit(); db.close()
        except Exception:
            pass

def recover_pending_conversions():
    """Requeue or finalize conversions interrupted by a restart.

    Called at startup so daemon-thread conversions lost on redeploy are
    recovered instead of leaving 'pending' rows forever.
    """
    db = connect_db(app.config['DATABASE'])
    try:
        rows = db.execute("SELECT * FROM media WHERE status='pending'").fetchall()
    finally:
        db.close()
    for m in rows:
        src_path = os.path.join(app.config['UPLOAD_FOLDER'], m['filepath'])
        base, ext = os.path.splitext(src_path)
        if ext.lower() != '.mov':
            # Not a conversion job; nothing to do
            db = connect_db(app.config['DATABASE'])
            db.execute('UPDATE media SET status=? WHERE id=?', ('ready', m['id']))
            db.commit(); db.close()
            continue
        mp4_path = base + '.mp4'
        if os.path.exists(src_path):
            threading.Thread(target=convert_video_async,
                             args=(src_path, mp4_path, app.config['DATABASE'], m['id']),
                             daemon=True).start()
        else:
            # Finalize synchronously (mp4 exists -> ready, else failed)
            convert_video_async(src_path, mp4_path, app.config['DATABASE'], m['id'])

def dhash_image(path):
    """64-bit difference hash（与 nas_sync 一致，用于跨天/手动重复检测）。"""
    from PIL import ImageOps
    img = Image.open(path)
    img = ImageOps.exif_transpose(img).convert('L').resize((9, 8), Image.Resampling.LANCZOS)
    px = img.tobytes()
    bits = 0
    for r in range(8):
        for c in range(8):
            bits = (bits << 1) | (1 if px[r * 9 + c] > px[r * 9 + c + 1] else 0)
    return bits


def hamming(a, b):
    return bin(a ^ b).count('1')


def phash_hex(bits):
    return f'{bits:016x}'


def find_similar_media(db, phash_int, threshold=10):
    """返回与给定 phash 相似的现有媒体（entry_id, filename）列表（docs §M5）。"""
    rows = db.execute("SELECT entry_id, filename, phash FROM media WHERE phash != ''").fetchall()
    out = []
    for r in rows:
        try:
            if hamming(phash_int, int(r['phash'], 16)) <= threshold:
                out.append((r['entry_id'], r['filename']))
        except (ValueError, TypeError):
            pass
    return out


def save_uploaded_files(eid, files):
    edir = os.path.join(app.config['UPLOAD_FOLDER'], str(eid))
    os.makedirs(edir, exist_ok=True)
    db = get_db()
    count = 0
    extracted_dates = []  # Store dates extracted from files
    duplicates = []  # 疑似重复（跨天/手动上传）
    
    for f in files:
        if not f or not f.filename or not allowed_file(f.filename):
            continue
        fn = secure_filename(f.filename)
        if not fn:
            fn = 'upload.jpg'
        ext = fn.rsplit('.',1)[1].lower()
        ts = datetime.now().strftime('%H%M%S%f')
        new_fn = f"{ts}_{fn}"
        fpath = os.path.join(edir, new_fn)
        f.save(fpath)
        
        # Extract date from media file
        media_date = extract_media_date(fpath, ext)
        if media_date:
            extracted_dates.append(media_date)
            app.logger.info(f'Extracted date from {fn}: {media_date}')
        
        # Validate file content matches extension
        try:
            with open(fpath, 'rb') as file_check:
                file_header = file_check.read(32)
                if not validate_file_content(file_header, ext):
                    app.logger.warning(f'File content mismatch: {fn} (ext: {ext})')
                    os.remove(fpath)
                    continue
        except Exception as e:
            app.logger.error(f'File validation error: {e}')
            # Continue processing if validation fails
        
        # Preserve the untouched original before lossy conversion/compression.
        # Kept under uploads/<eid>/originals/ (removed with the entry/media).
        if ext in {'jpg', 'jpeg', 'png', 'gif', 'heic', 'heif'}:
            orig_dir = os.path.join(edir, 'originals')
            try:
                os.makedirs(orig_dir, exist_ok=True)
                shutil.copy2(fpath, os.path.join(orig_dir, new_fn))
            except Exception as e:
                app.logger.error(f'Failed to preserve original {new_fn}: {e}')
        
        if ext in {'heic','heif'}:
            result = convert_heic(fpath)
            if result:
                fpath = result
                new_fn = new_fn.rsplit('.',1)[0] + '.jpg'
                ext = 'jpg'
        if ext == 'mov':
            mp4_fn = new_fn.rsplit('.',1)[0] + '.mp4'
            mp4_path = os.path.join(edir, mp4_fn)
            # Keep filepath pointing at the original MOV until conversion
            # succeeds; status tracks the async conversion.
            cur = db.execute('INSERT INTO media (entry_id,filename,filepath,media_type,poster,status) VALUES (?,?,?,?,?,?)',
                             (eid, fn, f'{eid}/{new_fn}', 'video', '', 'pending'))
            mid = cur.lastrowid
            db.commit()
            thread = threading.Thread(target=convert_video_async,
                                      args=(fpath, mp4_path, app.config['DATABASE'], mid),
                                      daemon=True)
            thread.start()
        else:
            mtype = 'video' if ext in VIDEO_EXT else 'image'
            
            # 疑似重复检测：压缩前在原始图上算 dHash（与 NAS 导入一致）
            phex = ''
            thumb_path = None
            if mtype == 'image' and ext in {'jpg', 'jpeg', 'png', 'gif'}:
                try:
                    ph = dhash_image(fpath)
                    phex = phash_hex(ph)
                    for deid, dfn in find_similar_media(db, ph):
                        if deid != eid:
                            duplicates.append({'entry_id': deid, 'filename': dfn})
                except Exception:
                    pass
                # Compress the original image
                compress_image(fpath, max_size=1200, quality=80)
                
                # Generate thumbnail
                thumb_fn = new_fn.rsplit('.', 1)[0] + '_thumb.jpg'
                thumb_path = os.path.join(edir, thumb_fn)
                generate_thumbnail(fpath, thumb_path, size=400)
            
            poster = f'{eid}/{os.path.basename(thumb_path)}' if thumb_path and os.path.exists(thumb_path) else ''
            
            db.execute('INSERT INTO media (entry_id,filename,filepath,media_type,poster,phash) VALUES (?,?,?,?,?,?)',
                       (eid, fn, f'{eid}/{new_fn}', mtype, poster, phex))
            if mtype == 'video':
                threading.Thread(target=extract_thumb_async, args=(fpath,), daemon=True).start()
        count += 1
    db.commit()
    
    # Return the earliest date found, or None
    earliest = min(extracted_dates) if extracted_dates else None
    return count, earliest, duplicates

def _entry_media_map(db, entries):
    """Attach media lists to entries (timeline rendering)."""
    ids = [e['id'] for e in entries]
    media_by_entry = {}
    if ids:
        placeholders = ','.join('?' * len(ids))
        media_rows = db.execute(
            f'SELECT * FROM media WHERE entry_id IN ({placeholders}) ORDER BY id ASC', ids).fetchall()
        for m in media_rows:
            media_by_entry.setdefault(m['entry_id'], []).append(m)
    return [{'entry': e, 'media': media_by_entry.get(e['id'], [])} for e in entries]


@app.route('/')
def timeline():
    # Private site: browsing requires login (admin or viewer).
    if not is_logged_in():
        return redirect('/login')
    # 首页只渲染首批（默认 50 条），后续由 /api/timeline 无限滚动加载。
    per_page = min(100, max(1, request.args.get('per_page', 50, type=int)))
    db = get_db()
    total = db.execute("SELECT COUNT(*) FROM entries WHERE status='published'").fetchone()[0]
    entries = db.execute("SELECT * FROM entries WHERE status='published' ORDER BY entry_date ASC, id ASC LIMIT ?",
                         (per_page,)).fetchall()
    result = _entry_media_map(db, entries)
    return render_template('timeline.html', entries=result, logged_in=is_logged_in(),
                           is_admin=bool(session.get('auth')),
                           per_page=per_page, total_entries=total)


@app.route('/api/timeline')
def timeline_fragment():
    """无限滚动：返回指定 offset 之后的一批时间线条目（HTML 片段）。"""
    if not is_logged_in():
        return jsonify({'error': 'unauthorized'}), 401
    offset = max(0, request.args.get('offset', 0, type=int))
    limit = min(100, max(1, request.args.get('limit', 50, type=int)))
    db = get_db()
    entries = db.execute("SELECT * FROM entries WHERE status='published' ORDER BY entry_date ASC, id ASC LIMIT ? OFFSET ?",
                         (limit, offset)).fetchall()
    result = _entry_media_map(db, entries)
    return render_template('_timeline_items.html', entries=result, start_index=offset,
                           is_admin=bool(session.get('auth')))

@app.route('/login', methods=['GET','POST'])
def login():
    if request.method == 'POST':
        # Rate limiting (persisted, shared across workers)
        ip = request.remote_addr
        if is_rate_limited(ip):
            app.logger.warning(f'Rate limited login attempt from {ip}')
            return render_template('login.html', error='登录尝试过多，请稍后再试')
        
        # CSRF validation - skip for login page if session doesn't have token yet
        session_token = session.get('csrf_token')
        form_token = request.form.get('csrf_token')
        
        if not form_token or not session_token or not hmac.compare_digest(session_token, form_token):
            app.logger.warning(f'CSRF token invalid from {ip}')
            return render_template('login.html', error='CSRF token 无效，请刷新页面重试')
        
        password = request.form.get('password', '')
        if check_password_hash(ADMIN_PASSWORD_HASH, password):
            # Successful admin login - clear attempts
            clear_login_attempts(ip)
            session.clear()  # Rotate session to prevent session fixation
            session['auth'] = True
            session['role'] = 'admin'
            session.permanent = True  # Session expires after 30 days by default
            app.logger.info(f'Successful admin login from {ip}')
            return redirect('/admin')
        
        if VIEWER_PASSWORD_HASH and check_password_hash(VIEWER_PASSWORD_HASH, password):
            # Successful viewer login - read-only access, no admin rights
            clear_login_attempts(ip)
            session.clear()
            session['role'] = 'viewer'
            session.permanent = True
            app.logger.info(f'Successful viewer login from {ip}')
            return redirect('/')
        
        # Failed login - record attempt
        record_failed_login(ip)
        app.logger.warning(f'Failed login attempt from {ip}')
        return render_template('login.html', error='密码错误')
    return render_template('login.html')

@app.route('/logout', methods=['POST'])
def logout():
    if not validate_csrf():
        return jsonify({'error':'CSRF token 无效'}), 403
    session.pop('auth', None)
    return redirect('/')

@app.route('/admin')
def admin():
    if not session.get('auth'):
        return redirect('/login')
    return render_template('admin.html')

@app.route('/edit/<int:eid>')
def edit_page(eid):
    if not session.get('auth'):
        return redirect('/login')
    db = get_db()
    entry = db.execute('SELECT * FROM entries WHERE id=?', (eid,)).fetchone()
    if not entry:
        return redirect('/')
    media = db.execute('SELECT * FROM media WHERE entry_id=?', (eid,)).fetchall()
    return render_template('edit.html', entry=entry, media=media)

def extract_dates_from_uploads(files):
    """Extract capture dates from uploaded files without creating an entry.

    Each file is saved to a temp file for probing, then its stream is
    rewound so save_uploaded_files() can persist it afterwards.
    """
    import tempfile
    dates = []
    for f in files:
        if not f or not f.filename or not allowed_file(f.filename):
            continue
        fn = secure_filename(f.filename)
        if not fn:
            continue
        ext = fn.rsplit('.', 1)[1].lower()
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=f'.{ext}')
        try:
            f.save(tmp.name)
            d = extract_media_date(tmp.name, ext)
            if d:
                dates.append(d)
        finally:
            tmp.close()
            try:
                os.remove(tmp.name)
            except OSError:
                pass
        try:
            f.stream.seek(0)
        except Exception:
            pass
    return dates

@app.route('/api/entries', methods=['POST'])
def create_entry():
    if not session.get('auth'):
        return jsonify({'error':'unauthorized'}), 401
    
    # CSRF validation
    if not validate_csrf():
        return jsonify({'error':'CSRF token 无效'}), 403
    
    title = request.form.get('title','').strip()
    content = request.form.get('content','').strip()
    entry_date = request.form.get('entry_date','').strip()
    
    # Input validation
    if not title or not content:
        return jsonify({'error':'缺少必填项'}), 400
    
    if len(title) > 200:
        return jsonify({'error':'标题过长（最多200字）'}), 400
    
    if len(content) > 100000:
        return jsonify({'error':'内容过长（最多100000字）'}), 400
    
    files = request.files.getlist('media')
    
    # If no date provided, extract from files BEFORE inserting the entry so
    # it is never published with a placeholder date (and no half-created
    # entry is left behind if something fails).
    if not entry_date and files:
        dates = extract_dates_from_uploads(files)
        if dates:
            entry_date = min(dates)
            app.logger.info(f'Using extracted date: {entry_date}')
    
    if not entry_date:
        entry_date = datetime.now().strftime('%Y-%m-%d')
    
    # Validate date format
    try:
        datetime.strptime(entry_date, '%Y-%m-%d')
    except ValueError:
        return jsonify({'error':'日期格式无效'}), 400
    
    db = get_db()
    try:
        cur = db.execute('INSERT INTO entries (title,content,entry_date) VALUES (?,?,?)',
                         (title, content, entry_date))
        eid = cur.lastrowid
        db.commit()
    except Exception as e:
        app.logger.error(f'Database error creating entry: {e}')
        return jsonify({'error':'数据库错误'}), 500
    
    count, extracted_date, duplicates = save_uploaded_files(eid, files)
    return jsonify({'id':eid, 'success':True, 'entry_date':entry_date,
                    'duplicates':duplicates})

@app.route('/api/extract-date', methods=['POST'])
def extract_date_from_files():
    """Extract dates from uploaded files without creating an entry"""
    if not session.get('auth'):
        return jsonify({'error':'unauthorized'}), 401
    
    # CSRF validation
    if not validate_csrf():
        return jsonify({'error':'CSRF token 无效'}), 403
    
    files = request.files.getlist('media')
    if not files:
        return jsonify({'dates':[]})
    
    extracted_dates = []
    for f in files:
        if not f or not f.filename or not allowed_file(f.filename):
            continue
        
        fn = secure_filename(f.filename)
        if not fn:
            continue
        
        ext = fn.rsplit('.',1)[1].lower() if '.' in fn else ''
        
        # Save file temporarily
        import tempfile
        with tempfile.NamedTemporaryFile(delete=False, suffix=f'.{ext}') as tmp:
            f.save(tmp.name)
            tmp_path = tmp.name
        
        try:
            # Extract date
            media_date = extract_media_date(tmp_path, ext)
            if media_date:
                extracted_dates.append({
                    'filename': f.filename,
                    'date': media_date
                })
        finally:
            # Clean up temp file
            try:
                os.remove(tmp_path)
            except OSError:
                pass
    
    # Return the earliest date if available
    if extracted_dates:
        earliest_date = min(d['date'] for d in extracted_dates)
        return jsonify({
            'dates': extracted_dates,
            'suggested_date': earliest_date
        })
    
    return jsonify({'dates':[], 'suggested_date': None})

@app.route('/api/entries/<int:eid>', methods=['PUT'])
def update_entry(eid):
    if not session.get('auth'):
        return jsonify({'error':'unauthorized'}), 401
    
    # CSRF validation
    if not validate_csrf():
        return jsonify({'error':'CSRF token 无效'}), 403
    
    data = request.get_json()
    title = (data.get('title') or '').strip()
    content = (data.get('content') or '').strip()
    entry_date = (data.get('entry_date') or '').strip()
    
    if not title or not content or not entry_date:
        return jsonify({'error':'缺少必填项'}), 400
    
    # Input validation
    if len(title) > 200:
        return jsonify({'error':'标题过长（最多200字）'}), 400
    
    if len(content) > 100000:
        return jsonify({'error':'内容过长（最多100000字）'}), 400
    
    # Validate date format
    try:
        datetime.strptime(entry_date, '%Y-%m-%d')
    except ValueError:
        return jsonify({'error':'日期格式无效'}), 400
    
    db = get_db()
    try:
        exists = db.execute('SELECT 1 FROM entries WHERE id=?', (eid,)).fetchone()
        if not exists:
            return jsonify({'error':'日记不存在'}), 404
        db.execute('UPDATE entries SET title=?, content=?, entry_date=?, content_auto=0 WHERE id=?',
                   (title, content, entry_date, eid))
        db.commit()
    except Exception as e:
        app.logger.error(f'Database error updating entry {eid}: {e}')
        return jsonify({'error':'数据库错误'}), 500
    
    return jsonify({'success':True})

@app.route('/api/entries/<int:eid>/media', methods=['POST'])
def upload_media(eid):
    if not session.get('auth'):
        return jsonify({'error':'unauthorized'}), 401
    # CSRF validation
    if not validate_csrf():
        return jsonify({'error':'CSRF token 无效'}), 403
    count, _, duplicates = save_uploaded_files(eid, request.files.getlist('media'))
    return jsonify({'success':True, 'uploaded':count, 'duplicates':duplicates})

@app.route('/api/media/<int:mid>', methods=['DELETE'])
def delete_media(mid):
    if not session.get('auth'):
        return jsonify({'error':'unauthorized'}), 401
    
    # CSRF validation
    if not validate_csrf():
        return jsonify({'error':'CSRF token 无效'}), 403
    
    db = get_db()
    try:
        m = db.execute('SELECT * FROM media WHERE id=?', (mid,)).fetchone()
        if m:
            paths = {m['filepath']}
            if m['poster']:
                paths.add(m['poster'])
            base, _ = os.path.splitext(m['filepath'])
            paths.add(base + '_thumb.jpg')
            for rel in paths:
                fpath = os.path.join(app.config['UPLOAD_FOLDER'], rel)
                if os.path.exists(fpath):
                    try:
                        os.remove(fpath)
                    except Exception as e:
                        app.logger.error(f'Error deleting file {fpath}: {e}')
            # Remove preserved original (extension may differ, e.g. HEIC->JPG)
            import glob
            eid_dir = os.path.dirname(m['filepath'])
            base_name = os.path.basename(base)
            for orig in glob.glob(os.path.join(app.config['UPLOAD_FOLDER'],
                                               eid_dir, 'originals', base_name + '.*')):
                try:
                    os.remove(orig)
                except Exception as e:
                    app.logger.error(f'Error deleting original {orig}: {e}')
            db.execute('DELETE FROM media WHERE id=?', (mid,))
            db.commit()
    except Exception as e:
        app.logger.error(f'Database error deleting media {mid}: {e}')
        return jsonify({'error':'数据库错误'}), 500
    
    return jsonify({'success':True})

@app.route('/api/entries/<int:eid>', methods=['DELETE'])
def delete_entry(eid):
    if not session.get('auth'):
        return jsonify({'error':'unauthorized'}), 401
    
    # CSRF validation
    if not validate_csrf():
        return jsonify({'error':'CSRF token 无效'}), 403
    
    db = get_db()
    try:
        # Check if entry exists
        entry = db.execute('SELECT * FROM entries WHERE id=?', (eid,)).fetchone()
        if not entry:
            return jsonify({'error':'日记不存在'}), 404
        
        # Delete files
        edir = os.path.join(app.config['UPLOAD_FOLDER'], str(eid))
        if os.path.isdir(edir):
            try:
                shutil.rmtree(edir, ignore_errors=True)
            except Exception as e:
                app.logger.error(f'Error deleting directory {edir}: {e}')
        
        # Delete from database
        db.execute('DELETE FROM media WHERE entry_id=?', (eid,))
        db.execute('DELETE FROM entries WHERE id=?', (eid,))
        db.commit()
    except Exception as e:
        app.logger.error(f'Database error deleting entry {eid}: {e}')
        return jsonify({'error':'数据库错误'}), 500
    
    return jsonify({'success':True})

@app.route('/uploads/<path:fn>')
def serve_upload(fn):
    if not is_logged_in():
        return redirect('/login')
    # Media of pending/trashed entries is admin-only (docs §5): viewers must
    # never see unreviewed imports. Entry id is the first path segment.
    head = fn.split('/', 1)[0]
    if head.isdigit():
        row = get_db().execute('SELECT status FROM entries WHERE id=?', (head,)).fetchone()
        if row and row['status'] != 'published' and not session.get('auth'):
            return Response('Not Found', status=404)
    return send_from_directory(app.config['UPLOAD_FOLDER'], fn)

# ---- NAS import review (docs/NAS_AUTO_IMPORT.md §9) ----

def _review_media_map(db, entries):
    ids = [e['id'] for e in entries]
    out = {}
    if ids:
        ph = ','.join('?' * len(ids))
        for m in db.execute(f'SELECT * FROM media WHERE entry_id IN ({ph}) ORDER BY id ASC', ids):
            out.setdefault(m['entry_id'], []).append(m)
    return out

@app.route('/admin/review')
def review_page():
    if not session.get('auth'):
        return redirect('/login')
    db = get_db()
    pending = db.execute("SELECT * FROM entries WHERE status='pending' ORDER BY entry_date DESC, id DESC").fetchall()
    trashed = db.execute("SELECT * FROM entries WHERE status='trashed' ORDER BY trashed_at DESC, id DESC").fetchall()
    media_map = _review_media_map(db, list(pending) + list(trashed))
    trash_days = int(os.environ.get('NAS_TRASH_DAYS', '3'))
    trash_items = []
    now = datetime.now()
    for e in trashed:
        remaining = f'{trash_days} 天内'
        try:
            t = datetime.strptime((e['trashed_at'] or '')[:19], '%Y-%m-%d %H:%M:%S')
            left = t + timedelta(days=trash_days) - now
            if left.total_seconds() <= 0:
                remaining = '即将清理'
            else:
                hours = int(left.total_seconds() // 3600)
                remaining = f'{hours // 24} 天 {hours % 24} 小时' if hours >= 24 else f'{max(1, hours)} 小时'
        except ValueError:
            pass
        trash_items.append({'entry': e, 'remaining': remaining})
    return render_template('review.html', pending=pending, trash_items=trash_items,
                           media_map=media_map, trash_days=trash_days, now=now)

def _review_action(eid, action):
    if not session.get('auth'):
        return jsonify({'error': 'unauthorized'}), 401
    if not validate_csrf():
        return jsonify({'error': 'CSRF token 无效'}), 403
    db = get_db()
    e = db.execute('SELECT * FROM entries WHERE id=?', (eid,)).fetchone()
    if not e:
        return jsonify({'error': '条目不存在'}), 404
    if action == 'approve' and e['status'] in ('pending', 'trashed'):
        db.execute("UPDATE entries SET status='published', trashed_at=NULL WHERE id=?", (eid,))
    elif action == 'reject' and e['status'] == 'pending':
        db.execute("UPDATE entries SET status='trashed', trashed_at=? WHERE id=?",
                   (datetime.now().strftime('%Y-%m-%d %H:%M:%S'), eid))
    elif action == 'restore' and e['status'] == 'trashed':
        db.execute("UPDATE entries SET status='pending', trashed_at=NULL WHERE id=?", (eid,))
    else:
        return jsonify({'error': '当前状态不允许该操作'}), 400
    db.commit()
    app.logger.info(f'Review {action}: entry {eid}')
    return jsonify({'success': True})

@app.route('/api/review/<int:eid>/approve', methods=['POST'])
def review_approve(eid):
    return _review_action(eid, 'approve')

@app.route('/api/review/<int:eid>/reject', methods=['POST'])
def review_reject(eid):
    return _review_action(eid, 'reject')

@app.route('/api/review/<int:eid>/restore', methods=['POST'])
def review_restore(eid):
    return _review_action(eid, 'restore')


def resolve_place(db, paths):
    """地点线（docs §13.1/13.2）：从当天照片提取 GPS，聚类取主地点，
    逆地理编码（带 nas_geo_cache 缓存）。Returns 中文地名 str（可为空串）。"""
    from collections import Counter
    coords = []
    for p in paths:
        g = extract_gps(p)
        if g:
            coords.append(g)
    if not coords:
        return ''
    counter = Counter(grid_key(lat, lon) for lat, lon in coords)
    places = []
    for key, _ in counter.most_common(2):
        row = db.execute('SELECT place FROM nas_geo_cache WHERE geo_key=?',
                         (key,)).fetchone()
        if row and row['place']:
            places.append(row['place'])
            continue
        try:
            lat, lon = map(float, key.split(','))
        except ValueError:
            continue
        place = reverse_geocode(lat, lon)
        if place:
            db.execute('INSERT OR REPLACE INTO nas_geo_cache (geo_key, place) VALUES (?,?)',
                       (key, place))
            db.commit()
            places.append(place)
    # 去重、保序
    seen = set()
    out = []
    for p in places:
        if p not in seen:
            seen.add(p)
            out.append(p)
    return '、'.join(out)


@app.route('/api/review/<int:eid>/edit', methods=['POST'])
def review_edit(eid):
    """审核页内联编辑：保存标题+正文，手动编辑后 content_auto=0（docs §13.5）。"""
    if not session.get('auth'):
        return jsonify({'error': 'unauthorized'}), 401
    if not validate_csrf():
        return jsonify({'error': 'CSRF token 无效'}), 403
    db = get_db()
    e = db.execute('SELECT * FROM entries WHERE id=?', (eid,)).fetchone()
    if not e:
        return jsonify({'error': '条目不存在'}), 404
    data = request.get_json() or {}
    title = (data.get('title') or '').strip()
    content = (data.get('content') or '').strip()
    if not title or not content:
        return jsonify({'error': '标题和内容不能为空'}), 400
    db.execute('UPDATE entries SET title=?, content=?, content_auto=0 WHERE id=?',
               (title, content, eid))
    db.commit()
    app.logger.info(f'Review edit: entry {eid}')
    return jsonify({'success': True})


@app.route('/api/review/<int:eid>/summarize', methods=['POST'])
def review_summarize(eid):
    """为待审核条目重新生成情景总结（docs §13.5）。"""
    if not session.get('auth'):
        return jsonify({'error': 'unauthorized'}), 401
    if not validate_csrf():
        return jsonify({'error': 'CSRF token 无效'}), 403
    db = get_db()
    e = db.execute('SELECT * FROM entries WHERE id=?', (eid,)).fetchone()
    if not e:
        return jsonify({'error': '条目不存在'}), 404
    media = db.execute('SELECT filepath FROM media WHERE entry_id=? ORDER BY id',
                       (eid,)).fetchall()
    paths = [os.path.join(app.config['UPLOAD_FOLDER'], m['filepath']) for m in media]
    place = resolve_place(db, paths)
    result = generate_summary(paths, e['entry_date'], place=place)
    if not result:
        return jsonify({'error': '总结生成失败，请检查网关配置或稍后重试'}), 502
    title, content = result
    db.execute('UPDATE entries SET title=?, content=?, content_auto=1 WHERE id=?',
               (title, content, eid))
    db.commit()
    app.logger.info(f'Review summarize: entry {eid}')
    return jsonify({'success': True, 'title': title, 'content': content})

@app.route('/api/review/approve-batch', methods=['POST'])
def review_approve_batch():
    if not session.get('auth'):
        return jsonify({'error': 'unauthorized'}), 401
    if not validate_csrf():
        return jsonify({'error': 'CSRF token 无效'}), 403
    ids = (request.get_json() or {}).get('ids') or []
    if not isinstance(ids, list) or not all(isinstance(i, int) for i in ids):
        return jsonify({'error': '参数无效'}), 400
    db = get_db()
    n = 0
    for eid in ids:
        cur = db.execute("UPDATE entries SET status='published', trashed_at=NULL "
                         "WHERE id=? AND status IN ('pending','trashed')", (eid,))
        n += cur.rowcount
    db.commit()
    return jsonify({'success': True, 'approved': n})

NAS_SETTING_DEFAULTS = {
    'FACE_THRESHOLD': '0.40',
    'MAX_PHOTOS': '9',
    'PHASH_THRESHOLD': '10',
    'TRASH_DAYS': '3',
    'MIN_FILE_SIZE': '51200',
}


def _nas_ref_dir():
    return os.path.join(os.path.dirname(app.config['UPLOAD_FOLDER']), 'nas-refs')


@app.route('/admin/nas')
def nas_admin():
    """NAS 同步管理页（docs §9.2，M3）。"""
    if not session.get('auth'):
        return redirect('/login')
    db = get_db()
    state = db.execute('SELECT * FROM nas_sync_state WHERE id=1').fetchone()
    refs = db.execute('SELECT * FROM nas_face_refs ORDER BY id DESC').fetchall()
    ref_queue = db.execute('SELECT * FROM nas_ref_queue ORDER BY id DESC LIMIT 20').fetchall()
    settings_rows = db.execute('SELECT * FROM nas_settings').fetchall()
    settings = {}
    for k, d in NAS_SETTING_DEFAULTS.items():
        row = next((s for s in settings_rows if s['key'] == k), None)
        settings[k] = row['value'] if row else d
    logs = db.execute('SELECT * FROM nas_import_log ORDER BY id DESC LIMIT 100').fetchall()
    unclassified = {}
    for action in ('no_date', 'no_face', 'not_child'):
        unclassified[action] = db.execute(
            'SELECT COUNT(*) FROM nas_import_log WHERE action=?', (action,)).fetchone()[0]
    return render_template('nas_admin.html', state=state, refs=refs, ref_queue=ref_queue,
                           settings=settings, defaults=NAS_SETTING_DEFAULTS,
                           logs=logs, unclassified=unclassified)


@app.route('/api/nas/trigger', methods=['POST'])
def nas_trigger():
    if not session.get('auth'):
        return jsonify({'error': 'unauthorized'}), 401
    if not validate_csrf():
        return jsonify({'error': 'CSRF token 无效'}), 403
    db = get_db()
    db.execute('INSERT OR IGNORE INTO nas_sync_state (id) VALUES (1)')
    db.execute("UPDATE nas_sync_state SET manual_trigger=1 WHERE id=1")
    db.commit()
    return jsonify({'success': True})


@app.route('/api/nas/settings', methods=['POST'])
def nas_update_settings():
    if not session.get('auth'):
        return jsonify({'error': 'unauthorized'}), 401
    if not validate_csrf():
        return jsonify({'error': 'CSRF token 无效'}), 403
    db = get_db()
    data = request.get_json() or {}
    for key in NAS_SETTING_DEFAULTS:
        if key in data and data[key] is not None:
            db.execute('INSERT OR REPLACE INTO nas_settings (key, value) VALUES (?,?)',
                       (key, str(data[key]).strip()))
    db.commit()
    return jsonify({'success': True})


@app.route('/api/nas/refs', methods=['POST'])
def nas_add_ref():
    if not session.get('auth'):
        return jsonify({'error': 'unauthorized'}), 401
    if not validate_csrf():
        return jsonify({'error': 'CSRF token 无效'}), 403
    f = request.files.get('ref')
    if not f or not f.filename:
        return jsonify({'error': '请选择基准照'}), 400
    fn = secure_filename(f.filename) or 'ref.jpg'
    if not allowed_file(fn):
        return jsonify({'error': '不支持的文件类型'}), 400
    refdir = _nas_ref_dir()
    os.makedirs(refdir, exist_ok=True)
    ts = datetime.now().strftime('%Y%m%d%H%M%S%f')
    path = os.path.join(refdir, f'{ts}_{fn}')
    f.save(path)
    db = get_db()
    db.execute('INSERT INTO nas_ref_queue (path, label) VALUES (?,?)', (path, fn))
    db.execute('INSERT OR IGNORE INTO nas_sync_state (id) VALUES (1)')
    db.execute('UPDATE nas_sync_state SET manual_trigger=1 WHERE id=1')
    db.commit()
    return jsonify({'success': True})


@app.route('/api/nas/refs/<int:rid>', methods=['DELETE'])
def nas_delete_ref(rid):
    if not session.get('auth'):
        return jsonify({'error': 'unauthorized'}), 401
    if not validate_csrf():
        return jsonify({'error': 'CSRF token 无效'}), 403
    db = get_db()
    db.execute('DELETE FROM nas_face_refs WHERE id=?', (rid,))
    db.commit()
    return jsonify({'success': True})


@app.route('/api/nas/reset-cache', methods=['POST'])
def nas_reset_cache():
    """清空人脸缓存 + 强制全量重算（docs §M5：基准照更新批量重算）。"""
    if not session.get('auth'):
        return jsonify({'error': 'unauthorized'}), 401
    if not validate_csrf():
        return jsonify({'error': 'CSRF token 无效'}), 403
    db = get_db()
    db.execute('DELETE FROM nas_face_cache')
    # no_date/failed 也可能因 ffprobe/抽帧超时（慢挂载）而误判，一并清除重试。
    db.execute("DELETE FROM nas_import_log WHERE action IN ('no_face','not_child','no_date','failed')")
    db.execute('INSERT OR IGNORE INTO nas_sync_state (id) VALUES (1)')
    db.execute("UPDATE nas_sync_state SET cursor='', last_full_scan_at=NULL, manual_trigger=1 WHERE id=1")
    db.commit()
    app.logger.info('NAS face cache reset (full re-scan triggered)')
    return jsonify({'success': True})


@app.context_processor
def inject_pending_count():
    """Admin nav badge: number of entries awaiting review."""
    if not session.get('auth'):
        return {'pending_count': 0}
    try:
        n = get_db().execute("SELECT COUNT(*) FROM entries WHERE status='pending'").fetchone()[0]
        return {'pending_count': n}
    except Exception:
        return {'pending_count': 0}

@app.route('/robots.txt')
def robots():
    # Keep the private diary out of search engines (paired with X-Robots-Tag).
    return Response('User-agent: *\nDisallow: /\n', mimetype='text/plain')

@app.after_request
def add_security_headers(response):
    # Security headers
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'SAMEORIGIN'
    response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
    # Private site: never index anything (pages, uploads, API)
    response.headers['X-Robots-Tag'] = 'noindex, nofollow, noarchive'
    
    # Content Security Policy: scripts require a per-request nonce (no
    # unsafe-inline); styles keep unsafe-inline for inline style attributes.
    nonce = getattr(g, 'csp_nonce', '')
    csp = (
        "default-src 'self'; "
        f"script-src 'self' 'nonce-{nonce}'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; "
        "media-src 'self' blob:; "
        "font-src 'self'; "
        "connect-src 'self'; "
        "frame-ancestors 'self'"
    )
    response.headers['Content-Security-Policy'] = csp
    
    # HSTS - enforce HTTPS (only if request is secure)
    if request.is_secure:
        response.headers['Strict-Transport-Security'] = 'max-age=31536000; includeSubDomains'
    
    # Disable caching for API endpoints
    if request.path.startswith('/api/'):
        response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'
    
    # Add caching for images and static files (7 days)
    if request.path.startswith('/uploads/') or request.path.startswith('/static/'):
        response.headers['Cache-Control'] = 'public, max-age=604800'
    
    return response

# Ensure schema exists and recover interrupted video conversions even when
# served by gunicorn (which imports the module without running __main__).
# The NAS sync worker imports this module too; it sets NAS_SYNC_WORKER=1 so
# recovery threads are not spawned inside the worker (docs §6).
init_db()
if not os.environ.get('NAS_SYNC_WORKER'):
    recover_pending_conversions()

if __name__ == '__main__':
    os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
    app.run(host='0.0.0.0', port=5000, debug=False)

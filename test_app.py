#!/usr/bin/env python3
"""
Unit tests for Child Diary application.
Run with: python -m unittest discover -v   (or: pytest)
"""

import os
import sys
import json
import sqlite3
import tempfile
import shutil
from datetime import datetime
from unittest import TestCase, main as unittest_main

# Add parent directory to path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# The app ships without a default admin password, so set one for the test suite.
from werkzeug.security import generate_password_hash
os.environ['ADMIN_PASSWORD_HASH'] = generate_password_hash('test-password')
os.environ['VIEWER_PASSWORD_HASH'] = generate_password_hash('viewer-password')
os.environ['SECRET_KEY'] = 'test-secret-key'

from app import app, init_db, get_db, validate_file_content, allowed_file

class BaseTestCase(TestCase):
    """Base test case with setup and teardown."""
    
    def setUp(self):
        """Set up test fixtures."""
        self.db_fd, self.db_path = tempfile.mkstemp(suffix='.db')
        self.upload_dir = tempfile.mkdtemp()
        
        # Configure app for testing
        app.config['DATABASE'] = self.db_path
        app.config['UPLOAD_FOLDER'] = self.upload_dir
        app.config['TESTING'] = True
        
        # Initialize database
        init_db()
        
        # Clear rate limiting (persisted table)
        db = get_db()
        db.execute('DELETE FROM login_attempts')
        db.commit()
        
        self.app = app.test_client()
        self.app_context = app.app_context()
        self.app_context.push()
    
    def tearDown(self):
        """Clean up test fixtures."""
        self.app_context.pop()
        os.close(self.db_fd)
        os.unlink(self.db_path)
        shutil.rmtree(self.upload_dir)
    
    def login(self, password='test-password'):
        """Helper to login."""
        # First get the login page to establish session and get CSRF token
        response = self.app.get('/login')
        import re
        match = re.search(b'name="csrf_token" value="([^"]+)"', response.data)
        csrf_token = match.group(1).decode() if match else 'test-csrf-token'
        return self.app.post('/login', data={
            'password': password,
            'csrf_token': csrf_token
        }, follow_redirects=True)
    
    def create_entry(self, title='Test Entry', content='Test content', entry_date='2024-01-01'):
        """Helper to create a diary entry."""
        # Get CSRF token from admin page
        response = self.app.get('/admin')
        import re
        match = re.search(b'id="csrfToken" value="([^"]+)"', response.data)
        csrf_token = match.group(1).decode() if match else 'test-csrf-token'
        return self.app.post('/api/entries', data={
            'title': title,
            'content': content,
            'entry_date': entry_date,
            'csrf_token': csrf_token
        }, content_type='multipart/form-data')

class TestOutputEscaping(BaseTestCase):
    """XSS must be prevented by output escaping, not input sanitization."""

    def test_script_tag_escaped_in_timeline(self):
        """Stored script tags render escaped, never executable."""
        self.login()
        malicious = '<script>alert("xss")</script>Hello'
        resp = self.create_entry(title='T', content=malicious)
        self.assertEqual(resp.status_code, 200)
        page = self.app.get('/').data.decode()
        self.assertNotIn('<script>alert', page)
        self.assertIn('&lt;script&gt;', page)

    def test_event_handler_escaped_in_timeline(self):
        """Event-handler payloads render escaped."""
        self.login()
        resp = self.create_entry(title='T', content='<img src="x" onerror="alert(1)">')
        self.assertEqual(resp.status_code, 200)
        page = self.app.get('/').data.decode()
        self.assertNotIn('onerror="alert(1)"', page)
        self.assertIn('&lt;img', page)

    def test_legitimate_angle_brackets_preserved(self):
        """Normal text with angle brackets is stored verbatim (no data loss)."""
        self.login()
        text = '宝宝今天说 "1 < 2"，还写了 <3 符号'
        resp = self.create_entry(title='T', content=text)
        self.assertEqual(resp.status_code, 200)
        db = get_db()
        row = db.execute('SELECT content FROM entries').fetchone()
        self.assertEqual(row['content'], text)

    def test_title_escaped_in_timeline(self):
        """Titles are autoescaped too."""
        self.login()
        resp = self.create_entry(title='<b>bold</b>', content='c')
        self.assertEqual(resp.status_code, 200)
        page = self.app.get('/').data.decode()
        self.assertNotIn('<h3><b>bold</b></h3>', page)
        self.assertIn('&lt;b&gt;', page)

class TestFileValidation(BaseTestCase):
    """Test file validation."""
    
    def test_validate_png(self):
        """Test PNG file validation."""
        png_header = b'\x89PNG\r\n\x1a\n' + b'\x00' * 24
        self.assertTrue(validate_file_content(png_header, 'png'))
    
    def test_validate_jpg(self):
        """Test JPEG file validation."""
        jpg_header = b'\xff\xd8\xff' + b'\x00' * 29
        self.assertTrue(validate_file_content(jpg_header, 'jpg'))
    
    def test_validate_gif(self):
        """Test GIF file validation."""
        gif_header = b'GIF89a' + b'\x00' * 26
        self.assertTrue(validate_file_content(gif_header, 'gif'))
    
    def test_validate_invalid_png(self):
        """Test invalid PNG detection."""
        fake_png = b'NOT_A_PNG' + b'\x00' * 23
        self.assertFalse(validate_file_content(fake_png, 'png'))
    
    def test_allowed_file(self):
        """Test allowed file extensions."""
        self.assertTrue(allowed_file('photo.jpg'))
        self.assertTrue(allowed_file('video.mp4'))
        self.assertFalse(allowed_file('script.exe'))
        self.assertFalse(allowed_file('noextension'))

class TestRoutes(BaseTestCase):
    """Test application routes."""
    
    def test_index_page(self):
        """Index requires login; loads for logged-in users."""
        response = self.app.get('/')
        self.assertEqual(response.status_code, 302)  # private site -> /login
        self.login()
        response = self.app.get('/')
        self.assertEqual(response.status_code, 200)
        self.assertIn('小宝的成长日记', response.data.decode())
    
    def test_login_page(self):
        """Test login page loads."""
        response = self.app.get('/login')
        self.assertEqual(response.status_code, 200)
        self.assertIn('管理密码', response.data.decode())
    
    def test_admin_requires_login(self):
        """Test admin page requires authentication."""
        response = self.app.get('/admin')
        self.assertEqual(response.status_code, 302)  # Redirect to login
    
    def test_login_success(self):
        """Test successful login."""
        response = self.login('test-password')
        self.assertEqual(response.status_code, 200)
        self.assertIn('写日记', response.data.decode())
    
    def test_login_failure(self):
        """Test failed login."""
        response = self.login('wrong_password123')
        self.assertEqual(response.status_code, 200)
        self.assertIn('密码错误', response.data.decode())

class TestAPI(BaseTestCase):
    """Test API endpoints."""
    
    def test_create_entry_requires_auth(self):
        """Test that creating entry requires authentication."""
        response = self.create_entry()
        self.assertEqual(response.status_code, 401)
    
    def test_create_entry(self):
        """Test creating a diary entry."""
        self.login()
        response = self.create_entry()
        data = json.loads(response.data)
        self.assertTrue(data['success'])
        self.assertIn('id', data)
    
    def test_create_entry_validation(self):
        """Test entry creation validation."""
        self.login()
        
        # Get CSRF token from admin page
        resp = self.app.get('/admin')
        import re
        match = re.search(b'id="csrfToken" value="([^"]+)"', resp.data)
        csrf_token = match.group(1).decode() if match else 'test-csrf-token'
        
        # Missing title
        response = self.app.post('/api/entries', data={
            'content': 'Test content',
            'entry_date': '2024-01-01',
            'csrf_token': csrf_token
        }, content_type='multipart/form-data')
        self.assertEqual(response.status_code, 400)
        
        # Invalid date
        response = self.app.post('/api/entries', data={
            'title': 'Test',
            'content': 'Test content',
            'entry_date': 'invalid-date',
            'csrf_token': csrf_token
        }, content_type='multipart/form-data')
        self.assertEqual(response.status_code, 400)
    
    def test_update_entry(self):
        """Test updating a diary entry."""
        self.login()
        
        # Create entry
        response = self.create_entry()
        entry_id = json.loads(response.data)['id']
        
        # Get CSRF token from admin page
        resp = self.app.get('/admin')
        import re
        match = re.search(b'id="csrfToken" value="([^"]+)"', resp.data)
        csrf_token = match.group(1).decode() if match else 'test-csrf-token'
        
        # Update entry
        response = self.app.put(f'/api/entries/{entry_id}',
            data=json.dumps({
                'title': 'Updated Title',
                'content': 'Updated content',
                'entry_date': '2024-01-02',
                'csrf_token': csrf_token
            }),
            content_type='application/json')
        
        data = json.loads(response.data)
        self.assertTrue(data['success'])
    
    def test_delete_entry(self):
        """Test deleting a diary entry."""
        self.login()
        
        # Create entry
        response = self.create_entry()
        entry_id = json.loads(response.data)['id']
        
        # Get CSRF token from admin page
        resp = self.app.get('/admin')
        import re
        match = re.search(b'id="csrfToken" value="([^"]+)"', resp.data)
        csrf_token = match.group(1).decode() if match else 'test-csrf-token'
        
        # Delete entry
        response = self.app.delete(f'/api/entries/{entry_id}',
            data=json.dumps({'csrf_token': csrf_token}),
            content_type='application/json')
        data = json.loads(response.data)
        self.assertTrue(data['success'])

class TestTimelineScroll(BaseTestCase):
    """Timeline infinite scroll: first batch + /api/timeline fragments."""

    def _seed(self, n=25):
        self.login()
        for i in range(n):
            self.create_entry(title=f'Entry {i}', content=f'Content {i}',
                              entry_date=f'2024-01-{i+1:02d}')

    def test_first_batch_respects_per_page(self):
        self._seed(25)
        p1 = self.app.get('/?per_page=10').data.decode()
        self.assertEqual(p1.count('<h3>'), 10)
        self.assertIn('Entry 0', p1)
        self.assertNotIn('Entry 10<', p1)
        # 不再有翻页导航
        self.assertNotIn('class="pagination"', p1)

    def test_fragment_loads_next_batch(self):
        self._seed(25)
        frag = self.app.get('/api/timeline?offset=10&limit=10').data.decode()
        self.assertEqual(frag.count('<h3>'), 10)
        self.assertIn('Entry 10', frag)
        self.assertNotIn('Entry 0', frag)
        # 片段不是完整页面骨架
        self.assertNotIn('<html', frag)

    def test_fragment_last_partial_batch(self):
        self._seed(25)
        frag = self.app.get('/api/timeline?offset=20&limit=10').data.decode()
        self.assertEqual(frag.count('<h3>'), 5)
        self.assertIn('Entry 24', frag)

    def test_single_batch_has_no_nav(self):
        self._seed(5)
        page = self.app.get('/').data.decode()
        self.assertEqual(page.count('<h3>'), 5)
        self.assertNotIn('class="pagination"', page)

    def test_per_page_capped_at_100(self):
        self._seed(5)
        page = self.app.get('/?per_page=9999').data.decode()
        self.assertEqual(page.count('<h3>'), 5)

    def test_invalid_params_fall_back(self):
        self._seed(5)
        resp = self.app.get('/?per_page=xyz')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data.decode().count('<h3>'), 5)
        frag = self.app.get('/api/timeline?offset=abc&limit=xyz').data.decode()
        self.assertEqual(frag.count('<h3>'), 5)

class TestSecurityHeaders(BaseTestCase):
    """Test security headers."""
    
    def test_security_headers(self):
        """Test that security headers are present."""
        response = self.app.get('/')
        
        self.assertIn('X-Content-Type-Options', response.headers)
        self.assertEqual(response.headers['X-Content-Type-Options'], 'nosniff')
        
        self.assertIn('X-Frame-Options', response.headers)
        self.assertEqual(response.headers['X-Frame-Options'], 'SAMEORIGIN')
        
        self.assertIn('Content-Security-Policy', response.headers)

class TestDatabase(BaseTestCase):
    """Test database operations."""
    
    def test_database_initialization(self):
        """Test database tables are created."""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        
        # Check tables exist
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = [row[0] for row in cursor.fetchall()]
        
        self.assertIn('entries', tables)
        self.assertIn('media', tables)
        
        conn.close()
    
    def test_wal_mode_and_busy_timeout(self):
        """Connections use WAL journal mode and a busy timeout."""
        from app import get_db
        db = get_db()
        mode = db.execute('PRAGMA journal_mode').fetchone()[0]
        timeout = db.execute('PRAGMA busy_timeout').fetchone()[0]
        self.assertEqual(mode.lower(), 'wal')
        self.assertGreaterEqual(timeout, 5000)

    def test_database_indexes(self):
        """Test database indexes are created."""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        
        # Check indexes
        cursor.execute("SELECT name FROM sqlite_master WHERE type='index'")
        indexes = [row[0] for row in cursor.fetchall()]
        
        self.assertIn('idx_entries_entry_date', indexes)
        self.assertIn('idx_media_entry_id', indexes)
        
        conn.close()

class TestExifDateExtraction(BaseTestCase):
    """Test EXIF capture-date extraction (DateTimeOriginal lives in Exif sub-IFD)."""

    def _make_jpeg(self, top_datetime=None, original=None, digitized=None):
        """Create a JPEG with optional EXIF date tags."""
        from PIL import Image
        img = Image.new('RGB', (10, 10), 'red')
        exif = img.getexif()
        if top_datetime:
            exif[306] = top_datetime
        ifd = exif.get_ifd(0x8769)
        if original:
            ifd[36867] = original
        if digitized:
            ifd[36868] = digitized
        fd, path = tempfile.mkstemp(suffix='.jpg')
        os.close(fd)
        img.save(path, exif=exif)
        self.addCleanup(os.remove, path)
        return path

    def test_datetime_original_in_sub_ifd(self):
        """DateTimeOriginal (36867) in Exif sub-IFD must be found."""
        from app import extract_image_date
        path = self._make_jpeg(original='2024:05:01 10:30:00')
        self.assertEqual(extract_image_date(path), '2024-05-01')

    def test_original_preferred_over_datetime(self):
        """DateTimeOriginal takes priority over top-level DateTime (306)."""
        from app import extract_image_date
        path = self._make_jpeg(top_datetime='2023:01:01 00:00:00',
                               original='2024:05:01 10:30:00')
        self.assertEqual(extract_image_date(path), '2024-05-01')

    def test_digitized_fallback(self):
        """DateTimeDigitized (36868) used when DateTimeOriginal missing."""
        from app import extract_image_date
        path = self._make_jpeg(digitized='2022:08:15 09:00:00')
        self.assertEqual(extract_image_date(path), '2022-08-15')

    def test_top_level_datetime_fallback(self):
        """Top-level DateTime (306) used when sub-IFD tags missing."""
        from app import extract_image_date
        path = self._make_jpeg(top_datetime='2021:12:31 23:59:59')
        self.assertEqual(extract_image_date(path), '2021-12-31')

    def test_invalid_date_falls_through(self):
        """Malformed DateTimeOriginal falls back to next candidate."""
        from app import extract_image_date
        path = self._make_jpeg(original='not-a-date',
                               top_datetime='2020:06:01 08:00:00')
        self.assertEqual(extract_image_date(path), '2020-06-01')

    def test_no_exif_returns_none_or_fallback(self):
        """Image without EXIF must not crash."""
        from app import extract_image_date
        from PIL import Image
        fd, path = tempfile.mkstemp(suffix='.jpg')
        os.close(fd)
        Image.new('RGB', (10, 10)).save(path)
        self.addCleanup(os.remove, path)
        result = extract_image_date(path)  # may fall back to ctime; must not raise
        self.assertTrue(result is None or isinstance(result, str))


class TestVideoConversion(BaseTestCase):
    """Video conversion status machine: pending -> ready | failed, restart recovery."""

    MOV_BYTES = b'\x00\x00\x00\x14ftypqt  ' + b'\x00' * 24  # valid 'ftyp qt  ' header

    def _make_entry(self):
        db = get_db()
        cur = db.execute("INSERT INTO entries (title,content,entry_date) VALUES ('t','c','2024-01-01')")
        eid = cur.lastrowid
        db.commit()
        return eid

    def _add_media(self, eid, filepath, status='pending'):
        db = get_db()
        cur = db.execute('INSERT INTO media (entry_id,filename,filepath,media_type,poster,status) '
                         'VALUES (?,?,?,?,?,?)', (eid, 'v.mov', filepath, 'video', '', status))
        mid = cur.lastrowid
        db.commit()
        return mid

    def _media_row(self, mid):
        db = get_db()
        row = db.execute('SELECT * FROM media WHERE id=?', (mid,)).fetchone()
        return row

    def test_status_column_defaults_ready(self):
        eid = self._make_entry()
        db = get_db()
        cur = db.execute('INSERT INTO media (entry_id,filename,filepath,media_type) '
                         'VALUES (?,?,?,?)', (eid, 'a.jpg', f'{eid}/a.jpg', 'image'))
        mid = cur.lastrowid
        db.commit()
        self.assertEqual(self._media_row(mid)['status'], 'ready')

    def test_migration_adds_status_to_old_schema(self):
        """init_db migrates pre-existing databases without status column."""
        fd, old_path = tempfile.mkstemp(suffix='.db')
        os.close(fd)
        self.addCleanup(os.remove, old_path)
        conn = sqlite3.connect(old_path)
        conn.execute('''CREATE TABLE media (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            entry_id INTEGER NOT NULL, filename TEXT NOT NULL,
            filepath TEXT NOT NULL, media_type TEXT NOT NULL,
            poster TEXT DEFAULT '')''')
        conn.execute("INSERT INTO media (entry_id,filename,filepath,media_type) VALUES (1,'v','1/v.mov','video')")
        conn.commit(); conn.close()
        old_db = app.config['DATABASE']
        app.config['DATABASE'] = old_path
        try:
            init_db()
            conn = sqlite3.connect(old_path)
            cols = [r[1] for r in conn.execute('PRAGMA table_info(media)')]
            status = conn.execute('SELECT status FROM media').fetchone()[0]
            conn.close()
            self.assertIn('status', cols)
            self.assertEqual(status, 'ready')
        finally:
            app.config['DATABASE'] = old_db

    def test_mov_upload_marks_pending_pointing_at_original(self):
        """MOV upload inserts a pending row whose filepath exists on disk."""
        from io import BytesIO
        from unittest.mock import patch
        self.login()
        with patch('app.convert_video_async'):
            resp = self.create_entry_with_file('clip.mov', BytesIO(self.MOV_BYTES))
        self.assertEqual(resp.status_code, 200)
        eid = resp.get_json()['id']
        db = get_db()
        row = db.execute('SELECT * FROM media WHERE entry_id=?', (eid,)).fetchone()
        self.assertEqual(row['status'], 'pending')
        self.assertTrue(row['filepath'].endswith('.mov'))
        self.assertTrue(os.path.exists(os.path.join(self.upload_dir, row['filepath'])))

    def create_entry_with_file(self, filename, stream):
        response = self.app.get('/admin')
        import re
        match = re.search(b'id="csrfToken" value="([^"]+)"', response.data)
        csrf_token = match.group(1).decode() if match else 'test-csrf-token'
        return self.app.post('/api/entries', data={
            'title': 'T', 'content': 'C', 'entry_date': '2024-01-01',
            'csrf_token': csrf_token, 'media': (stream, filename)
        }, content_type='multipart/form-data')

    def test_convert_success_updates_record(self):
        from unittest.mock import patch
        eid = self._make_entry()
        edir = os.path.join(self.upload_dir, str(eid))
        os.makedirs(edir, exist_ok=True)
        src = os.path.join(edir, 'v.mov')
        mp4 = os.path.join(edir, 'v.mp4')
        with open(src, 'wb') as f:
            f.write(self.MOV_BYTES)
        mid = self._add_media(eid, f'{eid}/v.mov')

        def fake_convert(s, m):
            open(m, 'wb').write(b'mp4data')
            os.remove(s)
            return True

        with patch('app.convert_video', side_effect=fake_convert), \
             patch('app.generate_thumb', return_value=False):
            from app import convert_video_async
            convert_video_async(src, mp4, self.db_path, mid)
        row = self._media_row(mid)
        self.assertEqual(row['status'], 'ready')
        self.assertEqual(row['filepath'], f'{eid}/v.mp4')
        self.assertFalse(os.path.exists(src))

    def test_convert_failure_keeps_original(self):
        from unittest.mock import patch
        eid = self._make_entry()
        edir = os.path.join(self.upload_dir, str(eid))
        os.makedirs(edir, exist_ok=True)
        src = os.path.join(edir, 'v.mov')
        with open(src, 'wb') as f:
            f.write(self.MOV_BYTES)
        mid = self._add_media(eid, f'{eid}/v.mov')
        with patch('app.convert_video', return_value=False):
            from app import convert_video_async
            convert_video_async(src, os.path.join(edir, 'v.mp4'), self.db_path, mid)
        row = self._media_row(mid)
        self.assertEqual(row['status'], 'failed')
        self.assertEqual(row['filepath'], f'{eid}/v.mov')  # still points at a real file
        self.assertTrue(os.path.exists(src))

    def test_recovery_requeues_pending_with_source(self):
        from unittest.mock import patch
        from app import recover_pending_conversions
        eid = self._make_entry()
        edir = os.path.join(self.upload_dir, str(eid))
        os.makedirs(edir, exist_ok=True)
        with open(os.path.join(edir, 'v.mov'), 'wb') as f:
            f.write(self.MOV_BYTES)
        mid = self._add_media(eid, f'{eid}/v.mov')

        class SyncThread:
            def __init__(self, target=None, args=(), daemon=None):
                self.target, self.args = target, args
            def start(self):
                self.target(*self.args)

        with patch('app.threading.Thread', SyncThread), \
             patch('app.convert_video_async') as conv:
            recover_pending_conversions()
        conv.assert_called_once()
        args = conv.call_args[0]
        self.assertEqual(args[3], mid)
        self.assertTrue(args[0].endswith('v.mov'))
        self.assertTrue(args[1].endswith('v.mp4'))

    def test_recovery_finalizes_when_mp4_already_exists(self):
        from unittest.mock import patch
        from app import recover_pending_conversions
        eid = self._make_entry()
        edir = os.path.join(self.upload_dir, str(eid))
        os.makedirs(edir, exist_ok=True)
        with open(os.path.join(edir, 'v.mp4'), 'wb') as f:
            f.write(b'mp4data')  # src gone, mp4 present
        mid = self._add_media(eid, f'{eid}/v.mov')
        with patch('app.generate_thumb', return_value=False):
            recover_pending_conversions()
        row = self._media_row(mid)
        self.assertEqual(row['status'], 'ready')
        self.assertEqual(row['filepath'], f'{eid}/v.mp4')

    def test_recovery_marks_failed_when_files_missing(self):
        from app import recover_pending_conversions
        eid = self._make_entry()
        mid = self._add_media(eid, f'{eid}/ghost.mov')  # neither src nor mp4 exists
        recover_pending_conversions()
        self.assertEqual(self._media_row(mid)['status'], 'failed')


class TestRateLimit(BaseTestCase):
    """Login rate limiting persisted in SQLite (multi-worker safe)."""

    def _post_password(self, password):
        resp = self.app.get('/login')
        import re
        match = re.search(b'name="csrf_token" value="([^"]+)"', resp.data)
        token = match.group(1).decode() if match else ''
        return self.app.post('/login', data={'password': password, 'csrf_token': token})

    def test_lockout_after_max_attempts(self):
        for _ in range(5):
            resp = self._post_password('wrong')
            self.assertIn('密码错误', resp.data.decode())
        # 6th attempt blocked even with the correct password
        resp = self._post_password('test-password')
        self.assertIn('登录尝试过多', resp.data.decode())

    def test_success_clears_attempts(self):
        for _ in range(3):
            self._post_password('wrong')
        resp = self._post_password('test-password')
        self.assertEqual(resp.status_code, 302)  # redirect to /admin
        db = get_db()
        count = db.execute('SELECT COUNT(*) FROM login_attempts').fetchone()[0]
        self.assertEqual(count, 0)

    def test_attempts_persisted_in_db(self):
        self._post_password('wrong')
        db = get_db()
        count = db.execute('SELECT COUNT(*) FROM login_attempts').fetchone()[0]
        self.assertEqual(count, 1)

    def test_expired_attempts_purged(self):
        import time as _time
        from app import is_rate_limited, LOGIN_BLOCK_TIME
        db = get_db()
        old = _time.time() - LOGIN_BLOCK_TIME - 10
        for _ in range(5):
            db.execute('INSERT INTO login_attempts (ip, ts) VALUES (?,?)', ('1.2.3.4', old))
        db.commit()
        self.assertFalse(is_rate_limited('1.2.3.4'))
        db = get_db()
        count = db.execute('SELECT COUNT(*) FROM login_attempts').fetchone()[0]
        self.assertEqual(count, 0)


class TestSessionCsrf(BaseTestCase):
    """Logout CSRF protection and Secure cookie flag."""

    def test_logout_get_not_allowed(self):
        self.assertEqual(self.app.get('/logout').status_code, 405)

    def test_logout_post_without_csrf_rejected(self):
        self.login()
        self.assertEqual(self.app.post('/logout').status_code, 403)
        # still logged in
        self.assertEqual(self.app.get('/admin').status_code, 200)

    def test_logout_post_with_csrf_works(self):
        import re
        self.login()
        page = self.app.get('/').data.decode()
        match = re.search(r'name="csrf_token" value="([^"]+)"', page)
        self.assertIsNotNone(match)
        resp = self.app.post('/logout', data={'csrf_token': match.group(1)})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self.app.get('/admin').status_code, 302)  # back to login

    def test_secure_cookie_flag(self):
        old = app.config['SESSION_COOKIE_SECURE']
        try:
            app.config['SESSION_COOKIE_SECURE'] = True
            resp = self.app.get('/login')
            cookie = resp.headers.get('Set-Cookie', '')
            self.assertIn('Secure', cookie)
        finally:
            app.config['SESSION_COOKIE_SECURE'] = old


class TestEntryDateAtomic(BaseTestCase):
    """Entry is inserted once with the final date; no placeholder rows."""

    def _jpeg_bytes(self, original=None):
        from PIL import Image
        import io
        img = Image.new('RGB', (20, 20), 'blue')
        exif = img.getexif()
        if original:
            exif.get_ifd(0x8769)[36867] = original
        buf = io.BytesIO()
        img.save(buf, format='JPEG', exif=exif)
        return buf.getvalue()

    def _upload(self, data, filename='photo.jpg'):
        from io import BytesIO
        resp = self.app.get('/admin')
        import re
        match = re.search(b'id="csrfToken" value="([^"]+)"', resp.data)
        token = match.group(1).decode() if match else ''
        return self.app.post('/api/entries', data={
            'title': 'T', 'content': 'C', 'entry_date': '',
            'csrf_token': token, 'media': (BytesIO(data), filename)
        }, content_type='multipart/form-data')

    def test_no_date_uses_exif_single_insert(self):
        self.login()
        resp = self._upload(self._jpeg_bytes(original='2024:05:01 10:30:00'))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()['entry_date'], '2024-05-01')
        db = get_db()
        rows = db.execute('SELECT entry_date FROM entries').fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['entry_date'], '2024-05-01')  # no 2000-01-01 placeholder

    def test_no_date_without_exif_uses_today(self):
        self.login()
        resp = self._upload(self._jpeg_bytes())
        self.assertEqual(resp.status_code, 200)
        today = datetime.now().strftime('%Y-%m-%d')
        self.assertEqual(resp.get_json()['entry_date'], today)

    def test_file_saved_intact_after_stream_rewind(self):
        """Probing the stream must not corrupt the subsequently saved file."""
        self.login()
        resp = self._upload(self._jpeg_bytes(original='2024:05:01 10:30:00'))
        eid = resp.get_json()['id']
        db = get_db()
        row = db.execute('SELECT filepath FROM media WHERE entry_id=?', (eid,)).fetchone()
        self.assertIsNotNone(row)
        path = os.path.join(self.upload_dir, row['filepath'])
        self.assertTrue(os.path.exists(path))
        from PIL import Image
        img = Image.open(path)  # valid, decodable image
        img.load()


class TestHeicConversion(BaseTestCase):
    """HEIC -> JPEG keeps EXIF capture date and correct orientation."""

    def _make_heic(self, orientation=None, original='2024:05:01 10:30:00'):
        from PIL import Image
        img = Image.new('RGB', (20, 10), 'red')
        exif = img.getexif()
        if orientation:
            exif[274] = orientation
        if original:
            exif.get_ifd(0x8769)[36867] = original
        fd, path = tempfile.mkstemp(suffix='.heic')
        os.close(fd)
        img.save(path, exif=exif.tobytes())
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        return path

    def test_convert_preserves_capture_date(self):
        try:
            import pillow_heif  # noqa: F401
        except ImportError:
            self.skipTest('pillow-heif not installed')
        from app import convert_heic, extract_image_date
        src = self._make_heic()
        jpg = convert_heic(src)
        self.assertIsNotNone(jpg)
        self.assertFalse(os.path.exists(src))
        self.assertEqual(extract_image_date(jpg), '2024-05-01')

    def test_convert_portrait_orientation(self):
        try:
            import pillow_heif  # noqa: F401
        except ImportError:
            self.skipTest('pillow-heif not installed')
        from app import convert_heic
        from PIL import Image
        src = self._make_heic(orientation=6)  # 20x10 landscape -> 10x20 portrait
        jpg = convert_heic(src)
        self.assertIsNotNone(jpg)
        with Image.open(jpg) as out:
            self.assertEqual(out.size, (10, 20))


class TestConfigPaths(BaseTestCase):
    """DATABASE_PATH / UPLOAD_FOLDER env options are honored."""

    def test_resolve_relative(self):
        from app import _resolve_path, BASE_DIR
        self.assertEqual(_resolve_path('data/db.sqlite', 'diary.db'),
                         os.path.join(BASE_DIR, 'data/db.sqlite'))

    def test_resolve_absolute(self):
        from app import _resolve_path
        self.assertEqual(_resolve_path('/var/lib/diary/db.sqlite', 'diary.db'),
                         '/var/lib/diary/db.sqlite')

    def test_resolve_empty_uses_default(self):
        from app import _resolve_path, BASE_DIR
        for val in (None, '', '   '):
            self.assertEqual(_resolve_path(val, 'uploads'),
                             os.path.join(BASE_DIR, 'uploads'))


class TestPreserveOriginals(BaseTestCase):
    """Lossy compression/conversion must not destroy the uploaded original."""

    def _upload(self, data, filename):
        from io import BytesIO
        self.login()
        resp = self.app.get('/admin')
        import re
        match = re.search(b'id="csrfToken" value="([^"]+)"', resp.data)
        token = match.group(1).decode() if match else ''
        return self.app.post('/api/entries', data={
            'title': 'T', 'content': 'C', 'entry_date': '2024-01-01',
            'csrf_token': token, 'media': (BytesIO(data), filename)
        }, content_type='multipart/form-data'), token

    def _big_jpeg(self):
        from PIL import Image
        import io
        img = Image.frombytes('RGB', (1600, 1200), os.urandom(1600 * 1200 * 3))
        buf = io.BytesIO()
        img.save(buf, format='JPEG', quality=95)
        return buf.getvalue()

    def test_image_original_preserved(self):
        from PIL import Image
        data = self._big_jpeg()
        resp, _ = self._upload(data, 'big.jpg')
        eid = resp.get_json()['id']
        db = get_db()
        row = db.execute('SELECT filepath FROM media WHERE entry_id=?', (eid,)).fetchone()
        work = os.path.join(self.upload_dir, row['filepath'])
        orig = os.path.join(self.upload_dir, str(eid), 'originals', os.path.basename(row['filepath']))
        self.assertTrue(os.path.exists(orig))
        with Image.open(orig) as o:
            self.assertEqual(o.size, (1600, 1200))  # untouched
        with Image.open(work) as w:
            self.assertLessEqual(max(w.size), 1200)  # compressed working copy

    def test_heic_original_preserved(self):
        try:
            import pillow_heif  # noqa: F401
        except ImportError:
            self.skipTest('pillow-heif not installed')
        from PIL import Image
        import io
        img = Image.new('RGB', (40, 30), 'green')
        buf = io.BytesIO()
        img.save(buf, format='HEIF')
        resp, _ = self._upload(buf.getvalue(), 'photo.heic')
        eid = resp.get_json()['id']
        db = get_db()
        row = db.execute('SELECT filepath FROM media WHERE entry_id=?', (eid,)).fetchone()
        self.assertTrue(row['filepath'].endswith('.jpg'))
        orig = os.path.join(self.upload_dir, str(eid), 'originals',
                            os.path.basename(row['filepath']).rsplit('.', 1)[0] + '.heic')
        self.assertTrue(os.path.exists(orig))

    def test_delete_media_removes_original(self):
        resp, token = self._upload(self._big_jpeg(), 'big.jpg')
        eid = resp.get_json()['id']
        db = get_db()
        row = db.execute('SELECT id, filepath FROM media WHERE entry_id=?', (eid,)).fetchone()
        orig = os.path.join(self.upload_dir, str(eid), 'originals', os.path.basename(row['filepath']))
        self.assertTrue(os.path.exists(orig))
        del_resp = self.app.delete(f"/api/media/{row['id']}", headers={'X-CSRF-Token': token})
        self.assertEqual(del_resp.status_code, 200)
        self.assertFalse(os.path.exists(orig))
        self.assertFalse(os.path.exists(os.path.join(self.upload_dir, row['filepath'])))


class TestViewerRole(BaseTestCase):
    """Read-only viewer role: browse yes, admin no; site-wide noindex."""

    def test_anonymous_redirected(self):
        self.assertEqual(self.app.get('/').status_code, 302)
        self.assertEqual(self.app.get('/uploads/1/x.jpg').status_code, 302)

    def test_viewer_can_browse(self):
        self.login('viewer-password')
        self.assertEqual(self.app.get('/').status_code, 200)
        page = self.app.get('/').data.decode()
        self.assertNotIn('写日记', page)      # no admin nav
        self.assertNotIn('<div class="card-actions">', page)  # no edit/delete buttons
        self.assertNotIn('退出', page)       # viewer nav hidden entirely
        self.assertNotIn('class="nav"', page)

    def test_viewer_cannot_admin(self):
        self.login('viewer-password')
        self.assertEqual(self.app.get('/admin').status_code, 302)
        self.assertEqual(self.app.get('/edit/1').status_code, 302)

    def test_viewer_cannot_write_api(self):
        self.login('viewer-password')
        resp = self.app.post('/api/entries', data={'title': 't', 'content': 'c'})
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(self.app.delete('/api/entries/1').status_code, 401)
        self.assertEqual(self.app.put('/api/entries/1', json={}).status_code, 401)

    def test_viewer_can_fetch_uploads(self):
        self.login()  # admin creates content
        resp = self.create_entry(title='T', content='C')
        eid = resp.get_json()['id']
        # place a file directly for serving test
        edir = os.path.join(self.upload_dir, str(eid))
        os.makedirs(edir, exist_ok=True)
        with open(os.path.join(edir, 'p.jpg'), 'wb') as f:
            f.write(b'\xff\xd8\xff\xe0testdata')
        # fresh client with its own session, logged in as viewer
        viewer = app.test_client()
        r = viewer.get('/login')
        import re
        token = re.search(b'name="csrf_token" value="([^"]+)"', r.data).group(1).decode()
        viewer.post('/login', data={'password': 'viewer-password', 'csrf_token': token})
        self.assertEqual(viewer.get(f'/uploads/{eid}/p.jpg').status_code, 200)

    def test_admin_still_full_access(self):
        self.login()
        self.assertEqual(self.app.get('/admin').status_code, 200)
        page = self.app.get('/').data.decode()
        self.assertIn('写日记', page)

    def test_viewer_disabled_when_unset(self):
        from unittest.mock import patch
        with patch('app.VIEWER_PASSWORD_HASH', None):
            resp = self.login('viewer-password')
            self.assertIn('密码错误', resp.data.decode())

    def test_noindex_headers_and_robots(self):
        self.login('viewer-password')
        for path in ('/', '/login'):
            resp = self.app.get(path)
            self.assertIn('noindex', resp.headers.get('X-Robots-Tag', ''))
        robots = self.app.get('/robots.txt')
        self.assertEqual(robots.status_code, 200)
        self.assertIn('Disallow: /', robots.data.decode())


class TestSharedJs(BaseTestCase):
    """Shared upload.js is served and referenced by both pages."""

    def test_upload_js_served(self):
        resp = self.app.get('/static/upload.js')
        self.assertEqual(resp.status_code, 200)
        body = resp.data.decode()
        for fn in ('createFileQueue', 'initDropZone', 'uploadWithProgress', 'processImage'):
            self.assertIn(fn, body)

    def test_admin_references_shared_js(self):
        self.login()
        page = self.app.get('/admin').data.decode()
        self.assertIn('src="/static/upload.js"', page)
        self.assertIn('createFileQueue', page)
        self.assertNotIn('function compressImage', page)  # moved out

    def test_edit_references_shared_js(self):
        self.login()
        resp = self.create_entry(title='T', content='C')
        eid = resp.get_json()['id']
        page = self.app.get(f'/edit/{eid}').data.decode()
        self.assertIn('src="/static/upload.js"', page)
        self.assertIn('createFileQueue', page)
        self.assertNotIn('function compressImage', page)


class TestMediaApi(BaseTestCase):
    """Media append endpoint, entry deletion cleanup, update validation."""

    def _jpeg(self):
        from PIL import Image
        import io
        buf = io.BytesIO()
        Image.new('RGB', (30, 30), 'red').save(buf, format='JPEG')
        return buf.getvalue()

    def _token(self):
        import re
        resp = self.app.get('/admin')
        m = re.search(b'id="csrfToken" value="([^"]+)"', resp.data)
        return m.group(1).decode() if m else ''

    def test_append_media_to_entry(self):
        from io import BytesIO
        self.login()
        eid = self.create_entry(title='T', content='C').get_json()['id']
        resp = self.app.post(f'/api/entries/{eid}/media', data={
            'csrf_token': self._token(),
            'media': (BytesIO(self._jpeg()), 'more.jpg')
        }, content_type='multipart/form-data')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()['uploaded'], 1)
        db = get_db()
        count = db.execute('SELECT COUNT(*) FROM media WHERE entry_id=?', (eid,)).fetchone()[0]
        self.assertEqual(count, 1)

    def test_delete_entry_removes_files(self):
        from io import BytesIO
        self.login()
        resp = self.create_entry(title='T', content='C')
        eid = resp.get_json()['id']
        self.app.post(f'/api/entries/{eid}/media', data={
            'csrf_token': self._token(),
            'media': (BytesIO(self._jpeg()), 'p.jpg')
        }, content_type='multipart/form-data')
        edir = os.path.join(self.upload_dir, str(eid))
        self.assertTrue(os.path.isdir(edir))
        del_resp = self.app.delete(f'/api/entries/{eid}', headers={'X-CSRF-Token': self._token()})
        self.assertEqual(del_resp.status_code, 200)
        self.assertFalse(os.path.exists(edir))
        db = get_db()
        self.assertIsNone(db.execute('SELECT 1 FROM entries WHERE id=?', (eid,)).fetchone())
        self.assertEqual(db.execute('SELECT COUNT(*) FROM media WHERE entry_id=?', (eid,)).fetchone()[0], 0)

    def test_update_entry_validation(self):
        self.login()
        eid = self.create_entry(title='T', content='C').get_json()['id']
        token = self._token()
        bad = self.app.put(f'/api/entries/{eid}', json={
            'csrf_token': token, 'title': 'T', 'content': 'C', 'entry_date': '2024-13-99'})
        self.assertEqual(bad.status_code, 400)
        missing = self.app.put(f'/api/entries/{eid}', json={
            'csrf_token': token, 'title': '', 'content': 'C', 'entry_date': '2024-01-01'})
        self.assertEqual(missing.status_code, 400)
        ok = self.app.put(f'/api/entries/{eid}', json={
            'csrf_token': token, 'title': 'T2', 'content': 'C2', 'entry_date': '2024-02-02'})
        self.assertEqual(ok.status_code, 200)

    def test_extract_date_endpoint(self):
        from io import BytesIO
        from PIL import Image
        self.login()
        img = Image.new('RGB', (10, 10))
        exif = img.getexif()
        exif.get_ifd(0x8769)[36867] = '2023:07:04 12:00:00'
        buf = BytesIO()
        img.save(buf, format='JPEG', exif=exif)
        resp = self.app.post('/api/extract-date', data={
            'csrf_token': self._token(),
            'media': (BytesIO(buf.getvalue()), 'IMG_123.jpg')
        }, content_type='multipart/form-data')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()['suggested_date'], '2023-07-04')

    def test_extract_date_requires_auth(self):
        self.assertEqual(self.app.post('/api/extract-date').status_code, 401)


class TestCspNonce(BaseTestCase):
    """CSP uses per-request nonces; no unsafe-inline scripts."""

    def _nonce_from_csp(self, resp):
        import re
        csp = resp.headers.get('Content-Security-Policy', '')
        m = re.search(r"script-src[^;]*'nonce-([^']+)'", csp)
        return m.group(1) if m else None

    def test_csp_has_nonce_no_unsafe_inline_scripts(self):
        self.login()
        resp = self.app.get('/')
        csp = resp.headers['Content-Security-Policy']
        script_src = [p for p in csp.split(';') if 'script-src' in p][0]
        self.assertIn("'nonce-", script_src)
        self.assertNotIn('unsafe-inline', script_src)

    def test_inline_scripts_carry_matching_nonce(self):
        import re
        self.login()
        resp = self.app.get('/')
        nonce = self._nonce_from_csp(resp)
        self.assertIsNotNone(nonce)
        page = resp.data.decode()
        tags = re.findall(r'<script[^>]*>', page)
        self.assertTrue(tags)
        for tag in tags:
            self.assertIn(f'nonce="{nonce}"', tag)

    def test_nonce_unique_per_request(self):
        self.login()
        n1 = self._nonce_from_csp(self.app.get('/'))
        n2 = self._nonce_from_csp(self.app.get('/'))
        self.assertNotEqual(n1, n2)

    def test_deprecated_xss_header_removed(self):
        resp = self.app.get('/login')
        self.assertNotIn('X-XSS-Protection', resp.headers)


class TestDbLifecycle(BaseTestCase):
    """g-scoped connections: shared per context, closed on teardown."""

    def test_same_connection_within_context(self):
        self.assertIs(get_db(), get_db())

    def test_teardown_closes_connection(self):
        with app.app_context():
            db = get_db()
            db.execute('SELECT 1')
        with self.assertRaises(sqlite3.ProgrammingError):
            db.execute('SELECT 1')  # closed by teardown_appcontext

    def test_config_switch_reopens_connection(self):
        """Changing DATABASE mid-context must not reuse the old connection."""
        db1 = get_db()
        old = app.config['DATABASE']
        fd, other = tempfile.mkstemp(suffix='.db')
        os.close(fd)
        self.addCleanup(os.remove, other)
        try:
            app.config['DATABASE'] = other
            db2 = get_db()
            self.assertIsNot(db1, db2)
            init_db()
            db2.execute('SELECT COUNT(*) FROM entries')
        finally:
            app.config['DATABASE'] = old


if __name__ == '__main__':
    unittest_main()

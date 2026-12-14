#!/usr/bin/env python3
"""
Tests for backup.py (incremental hard-link backups) and atomic compression.
Run with: python -m unittest test_backup -v
"""

import os
import gzip
import sqlite3
import tempfile
import shutil
from unittest import TestCase, main as unittest_main
from unittest.mock import patch

from werkzeug.security import generate_password_hash
os.environ.setdefault('ADMIN_PASSWORD_HASH', generate_password_hash('test-password'))
os.environ.setdefault('SECRET_KEY', 'test-secret-key')

import backup
from app import compress_image


class BackupTestCase(TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root)
        self.backup_dir = os.path.join(self.root, 'backups')
        self.uploads = os.path.join(self.root, 'uploads')
        self.templates = os.path.join(self.root, 'templates')
        self.static = os.path.join(self.root, 'static')
        for d in (self.uploads, self.templates, self.static):
            os.makedirs(d)
        self.db_path = os.path.join(self.root, 'diary.db')
        conn = sqlite3.connect(self.db_path)
        conn.execute('CREATE TABLE entries (id INTEGER PRIMARY KEY, title TEXT)')
        conn.execute("INSERT INTO entries (title) VALUES ('hello')")
        conn.commit()
        conn.close()

        self._patches = [
            patch.object(backup, 'BACKUP_DIR', self.backup_dir),
            patch.object(backup, 'DB_FILE', self.db_path),
            patch.object(backup, 'UPLOADS_DIR', self.uploads),
            patch.object(backup, 'TEMPLATES_DIR', self.templates),
            patch.object(backup, 'STATIC_DIR', self.static),
        ]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)

    def _backup_path(self, name):
        path = os.path.join(self.backup_dir, name)
        os.makedirs(path, exist_ok=True)
        return path


class TestBackupDatabase(BackupTestCase):
    def test_sql_dump_named_and_readable(self):
        path = self._backup_path('child_diary_backup_20240101_000000')
        self.assertTrue(backup.backup_database(path))
        dump = os.path.join(path, 'diary.sql.gz')
        self.assertTrue(os.path.exists(dump))
        with gzip.open(dump, 'rt') as f:
            sql = f.read()
        self.assertIn('CREATE TABLE entries', sql)
        self.assertIn('hello', sql)


class TestIncrementalBackup(BackupTestCase):
    def test_unchanged_files_hardlinked(self):
        src = os.path.join(self.uploads, 'a.jpg')
        with open(src, 'wb') as f:
            f.write(b'imagedata')
        p1 = self._backup_path('child_diary_backup_20240101_000000')
        p2 = self._backup_path('child_diary_backup_20240102_000000')
        self.assertTrue(backup.backup_directory(self.uploads, p1, 'uploads'))
        self.assertTrue(backup.backup_directory(self.uploads, p2, 'uploads'))
        f1 = os.path.join(p1, 'uploads', 'a.jpg')
        f2 = os.path.join(p2, 'uploads', 'a.jpg')
        self.assertEqual(os.stat(f1).st_ino, os.stat(f2).st_ino)  # same inode
        self.assertGreaterEqual(os.stat(f1).st_nlink, 2)

    def test_link_fallback_to_copy(self):
        src = os.path.join(self.uploads, 'a.jpg')
        with open(src, 'wb') as f:
            f.write(b'imagedata')
        path = self._backup_path('child_diary_backup_20240101_000000')
        with patch.object(backup.os, 'link', side_effect=OSError('cross-device')):
            self.assertTrue(backup.backup_directory(self.uploads, path, 'uploads'))
        dst = os.path.join(path, 'uploads', 'a.jpg')
        with open(dst, 'rb') as f:
            self.assertEqual(f.read(), b'imagedata')
        self.assertNotEqual(os.stat(src).st_ino, os.stat(dst).st_ino)


class TestAtomicCompression(BackupTestCase):
    def test_compress_does_not_mutate_hardlinked_backup(self):
        """compress_image must replace, not truncate, so backups stay intact."""
        from PIL import Image
        src = os.path.join(self.uploads, 'big.jpg')
        Image.frombytes('RGB', (1600, 1200), os.urandom(1600 * 1200 * 3)).save(
            src, 'JPEG', quality=95)
        with open(src, 'rb') as f:
            original_bytes = f.read()
        linked = os.path.join(self.root, 'backup_copy.jpg')
        os.link(src, linked)

        compress_image(src, max_size=1200, quality=80)

        with open(linked, 'rb') as f:
            self.assertEqual(f.read(), original_bytes)  # backup untouched
        self.assertLess(os.path.getsize(src), len(original_bytes))  # compressed
        self.assertFalse(os.path.exists(src + '.tmp'))  # no temp litter


class TestRetention(BackupTestCase):
    def test_cleanup_keeps_newest(self):
        os.makedirs(self.backup_dir)
        names = [f'child_diary_backup_2024010{i}_000000' for i in range(1, 5)]
        for n in names:
            os.makedirs(os.path.join(self.backup_dir, n))
        with patch.object(backup, 'KEEP_BACKUPS', 2):
            backup.cleanup_old_backups()
        remaining = sorted(os.listdir(self.backup_dir))
        self.assertEqual(remaining, sorted(names)[-2:])


if __name__ == '__main__':
    unittest_main()
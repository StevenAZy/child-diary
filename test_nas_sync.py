#!/usr/bin/env python3
"""Unit tests for NAS auto-import (docs/NAS_AUTO_IMPORT.md §15.2).

Run: venv/bin/pytest test_nas_sync.py -v
No NAS / model / network needed: synthetic images + mock face engine.
"""
import os
import sys
import json
import random
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock

os.environ['NAS_SYNC_WORKER'] = '1'
os.environ.setdefault('SECRET_KEY', 'test-secret-key')
from werkzeug.security import generate_password_hash
os.environ.setdefault('ADMIN_PASSWORD_HASH', generate_password_hash('test-password'))
os.environ.setdefault('VIEWER_PASSWORD_HASH', generate_password_hash('viewer-password'))
os.environ['NAS_NOTIFY_CHANNEL'] = 'none'

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PIL import Image, ImageDraw, ImageFilter
from app import app, init_db, connect_db, extract_image_date
import nas_sync as ns


def make_image(path, kind='sharp', size=(300, 300), color=(200, 120, 90),
               exif_date=None, seed=0):
    """Synthetic test image with LARGE-SCALE structure (so dHash differs
    between scenes) plus fine noise for sharpness scoring.
    seed=0: default scene; seed>0: distinct random-block scene.
    kind: sharp (noise) / blur (blurred) / flat (uniform)."""
    rng = random.Random(seed)
    img = Image.new('RGB', size, color)
    d = ImageDraw.Draw(img)
    if kind == 'flat':
        pass
    elif seed:
        for _ in range(6):
            x0 = rng.randint(0, size[0] - 120)
            y0 = rng.randint(0, size[1] - 120)
            d.rectangle([x0, y0, x0 + rng.randint(50, 120), y0 + rng.randint(50, 120)],
                        fill=(rng.randint(0, 255), rng.randint(0, 255), rng.randint(0, 255)))
    else:
        d.rectangle([0, 0, size[0] // 2, size[1]], fill=(40, 40, 40))
        d.rectangle([size[0] // 2 + 20, 40, size[0] - 20, 120], fill=(240, 240, 240))
        d.rectangle([size[0] // 2, size[1] // 2, size[0], size[1]], fill=(25, 25, 25))
    if kind == 'sharp':
        for _ in range(3000):
            x = rng.randint(0, size[0] - 1)
            y = rng.randint(0, size[1] - 1)
            v = rng.randint(0, 255)
            d.point((x, y), fill=(v, v, v))
    elif kind == 'blur':
        img = img.filter(ImageFilter.GaussianBlur(4))
    save_kw = {}
    if exif_date:
        exif = Image.Exif()
        ifd = exif.get_ifd(0x8769)
        ifd[36867] = exif_date  # 'YYYY:MM:DD HH:MM:SS'
        save_kw['exif'] = exif
    img.save(path, 'JPEG', quality=90, **save_kw)
    return path


class NasTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmp, 'test.db')
        self.updir = os.path.join(self.tmp, 'uploads')
        os.makedirs(self.updir)
        self.inbox = os.path.join(self.tmp, 'inbox')
        os.makedirs(self.inbox)
        app.config['DATABASE'] = self.db_path
        app.config['UPLOAD_FOLDER'] = self.updir
        app.config['TESTING'] = True
        init_db()
        self.db = connect_db(self.db_path)
        # Test-friendly config
        self._patches = [
            mock.patch.object(ns, 'INBOX', self.inbox),
            mock.patch.object(ns, 'MIN_FILE_SIZE', 0),
            mock.patch.object(ns, 'BATCH_SLEEP', 0),
            mock.patch.object(ns, 'START_DATE', '2026-07-24'),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()
        self.db.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def cand(self, name, kind='sharp', exif_date='2026:08:01 10:00:00', color=None, seed=0):
        kw = {'kind': kind, 'exif_date': exif_date, 'seed': seed}
        if color:
            kw['color'] = color
        path = make_image(os.path.join(self.inbox, name), **kw)
        return {'path': path, 'hash': ns.sha256_file(path), 'similarity': 0.9}


class TestPerceptualDedup(NasTestBase):
    def test_dhash_similar_for_recompress(self):
        p1 = make_image(os.path.join(self.inbox, 'a.jpg'), 'sharp')
        img = Image.open(p1).resize((280, 280))
        p2 = os.path.join(self.inbox, 'b.jpg')
        img.save(p2, 'JPEG', quality=60)
        h1, h2 = ns.dhash_image(p1), ns.dhash_image(p2)
        self.assertLessEqual(ns.hamming(h1, h2), ns.PHASH_THRESHOLD)

    def test_dhash_different_for_different_scene(self):
        p1 = make_image(os.path.join(self.inbox, 'a.jpg'), 'sharp')
        p2 = make_image(os.path.join(self.inbox, 'c.jpg'), 'flat', color=(10, 200, 30))
        self.assertGreater(ns.hamming(ns.dhash_image(p1), ns.dhash_image(p2)),
                           ns.PHASH_THRESHOLD)

    def test_quality_prefers_sharp(self):
        sharp = make_image(os.path.join(self.inbox, 's.jpg'), 'sharp')
        blur = make_image(os.path.join(self.inbox, 'b.jpg'), 'blur')
        self.assertGreater(ns.quality_score(sharp), ns.quality_score(blur))

    def test_cluster_and_quality_first_selection(self):
        # 5-burst of same scene: first file is BLURRY, later one is sharp.
        cands = [self.cand(f'burst{i}.jpg', 'blur' if i == 0 else 'sharp')
                 for i in range(5)]
        cands.append(self.cand('other.jpg', 'sharp', seed=99))
        for c in cands:
            c['phash'] = ns.dhash_image(c['path'])
            c['quality'] = ns.quality_score(c['path'])
        clusters = ns.cluster_similar(cands, ns.PHASH_THRESHOLD)
        self.assertEqual(len(clusters), 2)
        burst = max(clusters, key=len)
        best = max(burst, key=lambda c: c['quality'])
        self.assertNotEqual(os.path.basename(best['path']), 'burst0.jpg')

    def test_pick_spread(self):
        items = [{'i': i} for i in range(12)]
        chosen, rest = ns.pick_spread(items, 9)
        self.assertEqual(len(chosen), 9)
        self.assertEqual(len(rest), 3)
        self.assertEqual(chosen[0]['i'], 0)
        self.assertEqual(chosen[-1]['i'], 11)


class TestDateFilter(NasTestBase):
    def test_strict_exif(self):
        p = make_image(os.path.join(self.inbox, 'x.jpg'), exif_date='2026:08:01 09:00:00')
        self.assertEqual(extract_image_date(p, allow_fallback=False), '2026-08-01')

    def test_strict_no_ctime_fallback(self):
        # No EXIF, no date in name: strict mode must return None even though
        # the file was just created (ctime fallback would say today).
        p = make_image(os.path.join(self.inbox, 'IMG_1234.jpg'))
        self.assertIsNone(extract_image_date(p, allow_fallback=False))

    def test_strict_filename_bounded(self):
        p = make_image(os.path.join(self.inbox, 'IMG_20260801_101010.jpg'))
        self.assertEqual(extract_image_date(p, allow_fallback=False), '2026-08-01')
        # Long digit run must not be misread as a date
        p2 = make_image(os.path.join(self.inbox, '20652571999999.jpg'))
        self.assertIsNone(extract_image_date(p2, allow_fallback=False))

    def test_round_filters_before_start(self):
        self.cand('new.jpg', exif_date='2026:08:01 10:00:00')
        self.cand('old.jpg', exif_date='2026:01:01 10:00:00')
        engine = ns.FaceEngine(mock=True)
        with mock.patch.object(ns, 'mount_ok', lambda inbox: (True, '')):
            stats = ns.run_round(self.db, engine)
        self.assertEqual(stats['imported'], 1)
        actions = [r['action'] for r in
                   self.db.execute('SELECT action FROM nas_import_log')]
        self.assertIn('before_start', actions)
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) FROM entries WHERE status='pending'").fetchone()[0], 1)


    def test_backlog_defers_even_full(self):
        files = [(f'/x/{i}.jpg', 1.0) for i in range(101)]
        with mock.patch.object(ns, 'scan_inbox', lambda inbox, cursor: files), \
             mock.patch.object(ns, 'in_heavy_window', lambda now=None: False), \
             mock.patch.object(ns, 'mount_ok', lambda inbox: (True, '')):
            stats = ns.run_round(self.db, ns.FaceEngine(mock=True), full=True)
        self.assertEqual(stats['imported'], 0)
        st = ns.get_state(self.db)
        self.assertEqual(st['status'], 'idle')
        self.assertIn('延后', st['message'])


class TestImportDay(NasTestBase):
    def test_cap_9_and_culled_log(self):
        cands = [self.cand(f'p{i}.jpg', seed=i + 1) for i in range(12)]
        eid, n = ns.import_day(self.db, '2026-08-01', cands)
        self.assertEqual(n, 9)
        cnt = self.db.execute('SELECT COUNT(*) FROM media WHERE entry_id=?', (eid,)).fetchone()[0]
        self.assertEqual(cnt, 9)
        culled = self.db.execute("SELECT COUNT(*) FROM nas_import_log WHERE action='culled'").fetchone()[0]
        self.assertEqual(culled, 3)

    def test_burst_dedup_keeps_best(self):
        cands = [self.cand(f'burst{i}.jpg', 'blur' if i == 0 else 'sharp') for i in range(4)]
        eid, n = ns.import_day(self.db, '2026-08-01', cands)
        self.assertEqual(n, 1)
        row = self.db.execute('SELECT source_path FROM media WHERE entry_id=?', (eid,)).fetchone()
        self.assertNotEqual(os.path.basename(row['source_path']), 'burst0.jpg')
        sim = self.db.execute("SELECT COUNT(*) FROM nas_import_log WHERE action='similar_dup'").fetchone()[0]
        self.assertEqual(sim, 3)

    def test_exact_dedup_second_round(self):
        cands = [self.cand('a.jpg')]
        ns.import_day(self.db, '2026-08-01', cands)
        sha = cands[0]['hash']
        self.assertEqual(ns.known_conclusion(self.db, sha), 'dup')

    def test_reuse_pending_then_supplement(self):
        c1 = [self.cand('a.jpg')]
        eid1, _ = ns.import_day(self.db, '2026-08-01', c1)
        # Same day, pending entry reused
        c2 = [self.cand('b.jpg', seed=7)]
        eid2, _ = ns.import_day(self.db, '2026-08-01', c2)
        self.assertEqual(eid1, eid2)
        # Publish, then new photo -> supplement pending entry
        self.db.execute("UPDATE entries SET status='published' WHERE id=?", (eid1,))
        self.db.commit()
        c3 = [self.cand('c.jpg', seed=8)]
        eid3, _ = ns.import_day(self.db, '2026-08-01', c3)
        self.assertNotEqual(eid3, eid1)
        row = self.db.execute('SELECT title, status FROM entries WHERE id=?', (eid3,)).fetchone()
        self.assertIn('补充', row['title'])
        self.assertEqual(row['status'], 'pending')

    def test_full_entry_not_appended(self):
        cands = [self.cand(f'f{i}.jpg', seed=i + 1) for i in range(9)]
        eid, n = ns.import_day(self.db, '2026-08-01', cands)
        self.assertEqual(n, 9)
        more = [self.cand('extra.jpg', seed=50)]
        eid2, n2 = ns.import_day(self.db, '2026-08-01', more)
        # Full pending entry -> new supplement entry instead of exceeding 9
        cnt = self.db.execute('SELECT COUNT(*) FROM media WHERE entry_id=?', (eid,)).fetchone()[0]
        self.assertEqual(cnt, 9)
        self.assertNotEqual(eid2, eid)
        self.assertEqual(n2, 1)


class TestTrash(NasTestBase):
    def _pending_entry(self):
        cands = [self.cand('t.jpg')]
        eid, _ = ns.import_day(self.db, '2026-08-01', cands)
        return eid

    def test_purge_after_3_days(self):
        eid = self._pending_entry()
        old = (datetime.now() - timedelta(days=4)).strftime('%Y-%m-%d %H:%M:%S')
        self.db.execute("UPDATE entries SET status='trashed', trashed_at=? WHERE id=?", (old, eid))
        self.db.commit()
        n = ns.purge_trashed(self.db)
        self.assertEqual(n, 1)
        self.assertIsNone(self.db.execute('SELECT 1 FROM entries WHERE id=?', (eid,)).fetchone())
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM media WHERE entry_id=?', (eid,)).fetchone()[0], 0)
        self.assertFalse(os.path.exists(os.path.join(self.updir, str(eid))))

    def test_recent_trash_kept(self):
        eid = self._pending_entry()
        now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        self.db.execute("UPDATE entries SET status='trashed', trashed_at=? WHERE id=?", (now, eid))
        self.db.commit()
        self.assertEqual(ns.purge_trashed(self.db), 0)
        self.assertIsNotNone(self.db.execute('SELECT 1 FROM entries WHERE id=?', (eid,)).fetchone())


class TestWebReview(NasTestBase):
    def setUp(self):
        super().setUp()
        self.client = app.test_client()
        self.ctx = app.app_context()
        self.ctx.push()
        self.addCleanup(self.ctx.pop)

    def login(self, password='test-password'):
        r = self.client.get('/login')
        import re
        m = re.search(rb'name="csrf_token" value="([^"]+)"', r.data)
        token = m.group(1).decode()
        return self.client.post('/login', data={'password': password, 'csrf_token': token},
                                follow_redirects=True)

    def csrf(self):
        with self.client.session_transaction() as s:
            return s.get('csrf_token')

    def _pending_with_media(self):
        cands = [self.cand('w.jpg')]
        eid, _ = ns.import_day(self.db, '2026-08-01', cands)
        m = self.db.execute('SELECT * FROM media WHERE entry_id=?', (eid,)).fetchone()
        return eid, m

    def test_timeline_hides_pending(self):
        eid, _ = self._pending_with_media()
        self.login()
        r = self.client.get('/')
        self.assertNotIn(f'/edit/{eid}'.encode(), r.data)

    def test_viewer_cannot_see_pending_media(self):
        eid, m = self._pending_with_media()
        self.login('viewer-password')
        r = self.client.get(f'/uploads/{m["filepath"]}')
        self.assertEqual(r.status_code, 404)
        # Admin can
        self.login('test-password')
        r = self.client.get(f'/uploads/{m["filepath"]}')
        self.assertEqual(r.status_code, 200)

    def test_review_flow_approve(self):
        eid, _ = self._pending_with_media()
        self.login()
        r = self.client.get('/admin/review')
        self.assertEqual(r.status_code, 200)
        self.assertIn('待审核'.encode(), r.data)
        # CSRF required
        r = self.client.post(f'/api/review/{eid}/approve')
        self.assertEqual(r.status_code, 403)
        r = self.client.post(f'/api/review/{eid}/approve',
                             headers={'X-CSRF-Token': self.csrf()})
        self.assertEqual(r.status_code, 200)
        row = self.db.execute('SELECT status FROM entries WHERE id=?', (eid,)).fetchone()
        self.assertEqual(row['status'], 'published')
        r = self.client.get('/')
        self.assertIn(f'/edit/{eid}'.encode(), r.data)

    def test_reject_restore_purge_flow(self):
        eid, _ = self._pending_with_media()
        self.login()
        h = {'X-CSRF-Token': self.csrf()}
        r = self.client.post(f'/api/review/{eid}/reject', headers=h)
        self.assertEqual(r.status_code, 200)
        row = self.db.execute('SELECT status, trashed_at FROM entries WHERE id=?', (eid,)).fetchone()
        self.assertEqual(row['status'], 'trashed')
        self.assertIsNotNone(row['trashed_at'])
        # Viewer cannot see trashed media
        self.login('viewer-password')
        m = self.db.execute('SELECT filepath FROM media WHERE entry_id=?', (eid,)).fetchone()
        self.assertEqual(self.client.get(f'/uploads/{m["filepath"]}').status_code, 404)
        # Restore -> pending again
        self.login()
        r = self.client.post(f'/api/review/{eid}/restore', headers={'X-CSRF-Token': self.csrf()})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.db.execute('SELECT status FROM entries WHERE id=?', (eid,)).fetchone()['status'],
                         'pending')
        # Permanent delete via existing API
        r = self.client.delete(f'/api/entries/{eid}', headers={'X-CSRF-Token': self.csrf()})
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(self.db.execute('SELECT 1 FROM entries WHERE id=?', (eid,)).fetchone())

    def test_batch_approve(self):
        e1, _ = ns.import_day(self.db, '2026-08-01', [self.cand('b1.jpg')])
        e2, _ = ns.import_day(self.db, '2026-08-02', [self.cand('b2.jpg', exif_date='2026:08:02 10:00:00')])
        self.login()
        r = self.client.post('/api/review/approve-batch',
                             json={'ids': [e1, e2], 'csrf_token': self.csrf()})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()['approved'], 2)

    def test_manual_upload_still_published(self):
        self.login()
        r = self.client.post('/api/entries', data={
            'title': '手动', 'content': '内容', 'entry_date': '2026-08-01',
            'csrf_token': self.csrf()})
        self.assertEqual(r.status_code, 200)
        eid = r.get_json()['id']
        row = self.db.execute('SELECT status, source FROM entries WHERE id=?', (eid,)).fetchone()
        self.assertEqual(row['status'], 'published')
        self.assertEqual(row['source'], 'manual')


class TestNotify(NasTestBase):
    def test_debounce_and_aggregate(self):
        e1, _ = ns.import_day(self.db, '2026-08-01', [self.cand('n1.jpg')])
        with mock.patch.object(ns, 'NOTIFY_CHANNEL', 'bark'), \
             mock.patch.object(ns, 'NOTIFY_BARK_URL', 'https://api.day.app/testkey'), \
             mock.patch.object(ns.urllib.request, 'urlopen') as up:
            up.return_value = mock.MagicMock()
            self.assertTrue(ns.maybe_notify(self.db, [e1]))
            self.assertEqual(up.call_count, 1)
            payload = json.loads(up.call_args[0][0].data)
            self.assertEqual(payload['device_key'], 'testkey')
            self.assertIn('待审核', payload['title'])
            # Second call within interval: debounced
            self.assertFalse(ns.maybe_notify(self.db, [e1]))
            self.assertEqual(up.call_count, 1)

    def test_channel_none_no_send(self):
        e1, _ = ns.import_day(self.db, '2026-08-01', [self.cand('n2.jpg')])
        with mock.patch.object(ns.urllib.request, 'urlopen') as up:
            self.assertFalse(ns.maybe_notify(self.db, [e1]))
            up.assert_not_called()


class TestMountHealth(NasTestBase):
    def test_non_mount_rejected(self):
        ok, msg = ns.mount_ok(self.inbox)  # plain dir, not a mount point
        self.assertFalse(ok)
        self.assertIn('挂载', msg)

    def test_missing_dir_rejected(self):
        ok, _ = ns.mount_ok(os.path.join(self.tmp, 'nope'))
        self.assertFalse(ok)


if __name__ == '__main__':
    unittest.main()

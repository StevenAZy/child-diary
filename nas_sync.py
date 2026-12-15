#!/usr/bin/env python3
"""NAS photo auto-import worker (docs/NAS_AUTO_IMPORT.md).

Scans a read-only NAS inbox, filters photos containing the child via face
recognition, deduplicates (exact SHA256 + perceptual dHash), groups by EXIF
capture date (<= NAS_MAX_PHOTOS_PER_ENTRY per entry, quality-first selection)
and creates pending entries for admin review.

CLI:
  python nas_sync.py                 # resident loop
  python nas_sync.py --once          # single round then exit
  python nas_sync.py --once --full   # force full scan
  python nas_sync.py --add-ref PATH  # add a child reference photo
  python nas_sync.py --test-notify   # send a Bark test push
  python nas_sync.py --mock-face     # pipeline dry-run without model/refs
"""
import os
# Must be set before importing app: skips video-recovery threads in worker.
os.environ['NAS_SYNC_WORKER'] = '1'

import argparse
import hashlib
import json
import logging
import shutil
import sys
import time
import urllib.request
from datetime import datetime, timedelta

from PIL import Image, ImageFilter, ImageOps
from werkzeug.utils import secure_filename

import app as appmod
from app import (connect_db, extract_image_date, compress_image,
                 convert_heic, generate_thumbnail)

log = logging.getLogger('nas_sync')
logging.basicConfig(level=logging.INFO,
                    format='%(asctime)s %(levelname)s %(name)s: %(message)s')

# ---- configuration (docs §8) ----
INBOX = os.environ.get('NAS_INBOX_PATH', '/nas-inbox')
SYNC_INTERVAL = int(os.environ.get('NAS_SYNC_INTERVAL', '300'))
BATCH_SIZE = int(os.environ.get('NAS_BATCH_SIZE', '50'))
BATCH_SLEEP = float(os.environ.get('NAS_BATCH_SLEEP', '2'))
MIN_FILE_SIZE = int(os.environ.get('NAS_MIN_FILE_SIZE', '51200'))
FACE_THRESHOLD = float(os.environ.get('NAS_FACE_THRESHOLD', '0.40'))
FACE_MODEL_DIR = os.environ.get('NAS_FACE_MODEL_DIR', '/data/models/buffalo_l')
START_DATE = os.environ.get('NAS_START_DATE', '2026-07-24')
TITLE_TEMPLATE = os.environ.get('NAS_ENTRY_TITLE_TEMPLATE', '{m}月{d}日 · 自动导入')
TRASH_DAYS = int(os.environ.get('NAS_TRASH_DAYS', '3'))
MAX_PHOTOS = int(os.environ.get('NAS_MAX_PHOTOS_PER_ENTRY', '9'))
PHASH_THRESHOLD = int(os.environ.get('NAS_PHASH_THRESHOLD', '10'))
FULL_SCAN_HOURS = int(os.environ.get('NAS_FULL_SCAN_HOURS', '24'))
FULL_SCAN_AT = os.environ.get('NAS_FULL_SCAN_AT', '03:30')
HEAVY_WINDOW = os.environ.get('NAS_HEAVY_WINDOW', '01:00-07:00')
HEAVY_BACKLOG = 100  # unprocessed files above this count defer to night window
NOTIFY_CHANNEL = os.environ.get('NAS_NOTIFY_CHANNEL', 'none')
NOTIFY_BARK_URL = os.environ.get('NAS_NOTIFY_BARK_URL', '')
NOTIFY_MIN_INTERVAL = int(os.environ.get('NAS_NOTIFY_MIN_INTERVAL', '3600'))

IMAGE_EXTS = {'jpg', 'jpeg', 'png', 'heic', 'heif'}
# Conclusions that are final: rescan skips these without re-processing.
TERMINAL_ACTIONS = {'imported', 'dup', 'no_face', 'not_child', 'no_date',
                    'before_start', 'similar_dup', 'culled'}
MAX_FAILED_ATTEMPTS = 3


def db_path():
    return appmod.app.config['DATABASE']


def upload_dir():
    return appmod.app.config['UPLOAD_FOLDER']


# ---- hashing / perceptual dedup ----

def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def dhash_image(path):
    """64-bit difference hash (docs §5): similar-looking images get similar
    hashes regardless of recompression/resizing."""
    img = Image.open(path)
    img = ImageOps.exif_transpose(img).convert('L').resize((9, 8), Image.Resampling.LANCZOS)
    px = img.tobytes()
    bits = 0
    for r in range(8):
        for c in range(8):
            bits = (bits << 1) | (1 if px[r * 9 + c] > px[r * 9 + c + 1] else 0)
    return bits


def phash_hex(bits):
    return f'{bits:016x}'


def hamming(a, b):
    return bin(a ^ b).count('1')


def quality_score(path):
    """(sharpness, resolution, exposure) — bigger is better, compared as a
    tuple so sharpness wins first (docs: quality-first, never 'first file').
    Pure PIL so unit tests need no numpy/opencv."""
    img = Image.open(path)
    img = ImageOps.exif_transpose(img)
    w, h = img.size
    g = img.convert('L')
    g.thumbnail((1024, 1024), Image.Resampling.LANCZOS)
    # Sharpness: variance of a Laplacian-filtered image (via histogram).
    lap = g.filter(ImageFilter.Kernel((3, 3), [0, 1, 0, 1, -4, 1, 0, 1, 0],
                                      scale=1, offset=128))
    hist = lap.histogram()
    n = sum(hist) or 1
    mean = sum(i * v for i, v in enumerate(hist)) / n
    var = sum(v * (i - mean) ** 2 for i, v in enumerate(hist)) / n
    # Exposure: penalize very dark / very bright mean luma.
    gh = g.histogram()
    gm = sum(i * v for i, v in enumerate(gh)) / n
    penalty = 0.0
    if gm < 50:
        penalty = (50 - gm) / 50
    elif gm > 210:
        penalty = (gm - 210) / 45
    return (var, w * h, -penalty)


def cluster_similar(items, threshold):
    """Single-linkage clustering by dHash hamming distance. items: list of
    dicts with 'phash' (int). Returns list of clusters (lists of items)."""
    parent = list(range(len(items)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            if hamming(items[i]['phash'], items[j]['phash']) <= threshold:
                ri, rj = find(i), find(j)
                if ri != rj:
                    parent[ri] = rj
    groups = {}
    for i in range(len(items)):
        groups.setdefault(find(i), []).append(items[i])
    return list(groups.values())


def pick_spread(items, k):
    """Pick k items spread across the (time-sorted) list so different time
    slots are covered; items must already be sorted by capture time."""
    if len(items) <= k:
        return list(items), []
    idxs = [round(i * (len(items) - 1) / (k - 1)) for i in range(k)] if k > 1 else [len(items) // 2]
    idxs = sorted(set(idxs))
    chosen = [items[i] for i in idxs]
    rest = [it for i, it in enumerate(items) if i not in set(idxs)]
    return chosen, rest


def capture_time(path):
    """Best-effort capture datetime for intra-day ordering (EXIF, then
    filename HHMMSS, then mtime)."""
    try:
        img = Image.open(path)
        exif = img.getexif()
        if exif:
            ifd = exif.get_ifd(0x8769)
            for tag in (36867, 36868):
                v = ifd.get(tag)
                if v:
                    try:
                        return datetime.strptime(str(v).strip(), '%Y:%m:%d %H:%M:%S')
                    except ValueError:
                        pass
    except Exception:
        pass
    import re
    m = re.search(r'(?<!\d)(20\d{6})_(\d{6})(?!\d)', os.path.basename(path))
    if m:
        try:
            return datetime.strptime(m.group(1) + m.group(2), '%Y%m%d%H%M%S')
        except ValueError:
            pass
    try:
        return datetime.fromtimestamp(os.path.getmtime(path))
    except OSError:
        return datetime.min


# ---- face recognition ----

class FaceEngine:
    """InsightFace buffalo_l wrapper. mock=True bypasses the model entirely
    (pipeline dry-runs / unit tests)."""

    def __init__(self, model_dir=None, mock=False, threshold=None):
        self.model_dir = model_dir or FACE_MODEL_DIR
        self.mock = mock
        self.threshold = FACE_THRESHOLD if threshold is None else threshold
        self.refs = []          # list of normed 512-d embeddings (list[float])
        self._face = None

    def load(self):
        if self.mock:
            return
        import numpy as np  # noqa: F401  (worker dependency)
        from insightface.app import FaceAnalysis
        root = os.path.dirname(os.path.dirname(self.model_dir))
        name = os.path.basename(self.model_dir)
        self._face = FaceAnalysis(name=name, root=root,
                                  allowed_modules=['detection', 'recognition'],
                                  providers=['CPUExecutionProvider'])
        self._face.prepare(ctx_id=-1, det_size=(640, 640))

    def load_refs(self, db):
        import struct
        self.refs = []
        for r in db.execute('SELECT embedding FROM nas_face_refs'):
            blob = r['embedding']
            self.refs.append(list(struct.unpack(f'{len(blob) // 4}f', blob)))
        return len(self.refs)

    def _detect(self, path):
        import numpy as np
        img = Image.open(path)
        img = ImageOps.exif_transpose(img).convert('RGB')
        w, h = img.size
        if max(w, h) > 640:
            ratio = 640 / max(w, h)
            img = img.resize((int(w * ratio), int(h * ratio)), Image.Resampling.LANCZOS)
        arr = np.array(img)[:, :, ::-1]  # RGB -> BGR
        return self._face.get(arr)

    def analyze(self, path):
        """Return (has_face, matched, similarity, embeddings[list[list[float]]])."""
        if self.mock:
            return 1, 1, 0.99, []
        faces = self._detect(path)
        if not faces:
            return 0, 0, 0.0, []
        embs = [f.normed_embedding.tolist() for f in faces]
        best = 0.0
        for e in embs:
            for ref in self.refs:
                sim = sum(a * b for a, b in zip(e, ref))
                best = max(best, sim)
        return 1, int(best >= self.threshold), best, embs

    def add_ref(self, db, path):
        """Extract the largest face from a reference photo and store it."""
        if self.mock:
            raise RuntimeError('mock 模式无法提取真实基准照')
        faces = self._detect(path)
        if not faces:
            raise RuntimeError(f'未检测到人脸: {path}')
        face = max(faces, key=lambda f: (f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1]))
        emb = face.normed_embedding.astype('float32').tobytes()
        db.execute('INSERT INTO nas_face_refs (label, embedding) VALUES (?,?)',
                   (os.path.basename(path), emb))
        db.commit()
        self.load_refs(db)
        return len(self.refs)


# ---- state / logging helpers ----

def get_state(db):
    db.execute('INSERT OR IGNORE INTO nas_sync_state (id) VALUES (1)')
    db.commit()
    return db.execute('SELECT * FROM nas_sync_state WHERE id=1').fetchone()


def set_state(db, **kw):
    if not kw:
        return
    sets = ','.join(f'{k}=?' for k in kw)
    db.execute(f'UPDATE nas_sync_state SET {sets} WHERE id=1', tuple(kw.values()))
    db.commit()


def log_action(db, path, sha, action, entry_id=None, detail=''):
    # Independent connection: import logs stay durable even when the day's
    # import transaction rolls back (WAL + busy_timeout handle concurrency).
    ldb = connect_db(db_path())
    try:
        ldb.execute('INSERT INTO nas_import_log (source_path, source_hash, entry_id, action, detail) '
                    'VALUES (?,?,?,?,?)', (path, sha, entry_id, action, detail))
        ldb.commit()
    finally:
        ldb.close()


def known_conclusion(db, sha):
    """Return a terminal action string if this hash was already processed."""
    if db.execute('SELECT 1 FROM media WHERE source_hash=?', (sha,)).fetchone():
        return 'dup'
    row = db.execute('SELECT matched, has_face FROM nas_face_cache WHERE source_hash=?', (sha,)).fetchone()
    if row:
        if not row['has_face']:
            return 'no_face'
        if not row['matched']:
            return 'not_child'
    row = db.execute('SELECT action, COUNT(*) c FROM nas_import_log WHERE source_hash=? '
                     'GROUP BY action ORDER BY c DESC', (sha,)).fetchall()
    for r in row:
        if r['action'] in TERMINAL_ACTIONS:
            return r['action']
        if r['action'] == 'failed' and r['c'] >= MAX_FAILED_ATTEMPTS:
            return 'failed'
    return None


# ---- scanning ----

def mount_ok(inbox):
    """ismount + readability probe (docs §3.3). Never treat a broken mount
    as 'no new photos'."""
    if not os.path.ismount(inbox):
        return False, 'NAS 挂载不可用（非挂载点）'
    try:
        entries = os.listdir(inbox)
    except OSError as e:
        return False, f'NAS 挂载不可读: {e}'
    if not entries:
        return False, 'NAS 挂载目录为空'
    return True, ''


def scan_inbox(inbox, cursor_ts=None):
    """Yield (path, mtime) for candidate images; incremental when cursor_ts
    is given (mtime > cursor), otherwise full."""
    out = []
    for root, _dirs, files in os.walk(inbox):
        for fn in files:
            ext = fn.rsplit('.', 1)[-1].lower() if '.' in fn else ''
            if ext not in IMAGE_EXTS:
                continue
            path = os.path.join(root, fn)
            try:
                st = os.stat(path)
            except OSError:
                continue
            if st.st_size < MIN_FILE_SIZE:
                continue
            if cursor_ts is not None and st.st_mtime <= cursor_ts:
                continue
            out.append((path, st.st_mtime))
    return out


def in_heavy_window(now=None):
    now = now or datetime.now()
    try:
        a, b = HEAVY_WINDOW.split('-')
        t1 = datetime.strptime(a.strip(), '%H:%M').time()
        t2 = datetime.strptime(b.strip(), '%H:%M').time()
    except ValueError:
        return True
    t = now.time()
    if t1 <= t2:
        return t1 <= t <= t2
    return t >= t1 or t <= t2  # overnight window


def due_full_scan(state, now=None):
    now = now or datetime.now()
    last = state['last_full_scan_at'] if 'last_full_scan_at' in state.keys() else None
    try:
        hh, mm = map(int, FULL_SCAN_AT.split(':'))
    except ValueError:
        hh, mm = 3, 30
    if now.hour * 60 + now.minute < hh * 60 + mm:
        return False
    if last:
        try:
            if datetime.strptime(last[:19], '%Y-%m-%d %H:%M:%S').date() >= now.date():
                return False
        except ValueError:
            pass
    return True


# ---- per-day import ----

def _find_target_entry(db, date):
    """Reuse a pending NAS entry with free slots, else create a new pending
    one ('· 补充' when the day already has entries). Returns (row, slots)."""
    rows = db.execute("SELECT * FROM entries WHERE entry_date=? AND source='nas' "
                      'ORDER BY id DESC', (date,)).fetchall()
    for r in rows:
        if r['status'] == 'pending':
            cnt = db.execute('SELECT COUNT(*) FROM media WHERE entry_id=?', (r['id'],)).fetchone()[0]
            if cnt < MAX_PHOTOS:
                return r, MAX_PHOTOS - cnt
    title = TITLE_TEMPLATE.format(m=int(date[5:7]), d=int(date[8:10]))
    if rows:
        title += ' · 补充'
    cur = db.execute("INSERT INTO entries (title, content, entry_date, source, status) "
                     "VALUES (?,?,?,?, 'pending')",
                     (title, '自动导入', date, 'nas'))
    eid = cur.lastrowid
    row = db.execute('SELECT * FROM entries WHERE id=?', (eid,)).fetchone()
    return row, MAX_PHOTOS


def _import_one(db, eid, cand, edir):
    """Copy + convert + compress + thumbnail + INSERT media. Returns media id.
    Raises on failure; caller cleans up."""
    src = cand['path']
    fn = secure_filename(os.path.basename(src)) or 'photo.jpg'
    ts = datetime.now().strftime('%H%M%S%f')
    new_fn = f'{ts}_{fn}'
    fpath = os.path.join(edir, new_fn)
    shutil.copy2(src, fpath)
    try:
        # Preserve untouched original (same convention as manual uploads).
        orig_dir = os.path.join(edir, 'originals')
        os.makedirs(orig_dir, exist_ok=True)
        shutil.copy2(fpath, os.path.join(orig_dir, new_fn))
        ext = new_fn.rsplit('.', 1)[1].lower()
        if ext in ('heic', 'heif'):
            result = convert_heic(fpath)
            if not result:
                raise RuntimeError('HEIC 转换失败')
            fpath = result
            new_fn = os.path.basename(result)
        compress_image(fpath, max_size=1200, quality=80)
        thumb_fn = new_fn.rsplit('.', 1)[0] + '_thumb.jpg'
        thumb_path = os.path.join(edir, thumb_fn)
        generate_thumbnail(fpath, thumb_path, size=400)
        poster = f'{eid}/{thumb_fn}' if os.path.exists(thumb_path) else ''
        cur = db.execute('INSERT INTO media (entry_id, filename, filepath, media_type, poster, '
                         'status, source_hash, source_path, phash) VALUES (?,?,?,?,?,?,?,?,?)',
                         (eid, fn, f'{eid}/{new_fn}', 'image', poster, 'ready',
                          cand['hash'], src, phash_hex(cand['phash'])))
        return cur.lastrowid
    except Exception:
        # Clean partial artifacts of this file before propagating.
        for p in (fpath, os.path.join(edir, 'originals', new_fn)):
            try:
                if os.path.exists(p):
                    os.remove(p)
            except OSError:
                pass
        raise


def import_day(db, date, cands, updir=None):
    """Dedup + quality-select + cap + import one day's candidates.
    cands: [{'path','hash','similarity'}]. Returns (entry_id, imported_count).
    All DB writes commit atomically at the end; failures roll back."""
    updir = updir or upload_dir()
    if not cands:
        return None, 0
    logs = []  # deferred: flushed after commit so the day stays one transaction
    target, slots = _find_target_entry(db, date)
    eid = target['id']
    edir = os.path.join(updir, str(eid))
    os.makedirs(edir, exist_ok=True)
    existing = [int(r['phash'], 16) for r in
                db.execute("SELECT phash FROM media WHERE entry_id=? AND phash != ''", (eid,))]
    # Perceptual features for candidates.
    for c in cands:
        c['phash'] = dhash_image(c['path'])
        c['quality'] = quality_score(c['path'])
        c['time'] = capture_time(c['path'])
    kept = []
    for cluster in cluster_similar(cands, PHASH_THRESHOLD):
        best = max(cluster, key=lambda c: c['quality'])
        kept.append(best)
        for c in cluster:
            if c is not best:
                logs.append((c['path'], c['hash'], 'similar_dup', eid,
                             f'kept={os.path.basename(best["path"])}'))
    final = []
    for c in kept:
        if any(hamming(c['phash'], p) <= PHASH_THRESHOLD for p in existing):
            logs.append((c['path'], c['hash'], 'similar_dup', eid, 'similar to existing media'))
        else:
            final.append(c)
    final.sort(key=lambda c: c['time'])
    chosen, culled = pick_spread(final, slots)
    for c in culled:
        logs.append((c['path'], c['hash'], 'culled', eid, f'cap={MAX_PHOTOS}'))
    imported = 0
    created_new = target['content'] == '自动导入' and not db.execute(
        'SELECT 1 FROM media WHERE entry_id=?', (eid,)).fetchone()
    try:
        for c in chosen:
            try:
                _import_one(db, eid, c, edir)
                logs.append((c['path'], c['hash'], 'imported', eid, ''))
                imported += 1
            except Exception as e:
                log.exception('import failed: %s', c['path'])
                logs.append((c['path'], c['hash'], 'failed', eid, str(e)[:500]))
        if imported == 0:
            # Nothing landed: drop the freshly created empty entry.
            if created_new:
                db.execute('DELETE FROM entries WHERE id=?', (eid,))
            db.commit()
            for lg in logs:
                log_action(db, *lg)
            return None, 0
        if created_new:
            db.execute('UPDATE entries SET content=? WHERE id=?',
                       (f'自动导入 {imported} 张照片', eid))
        db.commit()
    except Exception:
        db.rollback()
        for lg in logs:
            try:
                log_action(db, *lg)
            except Exception:
                pass
        raise
    for lg in logs:
        log_action(db, *lg)
    return eid, imported


# ---- trash ----

def purge_trashed(db, updir=None, days=None, now=None):
    """Permanently delete trashed entries older than `days` (docs §5)."""
    updir = updir or upload_dir()
    days = TRASH_DAYS if days is None else days
    now = now or datetime.now()
    cutoff = (now - timedelta(days=days)).strftime('%Y-%m-%d %H:%M:%S')
    rows = db.execute("SELECT id FROM entries WHERE status='trashed' AND trashed_at <= ?",
                      (cutoff,)).fetchall()
    for r in rows:
        eid = r['id']
        edir = os.path.join(updir, str(eid))
        if os.path.isdir(edir):
            shutil.rmtree(edir, ignore_errors=True)
        db.execute('DELETE FROM entries WHERE id=?', (eid,))  # media cascades (FK)
        log.info('trash purged: entry %s', eid)
    if rows:
        db.commit()
    return len(rows)


# ---- notification (docs §14) ----

def notify_bark(title, body, click_url='', bark_url=None):
    base = (bark_url or NOTIFY_BARK_URL).rstrip('/')
    if not base:
        return False
    payload = json.dumps({
        'device_key': base.rsplit('/', 1)[-1],
        'title': title, 'body': body, 'url': click_url,
        'group': 'child-diary', 'sound': 'minuet', 'level': 'active',
    }).encode()
    req = urllib.request.Request('https://api.day.app/push', data=payload,
                                 headers={'Content-Type': 'application/json'})
    try:
        urllib.request.urlopen(req, timeout=5)
        return True
    except Exception as e:
        log.warning('bark push failed: %s', e)
        return False


def maybe_notify(db, new_entry_ids, site_url=''):
    """Aggregated, debounced push for newly created pending entries."""
    if NOTIFY_CHANNEL != 'bark' or not new_entry_ids:
        return False
    state = get_state(db)
    last = state['last_notify_at']
    now = datetime.now()
    if last:
        try:
            if (now - datetime.strptime(last[:19], '%Y-%m-%d %H:%M:%S')).total_seconds() < NOTIFY_MIN_INTERVAL:
                return False
        except ValueError:
            pass
    ph = ','.join('?' * len(new_entry_ids))
    rows = db.execute(f'SELECT * FROM entries WHERE id IN ({ph})', new_entry_ids).fetchall()
    if not rows:
        return False
    dates = sorted(r['entry_date'] for r in rows)
    n_media = db.execute(f'SELECT COUNT(*) FROM media WHERE entry_id IN ({ph})',
                         new_entry_ids).fetchone()[0]
    span = dates[0] if dates[0] == dates[-1] else f'{dates[0]} ~ {dates[-1]}'
    preview = rows[0]['content'][:40]
    body = f'{span}，共 {n_media} 张照片。草稿预览：{preview}'
    ok = notify_bark(f'📥 新增 {len(rows)} 条待审核', body,
                     f'{site_url}/admin/review' if site_url else '')
    if ok:
        set_state(db, last_notify_at=now.strftime('%Y-%m-%d %H:%M:%S'))
    return ok


# ---- main round ----

def run_round(db, engine, full=False, now=None):
    """One scan→filter→group→import round. Returns stats dict."""
    now = now or datetime.now()
    stats = {'scanned': 0, 'skipped': 0, 'imported': 0, 'new_entries': []}
    ok, msg = mount_ok(INBOX)
    if not ok:
        set_state(db, status='error', message=msg, last_scan_at=str(now))
        log.error(msg)
        return stats
    if not engine.mock and not engine.refs:
        set_state(db, status='error', message='请先添加孩子基准照（--add-ref）',
                  last_scan_at=str(now))
        return stats
    state = get_state(db)
    if not full and due_full_scan(state, now):
        full = True
    cursor_ts = None
    if not full and state['cursor']:
        try:
            cursor_ts = float(state['cursor'])
        except ValueError:
            cursor_ts = None
    set_state(db, status='scanning', last_scan_at=str(now))
    files = scan_inbox(INBOX, cursor_ts)
    stats['scanned'] = len(files)
    if len(files) > HEAVY_BACKLOG and not in_heavy_window(now):
        # 积压重活无论增量/全量都延后到夜间窗口（首次启动无全量记录时
        # due_full_scan 会置 full=True，不能因此豁免延后）
        set_state(db, status='idle',
                  message=f'积压 {len(files)} 张，延后至夜间窗口 {HEAVY_WINDOW}')
        return stats
    groups = {}
    max_mtime = cursor_ts or 0
    for i, (path, mtime) in enumerate(files):
        max_mtime = max(max_mtime, mtime)
        if i and i % BATCH_SIZE == 0:
            time.sleep(BATCH_SLEEP)
        sha = ''
        try:
            sha = sha256_file(path)
            prior = known_conclusion(db, sha)
            if prior:
                stats['skipped'] += 1
                continue
            date = extract_image_date(path, allow_fallback=False)
            if not date or date < '2000-01-01':
                log_action(db, path, sha, 'no_date')
                stats['skipped'] += 1
                continue
            if date < START_DATE:
                log_action(db, path, sha, 'before_start')
                stats['skipped'] += 1
                continue
            has_face, matched, sim, embs = engine.analyze(path)
            db.execute('INSERT OR REPLACE INTO nas_face_cache '
                       '(source_hash, source_path, has_face, matched, similarity, embeddings, updated_at) '
                       'VALUES (?,?,?,?,?,?,?)',
                       (sha, path, has_face, matched, sim, json.dumps(embs), str(now)))
            db.commit()
            if not has_face:
                log_action(db, path, sha, 'no_face')
                stats['skipped'] += 1
                continue
            if not matched:
                log_action(db, path, sha, 'not_child')
                stats['skipped'] += 1
                continue
            groups.setdefault(date, []).append({'path': path, 'hash': sha, 'similarity': sim})
        except Exception as e:
            log.exception('process failed: %s', path)
            try:
                log_action(db, path, sha, 'failed', detail=str(e)[:500])
            except Exception:
                pass
    set_state(db, status='importing')
    for date in sorted(groups):
        try:
            eid, n = import_day(db, date, groups[date])
            if eid and n:
                stats['imported'] += n
                if eid not in stats['new_entries']:
                    stats['new_entries'].append(eid)
        except Exception:
            log.exception('import_day failed: %s', date)
    purge_trashed(db, now=now)
    set_state(db, status='idle', message='', cursor=str(max_mtime),
              last_success_at=str(now),
              imported_total=get_state(db)['imported_total'] + stats['imported'],
              skipped_total=get_state(db)['skipped_total'] + stats['skipped'])
    if full:
        set_state(db, last_full_scan_at=str(now))
    maybe_notify(db, stats['new_entries'], os.environ.get('NAS_SITE_URL', ''))
    log.info('round done: %s', stats)
    return stats


def main():
    ap = argparse.ArgumentParser(description='NAS photo auto-import worker')
    ap.add_argument('--once', action='store_true', help='single round then exit')
    ap.add_argument('--full', action='store_true', help='force full scan')
    ap.add_argument('--add-ref', metavar='PATH', help='add child reference photo')
    ap.add_argument('--test-notify', action='store_true', help='send Bark test push')
    ap.add_argument('--mock-face', action='store_true', help='skip model (pipeline dry-run)')
    args = ap.parse_args()

    db = connect_db(db_path())
    engine = FaceEngine(mock=args.mock_face)

    if args.test_notify:
        ok = notify_bark('child-diary 📥', 'Bark 通知通道测试成功 ✅')
        print('推送成功' if ok else '推送失败（检查 NAS_NOTIFY_BARK_URL）')
        sys.exit(0 if ok else 1)

    if args.add_ref:
        engine.load()
        n = engine.add_ref(db, args.add_ref)
        print(f'基准照已添加，当前共 {n} 张')
        return

    if os.environ.get('NAS_SYNC_ENABLED', '0') != '1' and not args.once:
        log.info('NAS_SYNC_ENABLED != 1，worker 不启动')
        return
    engine.load()
    engine.load_refs(db)
    if not engine.mock and not engine.refs:
        set_state(db, status='error', message='请先添加孩子基准照（--add-ref）')
        log.error('无基准照，退出。使用 --add-ref 添加孩子照片')
        sys.exit(1)

    if args.once:
        run_round(db, engine, full=args.full)
        return
    log.info('worker started: inbox=%s interval=%ss start_date=%s', INBOX, SYNC_INTERVAL, START_DATE)
    while True:
        try:
            run_round(db, engine)
        except Exception:
            log.exception('round crashed')
            try:
                set_state(db, status='error', message='round crashed, see logs')
            except Exception:
                pass
        time.sleep(SYNC_INTERVAL)


if __name__ == '__main__':
    main()

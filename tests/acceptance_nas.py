#!/usr/bin/env python3
"""端到端验收脚本（docs §15.4，联调环境专用）。

前提：make nas-test-up 已启动联调环境（端口 5001，与生产并行），worker 已导入 fixture。
用法：venv/bin/python tests/acceptance_nas.py [base_url]
"""
import http.cookiejar
import json
import re
import sqlite3
import sys
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else 'http://localhost:5001'
DB = 'data-test/diary.db'
PASS, FAIL = [], []


def check(name, cond):
    (PASS if cond else FAIL).append(name)
    print(('✅' if cond else '❌'), name)


class Client:
    def __init__(self):
        self.cj = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cj))

    def req(self, path, data=None, method=None, headers=None):
        url = BASE + path
        body = None
        hdrs = dict(headers or {})
        if data is not None:
            if isinstance(data, dict):
                body = json.dumps(data).encode()
                hdrs['Content-Type'] = 'application/json'
            else:
                body = data
        r = urllib.request.Request(url, data=body, method=method, headers=hdrs)
        try:
            resp = self.op.open(r, timeout=15)
            return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def login(self, password):
        _, html = self.req('/login')
        m = re.search(rb'name="csrf_token" value="([^"]+)"', html)
        token = m.group(1).decode()
        form = f'password={password}&csrf_token={token}'.encode()
        st, _ = self.req('/login', data=form,
                         headers={'Content-Type': 'application/x-www-form-urlencoded'})
        return st == 200

    def csrf(self):
        for c in self.cj:
            pass
        # token lives in session; login page renders name="csrf_token"
        _, html = self.req('/login')
        m = re.search(rb'name="csrf_token" value="([^"]+)"', html)
        return m.group(1).decode() if m else None


db = sqlite3.connect(DB)
db.row_factory = sqlite3.Row
pending = [r['id'] for r in db.execute("SELECT id FROM entries WHERE status='pending' ORDER BY id")]
check('worker 已产生 pending 条目', len(pending) >= 2)
eid_a, eid_b = pending[0], pending[1]
media = db.execute('SELECT filepath, poster FROM media WHERE entry_id=?', (eid_a,)).fetchone()

admin = Client()
check('管理员登录', admin.login('test-password'))
st, html = admin.req('/admin/review')
check('审核页可访问', st == 200 and '待审核'.encode() in html)
check('审核页含 pending 条目', f'/api/review/{eid_a}/approve'.encode() in html or str(eid_a).encode() in html)

# 时间线不显示 pending
_, tl = admin.req('/')
check('时间线隐藏 pending', f'/edit/{eid_a}'.encode() not in tl)

# viewer 看不到 pending 媒体
viewer = Client()
check('viewer 登录', viewer.login('viewer-password'))
st, _ = viewer.req(f'/uploads/{media["filepath"]}')
check('viewer 访问 pending 媒体被拒 (404)', st == 404)
st, _ = admin.req(f'/uploads/{media["filepath"]}')
check('管理员可访问 pending 媒体', st == 200)

# CSRF 防护
st, _ = admin.req(f'/api/review/{eid_a}/approve', data={})
check('无 CSRF 拒绝 (403)', st == 403)

# 通过 → 上时间线
token = admin.csrf()
st, body = admin.req(f'/api/review/{eid_a}/approve', data={},
                     headers={'X-CSRF-Token': token})
check('审核通过 API', st == 200)
_, tl = admin.req('/')
check('通过后上时间线', f'/edit/{eid_a}'.encode() in tl)
st, _ = viewer.req(f'/uploads/{media["filepath"]}')
check('通过后 viewer 可见媒体', st == 200)

# 拒绝 → 回收站 → 恢复
st, _ = admin.req(f'/api/review/{eid_b}/reject', data={}, headers={'X-CSRF-Token': token})
check('拒绝 API', st == 200)
row = db.execute('SELECT status, trashed_at FROM entries WHERE id=?', (eid_b,)).fetchone()
check('拒绝后进回收站', row['status'] == 'trashed' and row['trashed_at'])
_, html = admin.req('/admin/review')
check('回收站 tab 有内容', '恢复'.encode() in html)
m_b = db.execute('SELECT filepath FROM media WHERE entry_id=?', (eid_b,)).fetchone()
st, _ = viewer.req(f'/uploads/{m_b["filepath"]}')
check('trashed 媒体 viewer 不可见', st == 404)
st, _ = admin.req(f'/api/review/{eid_b}/restore', data={}, headers={'X-CSRF-Token': token})
check('恢复 API', st == 200)
check('恢复回 pending', db.execute('SELECT status FROM entries WHERE id=?', (eid_b,)).fetchone()['status'] == 'pending')

# 批量通过
rest = [r['id'] for r in db.execute("SELECT id FROM entries WHERE status='pending'")]
st, body = admin.req('/api/review/approve-batch', data={'ids': rest},
                     headers={'X-CSRF-Token': token})
check('批量通过', st == 200 and json.loads(body)['approved'] == len(rest))

# 手动上传回归：仍直接 published（API 收 form 表单）
form = f'title=验收手动条目&content=回归测试&entry_date=2026-08-05&csrf_token={token}'.encode()
st, body = admin.req('/api/entries', data=form,
                     headers={'Content-Type': 'application/x-www-form-urlencoded'})
check('手动创建条目', st == 200)
new_id = json.loads(body)['id']
row = db.execute('SELECT status, source FROM entries WHERE id=?', (new_id,)).fetchone()
check('手动条目仍 published/manual', row['status'] == 'published' and row['source'] == 'manual')
# 清理验收手动条目
admin.req(f'/api/entries/{new_id}', method='DELETE', headers={'X-CSRF-Token': token})

print(f'\n结果：{len(PASS)} 通过 / {len(FAIL)} 失败')
if FAIL:
    print('失败项:', FAIL)
    sys.exit(1)

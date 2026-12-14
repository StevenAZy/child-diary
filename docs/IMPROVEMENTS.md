# Child Diary 代码审查与改进计划

> 审查日期:2026-12-14
> 审查范围:app.py、backup.py、templates/、test_app.py、部署配置
> 现状:22 个单元测试全部通过;工作区干净,无未提交文件。

优先级定义:
- **P0** — 实际 Bug / 数据完整性 / 数据丢失风险,应尽快修复
- **P1** — 安全加固 / 明显体验与性能问题 / 可靠性隐患,近期安排
- **P2** — 工程化 / 代码质量 / 长期可维护性,有空再做

---

## 进度(2026-12-14)

- ✅ **P0 全部完成**:#1 EXIF、#2+#3 视频转换状态机、#4 WAL、#5 删 sanitize
- ✅ **P1 全部完成**:#6 临时日期、#7 HEIC EXIF、#8 隐私(全站登录 + 只读访客角色 + noindex)、#9 限流持久化、#10 cookie/CSRF、#11 分页、#12 保留原图、#13 增量备份、#14 配置对齐、#15 init_db(随 P0 #2+#3 一并解决)
- ✅ **P2 全部完成**:#16 CSP nonce(内联 onclick 全部重构为事件监听)、#17 JS 去重(static/upload.js)、#18 测试完善(requirements-dev + 媒体 API 覆盖)、#19 CI(GitHub Actions: ruff + pytest + node 语法检查)、#20 连接管理(flask.g + teardown)

测试:89 个(test_app 84 + test_backup 5),全部通过;ruff 无告警。每项修复均单独分支 → 测试 → 合并回 improvements/priority-fixes → 删除分支。

🎉 审查发现的 20 项问题全部处理完毕。

---

## P0(尽快修复)

### 1. EXIF 拍摄日期提取基本失效 🐛
- **位置**:`app.py` → `extract_image_date()`
- **问题**:`DateTimeOriginal (36867)` / `DateTimeDigitized (36868)` 存放在 Exif 子 IFD(0x8769)中,而 `img.getexif()` 只返回顶层 IFD0,永远读不到这两个 tag。已抽查 uploads 中的图片确认顶层无这些 tag。目前日期主要靠文件名 / ctime 兜底,不准确。
- **修复**:
  ```python
  exif = img.getexif()
  exif_ifd = exif.get_ifd(0x8769)
  # 优先从 exif_ifd 取 36867 / 36868,再回退顶层 306
  ```
- **验证**:用带 EXIF 的原图上传,确认 entry_date 为真实拍摄日期。

### 2. 视频转换失败留下坏记录 🐛
- **位置**:`app.py` → `save_uploaded_files()` / `convert_video_async()`
- **问题**:MOV 上传时先插入指向 `.mp4` 的 media 记录,再异步转换。若 ffmpeg 失败(超时/损坏文件),数据库指向不存在的 mp4,前端显示坏图,无重试、无回退、无状态标记。
- **修复**:media 表增加 `status` 字段(pending/ready/failed);转换失败时回退指向原始 mov 或标记 failed;前端对 failed 显示占位提示。

### 3. daemon 线程做视频转换,重启即丢 🐛
- **位置**:`app.py` → `save_uploaded_files()`(`threading.Thread(daemon=True)`)
- **问题**:gunicorn 多 worker + 部署重启时,转换中的任务直接丢失,叠加问题 2 产生永久性坏记录。
- **修复**:与问题 2 合并解决——用持久化任务状态(media.status),应用启动时扫描 pending 记录重新入队;或引入轻量任务队列(如基于 SQLite 的简单 worker)。

### 4. SQLite 未开 WAL,并发写易锁库 🐛
- **位置**:`app.py` → `get_db()`
- **问题**:请求线程 + 视频转换线程并发写 SQLite,默认 journal 模式下容易 `database is locked`。
- **修复**:
  ```python
  db.execute('PRAGMA journal_mode=WAL')
  db.execute('PRAGMA busy_timeout=5000')
  ```

### 5. sanitize_content 黑名单正则:可绕过且误伤正常内容 🐛/🔒
- **位置**:`app.py` → `sanitize_content()`
- **问题**:正则黑名单可被 `<svg/onload>`、无引号属性等绕过;但模板输出已全部走 autoescape / nl2br(escape),实际 XSS 风险低。该函数反而会把用户正常文本中的 `<...>` 内容删掉(数据损坏)。
- **修复**:直接删除 sanitize_content 及其调用,完全依赖输出转义;若未来要支持富文本,改用 bleach 白名单。同步更新相关测试。

---

## P1(近期安排)

### 6. create_entry 临时日期脏数据
- **位置**:`app.py` → `create_entry()`
- **问题**:无日期上传时先插入 `2000-01-01` 的条目再更新。中途异常会留下 2000 年的条目,且窗口期条目已公开可见。
- **修复**:先在内存/临时目录处理文件提取日期,再一次性 INSERT 正确日期;或用事务包裹。

### 7. HEIC 转换丢失 EXIF / orientation
- **位置**:`app.py` → `convert_heic()`
- **问题**:`img.save(jpg_path, 'JPEG', quality=90)` 未带 `exif=`,也未处理 orientation,竖拍照片可能旋转错误。
- **修复**:保存时携带 exif,或先 `ImageOps.exif_transpose(img)`。

### 8. /uploads/ 与时间线完全公开(隐私决策)
- **位置**:`app.py` → `serve_upload()` / `timeline()`
- **问题**:号称"私人网站",但媒体文件任何人拿到 URL 即可访问,文件名(时分秒微秒+原名)可枚举性不低;时间线也公开。
- **修复**:先确认产品意图。若要私密:浏览加登录,或媒体走签名 URL / `X-Accel-Redirect`。

### 9. 登录限流是进程内存,多 worker 失效 + 内存泄漏
- **位置**:`app.py` → `login_attempts`
- **问题**:gunicorn `-w 2` 下各 worker 独立计数(实际限额翻倍);dict 只增不清理(慢性内存泄漏);未配 `TRUST_PROXY` 时所有用户共享一个 IP 互相锁死。
- **修复**:限流状态存 SQLite(或文件);定期清理过期 IP;部署文档强调 TRUST_PROXY。

### 10. Session cookie 缺 Secure 标志等小项
- **位置**:`app.py` session 配置 / `validate_csrf()` / `/logout`
- **问题**:有 HSTS 但缺 `SESSION_COOKIE_SECURE`,cookie 可能走 HTTP;CSRF 比较用 `==` 而非 `hmac.compare_digest`;`/logout` 是 GET 可被 CSRF 登出;日志打印 CSRF token 前 20 位没必要。
- **修复**:HTTPS 环境下设 `SESSION_COOKIE_SECURE=True`;用 `hmac.compare_digest`;logout 改 POST;去掉 token 日志。

### 11. 时间线无分页,数据逐年累积后首屏变慢
- **位置**:`app.py` → `timeline()` / `templates/timeline.html`
- **问题**:`/` 一次加载全部 entries + 全部 media 进内存渲染,无分页。
- **修复**:按年/月分页或无限滚动(API + 前端懒加载)。

### 12. 图片压缩直接覆盖原图,原始质量永久丢失
- **位置**:`app.py` → `compress_image()` / `convert_heic()`
- **问题**:HEIC 先 quality=90 转 JPG,再 quality=80 二次有损压缩,原图不保留。
- **修复**:保留原图(如 `originals/` 目录)或至少只压一次;磁盘换质量,私人日记值得。

### 13. 备份全量复制,磁盘会爆炸
- **位置**:`backup.py`
- **问题**:每次备份完整 copytree uploads(现 36MB,未来数 GB),保留 30 份;`diary.db.gz` 实际是 SQL 文本 dump 而非 db 文件,恢复易踩坑。
- **修复**:增量备份(rsync / hardlink,如 rsnapshot 思路)或"每日 DB + 每周全量";dump 文件改名 `.sql.gz` 并在文档写明恢复步骤。

### 14. .env.example 承诺的配置不生效
- **位置**:`.env.example` vs `app.py`
- **问题**:`DATABASE_PATH`、`UPLOAD_FOLDER` 在代码中未读取,路径写死。
- **修复**:要么实现读取,要么从示例中删掉,避免误导。

### 15. init_db 只在 __main__ / setup.sh 调用
- **位置**:`app.py`
- **问题**:gunicorn 直接起新环境会缺表。
- **修复**:import 时幂等初始化(`CREATE TABLE IF NOT EXISTS` 本身幂等,代价极小)。

---

## P2(长期改进)

### 16. CSP 允许 'unsafe-inline' script
- **位置**:`app.py` → `add_security_headers()`
- **问题**:削弱 CSP 意义;`X-XSS-Protection` 已废弃。
- **修复**:内联脚本改 nonce 或外置文件;移除 X-XSS-Protection。

### 17. admin.html / edit.html 重复 ~200 行 JS
- **位置**:`templates/admin.html` / `templates/edit.html`
- **问题**:上传、压缩、进度条逻辑几乎完全一样,改一处要改两处。
- **修复**:抽到 `static/app.js`,模板只留页面差异部分。

### 18. 测试体系完善
- **位置**:`test_app.py` / `requirements.txt`
- **问题**:docstring 说 pytest 但依赖里没有;`WTF_CSRF_ENABLED` 是 Flask-WTF 配置,对自研 CSRF 无效;上传/视频转换/日期提取核心路径无覆盖。
- **修复**:requirements-dev.txt 加 pytest;删除无效配置;补核心路径测试(含 EXIF 日期、转换失败回退)。

### 19. 无 CI
- **问题**:已有 PR 流程(#3、#4)但没有自动检查。
- **修复**:GitHub Actions 跑 unittest/pytest + ruff lint。

### 20. DB 连接手工管理
- **位置**:`app.py` 各路由
- **问题**:每个路由手动 open/close,`delete_entry` 有 except+finally 双重 close,易漏。
- **修复**:Flask `g` + `teardown_appcontext` 统一管理连接。

---

## 建议执行顺序

1. **第一批(P0)**:#1 EXIF 修复 → #4 WAL → #5 删 sanitize → #2+#3 视频转换状态机(合并为一个改动)
2. **第二批(P1 安全/可靠)**:#9 限流持久化、#10 cookie/CSRF 小项、#6 临时日期、#7 HEIC EXIF、#15 init_db
3. **第三批(P1 体验)**:#11 分页、#12 保留原图、#13 备份策略、#8 隐私决策(需产品确认)、#14 配置对齐
4. **第四批(P2)**:#17 JS 去重 → #18 测试 → #19 CI → #16 CSP → #20 连接管理
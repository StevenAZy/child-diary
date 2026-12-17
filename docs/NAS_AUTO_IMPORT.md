# NAS 照片自动导入方案（飞牛OS · 全量备份 · 审核发布）

> 状态：设计稿 v2 + **M1 已实现并上线**（分支 `feature/nas-auto-import`）
> 日期：2026-12-14
> **进展（2026-12-15）：NAS 挂载已实施**——sshfs 只读挂载 + 免密，见 §3.2
> **M1 完成清单**：app.py 迁移/审核路由/status 过滤 ✅；nas_sync.py（含 --once/--add-ref/
> --test-notify/--mock-face CLI）✅；review.html（含回收站 tab）✅；Dockerfile.sync/compose/
> Makefile ✅；单元测试 26 例 + 全量 115 例全过 ✅；buffalo_l 模型已就位 ✅；基准照 8 张已入库 ✅；
> Docker 联调验收 21/21 过（tests/acceptance_nas.py）✅；全量重扫幂等/重启续传 ✅；
> 生产已上线（make rebuild + nas-up），首轮扫描进行中
> 实现备注：worker 镜像用 python:3.11-slim + numpy 2.1.3（insightface 依赖链需 constraints
> 锁版，否则 ABI 冲突）；pip 走清华镜像；日期过滤先于人脸识别（省推理）；
> 导入日志事务提交后统一落盘（避免 WAL 写锁冲突）；容器必须设 TZ + 挂 /etc/localtime
> （否则 UTC 使夜间窗口判断失效）；积压延后不豁免全量扫描（首次启动无全量记录时
> due_full_scan 会置 full=True）；Bark 通知已随 M1 提前实现（NAS_SITE_URL 可配点击链接）
> **生产首轮行为**：3256 张候选（≥50KB 图片）延后至今晚 01:00 处理，全部早于起点
> → 记 before_start，零导入零推理；后续增量轮仅扫新文件
> 关联：`app.py`（媒体流水线）、`docker-compose.yml`（部署）、`DEPLOYMENT.md` 第十五节

## 已确认的需求决策

| 问题 | 决策 |
|------|------|
| NAS 系统 | **飞牛OS（fnOS）**，Debian 系；实际接入用 **sshfs 只读挂载**（已完成，§3.2） |
| NAS 照片范围 | **手机全量备份**（未按孩子筛选）→ 网站侧必须做人脸识别筛选 |
| 发布方式 | **先待审核**：自动导入的条目为 pending，管理员审核通过后才上时间线 |
| 归组粒度 | **一天一条**（按 EXIF 拍摄日期），**每条 ≤9 张**，同日相似图 dHash 去重（每簇留**质量最高**的一张） |
| 导入起点 | **仅 2026-07-24 及之后**（按 EXIF 拍摄日期，NAS_START_DATE），之前的照片不处理 |
| 拒绝策略 | **回收站 3 天可恢复**（→ pending 重审），到期自动清理 |
| 情景总结 | 同日照片按地点+内容自动生成短总结：**温暖幽默、<30 字、可带表情**；
  视觉用现有网关 qwen3.8-omni-flash（已确认可发压缩缩略图）；地名用免费 nominatim（§十三） |
| 当前阶段 | 设计文档 + NAS 挂载已就绪；代码待实现（M1 可开工，基准照待准备） |

---

## 一、背景与目标

手机通过飞牛 App 自动全量备份照片到 NAS（内网）。网站需要：
1. 自动发现 NAS 新增照片，**识别出有孩子的照片**（全量备份中筛选）
2. 按拍摄日期一天一条，自动创建**待审核**条目
3. 管理员在后台审核：通过 → 上时间线；拒绝 → 进回收站（3 天内可恢复）
4. 增量同步、断点续传、不重复导入；NAS 原件绝对只读

非目标（本期不做）：
- 手机 → NAS 上传链路（飞牛 App 相册备份已完成）
- 视频 / Live Photo 导入（M3）
- 修改/删除 NAS 上的任何文件

---

## 二、总体架构

```
┌────────┐  飞牛App自动备份  ┌──────────────────┐
│  手机   │ ──────────────> │  fnOS NAS         │
└────────┘   (全量照片)      │  /volX/.../手机备份 │
                            └────────┬─────────┘
                                     │ sshfs 只读挂载（宿主机，见 §3.2）
                                     ▼
                            ┌──────────────────┐
                            │ 宿主机            │
                            │ ./data/nas-inbox │
                            └────────┬─────────┘
                                     │ :ro bind mount
                                     ▼
              ┌─────────────────────────────────────────┐
              │ nas-sync 容器（新增，独立镜像）            │
              │                                         │
              │ 扫描 → SHA256 去重 → 人脸检测/识别(缓存)   │
              │ → 命中孩子? → EXIF 日期 → 按天归组         │
              │ → 压缩/HEIC转换 → 写 pending 条目          │
              └────────────────────┬────────────────────┘
                                   │ /data 共享卷（SQLite WAL）
                                   ▼
              ┌─────────────────────────────────────────┐
              │ app 容器（现有 Flask）                    │
              │ 时间线只显示 published 条目               │
              │ /admin/review 审核页：通过 / 拒绝 / 编辑   │
              └─────────────────────────────────────────┘
```

关键决策：

1. **独立 worker 容器 + 独立镜像**（`Dockerfile.sync`）
   - 同步是长时批处理，不占 gunicorn 请求线程，崩溃不影响主站
   - 人脸识别依赖（onnxruntime + 模型，约 +800MB）只进 worker 镜像，
     **app 镜像保持精简不变**
   - SQLite WAL + busy_timeout 已支持多进程并发（`connect_db` 现状），
     两容器共享 `/data` 即可，无需消息队列

2. **人脸识别是核心步骤而非可选**
   - 全量备份无法靠目录约定区分孩子照片，必须由网站侧筛选
   - 识别结果按文件 hash **永久缓存**，每张图只算一次，重扫近乎零成本
   - 误判可容忍：反正全部进待审核，管理员把最后一道关

3. **审核发布制**
   - `entries.status`：`published`（手动上传默认）/ `pending`（NAS 导入默认）
   - 公开时间线、媒体访问均过滤 pending；管理员审核页可见

---

## 三、NAS 接入（飞牛OS 具体方案）

### 3.1 手机 → NAS（前置条件，已具备）

飞牛私有云 App 的「相册备份」功能自动上传全量照片。
**实施前需在飞牛 App / fnOS 网页端确认备份落盘目录**（形如
`/vol1/1000/手机备份/` 或相册库目录，以实际为准），该目录即同步源。

> 备选：fnOS 相册自带人物/人脸聚类。若其人物相册可稳定导出，理论上可作筛选源，
> 但 fnOS 相册 API 未公开文档化，本方案**不依赖**它，用自建人脸识别（§四）。

### 3.2 NAS → 宿主机：sshfs 只读挂载（已实施 ✅）

实际环境（2026-12-15 确认）：
- NAS：fnOS，`192.168.31.116`，SSH 账号 `zoey`（uid 1001）
- 备份目录：`/vol1/1001/zoey-photos`，按 `年/月` 组织（2017~2026），
  另有 MobileBackup / Temporary / zoey-photos 子目录
- 规模：5280 文件 ≈ 图片 3264（heic 2707 / jpg+jpeg 453 / png 103 / dng 1）
  + 视频 2011（mov/mp4，M3 处理）+ 少量 `~#0` 临时文件（扩展名白名单自动排除）
- **导入范围：仅 EXIF 拍摄日期 ≥ 2026-07-24**（NAS_START_DATE）；
  注意：当前 NAS 最新照片约 2026-06-07，尚无该日期之后的照片，
  需先确认手机备份已同步（或新照片在另一账号目录）
- 首次推理预估：仅处理 NAS_START_DATE（2026-07-24）之后的照片，量小
  （当前为 0，待备份同步）；若未来放宽起点，全量 3264 张 ≈ 20~55 分钟

fnOS 的 SMB 共享需在网页端确认/配置；因 SSH 可用且纯 CLI 操作，采用 **sshfs**：

```bash
sshfs zoey@192.168.31.116:/vol1/1001/zoey-photos \
  /home/steven/child-diary/data/nas-inbox \
  -o ro,uid=1000,gid=1000,reconnect,ServerAliveInterval=15,ServerAliveCountMax=3
```

- 免密已完成：`ssh-copy-id`（`~/.ssh/id_ed25519`）
- 持久化 fstab（root 挂载需 `allow_other`，root 默认允许该选项；
  sshfs 不支持 `nofail`，改用 `noauto,x-systemd.automount`：开机不阻塞，首次访问时挂载）：

```
zoey@192.168.31.116:/vol1/1001/zoey-photos /home/steven/child-diary/data/nas-inbox fuse.sshfs ro,uid=1000,gid=1000,allow_other,reconnect,ServerAliveInterval=15,ServerAliveCountMax=3,noauto,x-systemd.automount,_netdev,IdentityFile=/home/steven/.ssh/id_ed25519 0 0
```

  另需把 NAS 主机密钥复制到 root：`grep 192.168.31.116 ~steven/.ssh/known_hosts`
  追加到 `/root/.ssh/known_hosts`，否则开机挂载因主机密钥校验失败
- compose 追加：`./data/nas-inbox:/nas-inbox:ro`
- 与 SMB 的差异：`ro` 是挂载侧强制（worker 只读打开）；NAS 侧 SSH 账号本身可写，
  worker 代码必须保证绝不写 `/nas-inbox`

备选通道（sshfs 不可用时）：
| 方案 | 说明 |
|------|------|
| SMB | fnOS 原生支持（设置 → 文件服务 → SMB），需网页端确认共享名；宿主机装 cifs-utils，fstab 用 cifs + credentials |
| NFS | fnOS 支持 NFS，性能更好；权限按 uid 映射，配置略繁 |
| WebDAV + rclone mount | fnOS 支持 WebDAV；rclone 挂载带缓存，适合小文件多的场景 |
| fnOS Docker 跑 Immich | 重方案：手机改传 Immich，走其公开 API。仅在以上方案受阻时考虑 |

> **通道无关性（M5）**：worker 只从 `NAS_INBOX_PATH` 只读扫描，与底层通道解耦。
> 无论 sshfs / NFS / cifs / rclone(WebDAV)，只要挂载点存在且可读（§3.3 健康检测）
> 即可直接复用，无需改 worker 代码。切换时只需换 fstab/systemd 挂载命令。

### 3.3 挂载健康检测

worker 每轮扫描前检查：
- `os.path.ismount('/nas-inbox')` 为真（对 fuse.sshfs 挂载同样有效）
- 目录非空且可读（放一个探针：能否列出至少 1 个文件）

失败 → `nas_sync_state.status='error'`，message 提示"NAS 挂载不可用"，
**绝不把挂载断开误判为"没有新照片"**。

### 3.4 备份排除

`data/nas-inbox` 是 NAS 原件的挂载视图，**必须排除**在一切备份之外：
- `backup.py`：只备份 DB 与 uploads，不涉及（路径独立）
- cron 的 `~/backups/child-diary/backup.sh`：**已核实（2026-12-15）**为显式列举路径
  （app.py / data/diary.db / templates / static / data/uploads），不含 nas-inbox，无需改动
- `.gitignore` 已忽略 `data/`，无需改动

---

## 四、孩子照片识别（核心）

### 4.1 技术选型

| 项 | 选择 | 理由 |
|----|------|------|
| 检测+识别 | InsightFace **buffalo_l**（SCRDF 检测 + ArcFace ResNet50 识别） | 开源、CPU 可跑、对亚洲人脸效果好、儿童人脸可用 |
| 推理运行时 | **onnxruntime（CPU）** | 无 GPU 依赖；NAS/主站均为普通 x86 |
| 模型文件 | 下载一次放 `data/models/buffalo_l/`，挂载进 worker | 避免每次构建拉取；国内网络可从 gh-proxy 下载 |
| 依赖安装 | `Dockerfile.sync` 中装 insightface + onnxruntime + opencv-python-headless | insightface 部分版本需编译，镜像内装 build-essential |

> 实现提示：也可绕过 insightface 包，直接用 onnxruntime 加载 buffalo_l 的
> det_10g.onnx + w600k_r50.onnx（预处理/后处理自行实现），依赖更轻。
> M1 实现时二选一，以能稳定跑通为准。

### 4.2 基准照（孩子的"脸模"）

- 管理员提供 **5~10 张**孩子不同年龄/角度的清晰正脸照
- 提取 embedding 存 `nas_face_refs` 表；比对时任一基准照相似度超阈值即命中
- **孩子长相随年龄变化**：建议每半年补充新基准照；旧基准照保留（覆盖历史照片）
- M1 用 CLI 管理：`python nas_sync.py --add-ref <照片路径>`；M2 做进后台 UI

### 4.3 判定规则

```
对每张候选照片：
  1. 查 nas_face_cache（按 SHA256）→ 有缓存直接用结论
  2. 无缓存：缩放到长边 640px → 人脸检测
     - 无人脸 → 结论 skip（截图、风景、文档等天然被排除）
     - 有人脸 → 对每张人脸算 embedding，与基准照集比对
       max cosine similarity ≥ NAS_FACE_THRESHOLD（默认 0.40）→ 命中
  3. 结论 + 全部 embedding 写入缓存（永久，除非基准照集变化触发重算）
```

- 家庭合照（多张人脸）：只要**任一**人脸命中即导入（孩子在场就算）
- 阈值策略：因为有审核兜底，宁可**略宽松**（0.35~0.40）少漏，
  误报由管理员拒绝；阈值可在配置调
- 基准照集更新后：缓存中 `matched=0` 的记录可选批量重算（CLI 命令），
  `matched=1` 的不动

### 4.4 性能预算

- CPU 单张（检测+识别）约 0.3~1s；检测用 640px 缩图加速
- 首次仅处理 NAS_START_DATE（2026-07-24）之后的照片，量小；
  若未来放宽起点，全量（万张级）约 1~3 小时，**限流夜间跑**：
  `NAS_BATCH_SIZE=50` 张/批，批间 sleep 2s，可随时中断续跑
- 增量：每轮只有新文件需要推理；已缓存文件仅一次 hash+查表，毫秒级
- 每 24h 一轮全量 hash 兜底扫描（防 NAS mtime 不可靠漏文件），
  因缓存存在，兜底扫描成本≈纯 IO

---

## 五、数据模型变更

全部向后兼容（沿用 `init_db` 的 PRAGMA 检查 + ALTER 迁移模式）：

```sql
-- 1) entries：来源 + 审核状态
ALTER TABLE entries ADD COLUMN source TEXT NOT NULL DEFAULT 'manual';
  -- 'manual' | 'nas'
ALTER TABLE entries ADD COLUMN status TEXT NOT NULL DEFAULT 'published';
  -- 'published' | 'pending' | 'trashed'
ALTER TABLE entries ADD COLUMN trashed_at TIMESTAMP;
  -- 进回收站时间；超过 NAS_TRASH_DAYS（默认 3）天自动清理
CREATE INDEX IF NOT EXISTS idx_entries_status ON entries(status);

-- 2) media：溯源 + 去重
ALTER TABLE media ADD COLUMN source_hash TEXT DEFAULT '';
ALTER TABLE media ADD COLUMN source_path TEXT DEFAULT '';
ALTER TABLE media ADD COLUMN phash TEXT DEFAULT '';
  -- dHash 64bit hex，同日相似图去重用
CREATE UNIQUE INDEX IF NOT EXISTS idx_media_source_hash
    ON media(source_hash) WHERE source_hash != '';

-- 3) 人脸基准照
CREATE TABLE IF NOT EXISTS nas_face_refs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    label TEXT DEFAULT '',
    embedding BLOB NOT NULL,          -- float32[512]
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- 4) 人脸识别缓存（每张图只算一次）
CREATE TABLE IF NOT EXISTS nas_face_cache (
    source_hash TEXT PRIMARY KEY,
    source_path TEXT DEFAULT '',
    has_face INTEGER NOT NULL,        -- 0/1
    matched INTEGER NOT NULL,         -- 0/1
    similarity REAL DEFAULT 0,        -- 最高相似度
    embeddings BLOB DEFAULT '',       -- JSON: 全部人脸 embedding（供基准照更新后重算）
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- 5) 同步状态（单行）
CREATE TABLE IF NOT EXISTS nas_sync_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_scan_at TIMESTAMP,
    last_success_at TIMESTAMP,
    cursor TEXT DEFAULT '',           -- 上次扫描时间戳（mtime 增量）
    status TEXT DEFAULT 'idle',       -- idle | scanning | importing | error
    message TEXT DEFAULT '',
    imported_total INTEGER DEFAULT 0,
    skipped_total INTEGER DEFAULT 0
);

-- 6) 导入日志
CREATE TABLE IF NOT EXISTS nas_import_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_path TEXT NOT NULL,
    source_hash TEXT NOT NULL,
    entry_id INTEGER,
    action TEXT NOT NULL,             -- imported | dup | similar_dup | culled | before_start | no_face | not_child | no_date | failed
    detail TEXT DEFAULT '',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_nas_import_log_hash ON nas_import_log(source_hash);
```

### 去重策略（四层）

1. `media.source_hash` 唯一索引：同内容文件绝不重复导入（改名/换路径也能识别）
2. `nas_face_cache` + `nas_import_log`：no_face / not_child / no_date 的文件
   结论持久化，重扫直接跳过，不重复推理
3. **同日相似图去重（M1，dHash）**：同天候选照算 64bit dHash，
   汉明距离 ≤ NAS_PHASH_THRESHOLD（默认 10）聚为一簇（连拍/同场景），
   每簇只保留**质量最高**的一张（不是第一张）：
   清晰度（Laplacian 方差）→ 分辨率 → 曝光正常度；
   人脸相似度仅作次要参考（候选均已命中孩子）；落选记 similar_dup 日志
4. 跨天 / 与手动上传的近似重复：M1 不做（压缩图与原图 hash 不同）；
   M5 可选仅提示"疑似重复"，不自动删

### 审核状态规则

- 公开时间线 `/`、条目 API、`/uploads/<fn>` 媒体路由：
  **pending 条目的媒体仅管理员可见**（viewer 也不可见），
  trashed 条目在所有公开路由不可见（仅管理员回收站 tab 可见），
  `serve_upload` 需联查 entries.status
- 手动上传条目默认 published，行为完全不变
- NAS 条目默认 pending；审核通过 → published；拒绝 → **进回收站**
  （status='trashed' + trashed_at，媒体与文件保留，时间线/审核页不可见）
- **回收站**：NAS_TRASH_DAYS（默认 3）天内可恢复（恢复 → pending 重新审核）；
  到期由 worker 自动清理（级联删 media 与 uploads 文件，复用现有删除逻辑）；
  管理员也可立即永久删除（二次确认）；NAS 原件始终不动
- **同一天补充照片**：若当天 NAS 条目仍 pending 且媒体 < 9 张 → 追加媒体
  （同样先过相似去重）；已满 9 张 → 不追加，记 culled；
  若已 published → 新建一条同日期 pending 条目（标题加"· 补充"），
  避免新照片绕过审核直接公开

---

## 六、同步流水线（nas_sync.py）

新文件 `nas_sync.py`，复用 app.py 现有函数（`extract_image_date`、
`compress_image`、`convert_heic`、`generate_thumbnail`、`connect_db` 等），
不复制实现。

```
启动：加载模型 + 基准照 embedding；检查挂载；初始化 DB 迁移
loop（每 NAS_SYNC_INTERVAL 秒，默认 300）:
  0. 挂载健康检查（§3.3），失败置 error 并跳过本轮
  1. 扫描 inbox：扩展名白名单(jpg/jpeg/png/heic/heif) + 大小 ≥ NAS_MIN_FILE_SIZE
  2. 增量：mtime > cursor 优先；每 24h 全量兜底
  3. 逐文件（每批 ≤ NAS_BATCH_SIZE，批间 sleep）：
     a. SHA256 → 查 media.source_hash / face_cache / import_log，已有结论则跳过
     b. 人脸识别（§4.3），结论写缓存
        no_face / not_child → 记日志，跳过
     c. EXIF 拍摄日期（extract_image_date）
        无日期或 < 2000 年 → 记 no_date，进"未归类"清单（M3 人工处理）
        日期 < NAS_START_DATE（2026-07-24）→ 记 before_start，跳过不处理
     d. 命中且日期有效 → 加入当天待导入组
  4. 按天导入（每天一个事务）：
     a. 相似去重：当天组内 dHash 聚类（汉明距离 ≤ NAS_PHASH_THRESHOLD），
        每簇留质量最高的一张（清晰度 → 分辨率 → 曝光正常度，非第一张），记 similar_dup
     b. 限额挑选：按拍摄时间排序取 ≤ NAS_MAX_PHOTOS_PER_ENTRY（默认 9）张，
        优先覆盖不同时段；超额记 culled（NAS 原件仍在，清日志后可重新导入）
     c. 找当天 source='nas' 条目：
        pending 且媒体 < 9 → 复用；published → 新建"补充"pending 条目；无 → 新建
        标题：NAS_ENTRY_TITLE_TEMPLATE（默认 "{m}月{d}日 · 自动导入"）
     d. 每文件走现有流水线：
        复制到 uploads/<eid>/ → originals/ 留原图 → convert_heic →
        compress_image → generate_thumbnail → INSERT media(status='ready', phash)
     e. 写 import_log(imported)，更新统计
  5. 回收站清理：永久删除 status='trashed' 且 trashed_at 超过 NAS_TRASH_DAYS 的条目
  6. 更新 cursor 与 nas_sync_state
  7. 单文件失败不中断整批：记 failed，下轮重试（连续 3 次失败放弃并告警日志）
```

实现要点：
- **小重构前置**：app.py 模块级的 `recover_pending_conversions()` 改为
  显式函数调用（app 启动时调用），避免 worker `import app` 时产生副作用
- **原子性**：先复制文件再写 DB；事务失败清理已复制文件
- **只读**：对 `/nas-inbox` 只读打开，不删不改不移动
- **时区**：EXIF 无时区，按宿主机本地时区解释（与手动上传一致）
- **模型加载失败 / 无基准照**：worker 置 error 状态并明确提示
  "请先添加孩子基准照"，不盲目导入

### 6.1 扫描调度（什么时候扫、间隔多久）

worker 常驻循环，四类任务各有节奏：

| 任务 | 触发时机 | 间隔/窗口 | 负载 |
|------|----------|-----------|------|
| 增量扫描 | 常驻循环 | `NAS_SYNC_INTERVAL`=300s（5 分钟），全天 24h | 轻：mtime>cursor 找新文件，已缓存文件仅 hash+查表（毫秒级）；新图推理每张几秒，日常增量无感 |
| 全量兑底 | 每天 `NAS_FULL_SCAN_AT`=03:30 | 24h | 纯 IO：全量 hash 防 mtime 漏文件，缓存使命中文件零推理 |
| 积压重活 | 夜间窗口 `NAS_HEAVY_WINDOW`=01:00-07:00 | 批 50 张 + 批间 sleep 2s | 首次积压/批量重算只在夜间跑；单轮待处理新文件 >100 张视为积压，白天自动延后到夜间；窗口结束自动暂停，可中断续跑 |
| 回收站清理 | 每轮循环 | 300s | 极轻：永久删除 trashed 超 3 天条目 |
| 手动触发 | M3 管理页按钮 | 立即 | DB 置标志，worker 下轮循环（≤5 分钟）立即执行 |

即：**日常新照片最多 5 分钟内被发现并导入**；重活只在凌晨；NAS 离线时
挂载健康检查置 error，恢复后下轮自动继续（断点续传）。

---

## 七、部署变更

### 7.1 Dockerfile.sync（新增，worker 专用）

```dockerfile
FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg imagemagick build-essential libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt requirements-sync.txt ./
RUN pip install --no-cache-dir -r requirements.txt -r requirements-sync.txt
COPY app.py backup.py nas_sync.py ./
COPY templates/ templates/
COPY static/ static/
RUN useradd -u 1000 -m appuser && mkdir -p /data /nas-inbox \
    && chown -R appuser:appuser /app /data
USER appuser
CMD ["python", "nas_sync.py"]
```

`requirements-sync.txt`：insightface、onnxruntime、opencv-python-headless、numpy
（版本 M1 实现时锁定；模型文件不打进镜像，放 `data/models/` 挂载）

### 7.2 docker-compose.yml 追加

```yaml
  nas-sync:
    build:
      context: .
      dockerfile: Dockerfile.sync
    image: child-diary-sync:latest
    container_name: child-diary-sync
    profiles: ["nas"]                  # 默认不启用，make nas-up 开启
    restart: unless-stopped
    environment:
      DATABASE_PATH: /data/diary.db
      UPLOAD_FOLDER: /data/uploads
      NAS_SYNC_ENABLED: "1"
      NAS_INBOX_PATH: /nas-inbox
    volumes:
      - ./data:/data
      - ./data/nas-inbox:/nas-inbox:ro
      - ./.env:/app/.env:ro
    depends_on:
      - app
```

Makefile 追加：`nas-up`（`--profile nas up -d nas-sync`）、`nas-logs`、
`nas-down`、`nas-ref`（CLI 添加基准照）、`test`，完整定义见 §15.7。

app 容器改动：仅追加 `./data/nas-inbox` 无关——app 不需要看 NAS，
只需 DB 迁移 + 时间线/媒体路由的 status 过滤 + 审核页。

---

## 八、配置项（.env.example 追加）

| 变量 | 默认 | 说明 |
|------|------|------|
| `NAS_SYNC_ENABLED` | `0` | 总开关 |
| `NAS_INBOX_PATH` | `/nas-inbox` | NAS 备份目录（容器内路径） |
| `NAS_SYNC_INTERVAL` | `300` | 扫描间隔（秒） |
| `NAS_BATCH_SIZE` | `50` | 每批推理/导入上限 |
| `NAS_BATCH_SLEEP` | `2` | 批间休眠（秒），限流 |
| `NAS_MIN_FILE_SIZE` | `51200` | 小于此字节数跳过 |
| `NAS_FACE_THRESHOLD` | `0.40` | 人脸相似度阈值（cosine） |
| `NAS_FACE_MODEL_DIR` | `/data/models/buffalo_l` | 模型目录 |
| `NAS_REQUIRE_EXIF_DATE` | `1` | 无拍摄时间进未归类清单 |
| `NAS_ENTRY_TITLE_TEMPLATE` | `{m}月{d}日 · 自动导入` | 自动条目标题 |
| `NAS_TRASH_DAYS` | `3` | 拒绝条目回收站保留天数，期内可恢复 |
| `NAS_MAX_PHOTOS_PER_ENTRY` | `9` | 每条（每天）照片上限 |
| `NAS_PHASH_THRESHOLD` | `10` | 同日相似去重 dHash 汉明距离阈值 |
| `NAS_START_DATE` | `2026-07-24` | 导入起点（EXIF 拍摄日期 ≥ 此日才处理，之前照片不动） |
| `NAS_FULL_SCAN_AT` | `03:30` | 每日全量兑底扫描时刻（本地时区） |
| `NAS_HEAVY_WINDOW` | `01:00-07:00` | 积压重活夜间窗口 |
| `NAS_NOTIFY_CHANNEL` | `none` | 草稿外部通知：none / bark / email / webhook（§十四） |
| `NAS_NOTIFY_BARK_URL` | `''` | Bark 推送 URL（含 key） |
| `NAS_NOTIFY_SMTP_HOST` 等 | `''` | email 通道：HOST/PORT/USER/PASS/TO |
| `NAS_NOTIFY_WEBHOOK_URL` | `''` | 通用 webhook（企微/钉钉/ntfy 等） |
| `NAS_NOTIFY_MIN_INTERVAL` | `3600` | 通知最小间隔（秒），聚合防骚扰 |
| `NAS_SITE_URL` | `''` | 站点 URL（Bark 通知点击直达审核页，如 https://diary.example.com） |
| `NAS_FULL_SCAN_HOURS` | `24` | 全量兜底扫描周期 |
| `NAS_SUMMARY_ENABLED` | `0` | 情景总结开关（§十三） |
| `NAS_SUMMARY_BACKEND` | `cloud` | 视觉后端：cloud（OpenAI 兼容 API，推荐）/ local（ollama 等） |
| `NAS_SUMMARY_API_BASE` | `https://aigw.telecomjs.com/v1` | 推理服务端点（已验证可用，见 §13.3） |
| `NAS_SUMMARY_API_KEY` | `''` | 网关 key（可复用 pi 的 local-qwen 配置） |
| `NAS_SUMMARY_MODEL` | `qwen3.8-omni-flash` | 视觉模型（已验证：qwen4-max / qwen3.8-omni-flash 均支持图片输入） |
| `NAS_SUMMARY_MAX_PHOTOS` | `6` | 每天送入视觉模型的代表照上限 |
| `NAS_GEOCODER` | `nominatim` | 逆地理编码：offline / nominatim / amap / none |
| `NAS_AMAP_KEY` | `''` | amap 后端必填 |

---

## 九、审核与管理界面

### 9.1 审核页 `/admin/review`（M1 最小版，仅管理员）

- 待审核条目列表（按日期倒序），每条展示全部照片缩略图（≤9 张）
- 操作：**通过**（单条/批量）、**拒绝 → 进回收站**（二次确认）、进入编辑页修改后再通过
- **回收站 tab**：已拒绝条目列表（含剩余可恢复时间），**恢复**（→ pending）/ **永久删除**
- 通过后条目立即出现在公开时间线
- 入口：admin 页顶部导航 + 待审核数量角标

### 9.2 同步管理页 `/admin/nas`（M2）

- 状态卡片：挂载健康、上次扫描/成功时间、cursor、导入/跳过统计
- 手动触发同步：`POST /api/nas/sync`（DB 置标志，worker 下轮立即执行）
- 导入历史：import_log 分页，failed 可单条重试
- 未归类清单：no_date 文件，手动指定日期后导入
- 基准照管理：上传/删除孩子基准照，显示当前阈值，可调阈值
- 时间线上 NAS 来源条目显示 📥 标记

所有 API 走现有 CSRF + 管理员会话校验；审核操作同样校验。

---

## 十、分阶段实施计划

| 阶段 | 内容 | 验收标准 |
|------|------|----------|
| **M1 核心闭环** | DB 迁移；Dockerfile.sync + nas_sync.py（扫描/精确去重/人脸识别/同日相似去重/≤9 挑选/按天归组/pending 导入/回收站清理）；sshfs 挂载（已完成）；CLI 基准照管理；**最小审核页**（列表/通过/拒绝/回收站恢复）；时间线与媒体路由 status 过滤 | 手机传含孩子的照片到 NAS → 一个扫描周期内出现 pending 条目（≤9 张、无相似重复、无孩子照片不出现）→ 审核通过后上时间线；拒绝进回收站 3 天可恢复、到期自动清理；重复扫描零重复；重启续传正常 |
| **M2 情景总结** | GPS 提取 + nominatim 逆地理编码 + 网关视觉模型生成短总结草稿（温暖幽默、<30 字、可带表情）；审核页可编辑/重新生成（§十三） | pending 条目自动带含地点与情景的总结草稿；管理员修改后发布；无 GPS/生成失败不阻塞导入 |
| **M3 管理完善** | /admin/nas 状态页、手动触发、导入历史、未归类处理、基准照 UI、阈值调节、来源标记；**草稿外部推送通知**（§十四）；手动条目可选"生成总结"按钮 | 后台可观测同步全貌，失败可重试，基准照可在线维护，新草稿可推送到手机 |
| **M4 视频** | Live Photo / MOV 导入（人脸抽帧判定 + convert_video_async 复用） | NAS 的 MOV 自动转 MP4 进 pending 审核 |
| **M5 可选优化** | 跨天/手动上传疑似重复提示；基准照更新批量重算 UI；NFS/WebDAV 通道适配 | 按需 |

工作量估计：M1 约 3~4 天（人脸识别调参占大头），M2 约 2~3 天（视后端选型），M3 约 1~2 天，M4 约 1 天。

---

## 十一、风险与对策

| 风险 | 对策 |
|------|------|
| 儿童人脸识别准确率（孩子长相变化快、侧脸/遮挡） | 多年龄基准照 5~10 张；阈值略宽松 + 审核兜底；定期补基准照 |
| 首次全量推理耗时长（若放宽起点，万张级） | NAS_START_DATE 限定范围 + 缓存永久化 + 限流夜间跑 + 可中断续跑 |
| 挂载断开（sshfs/SMB）被误判为"无新照片" | ismount + 探针检测，异常置 error（§3.3）；sshfs reconnect 自动重连 |
| NAS mtime 不可靠漏文件 | 每 24h 全量 hash 兜底（缓存使命中文件零推理成本） |
| worker 镜像体积大（~1GB+） | 独立 Dockerfile.sync，app 镜像不受影响 |
| 模型下载受网络限制 | 一次性下载放 data/models/，文档给出 gh-proxy 地址 |
| 两容器写 SQLite 冲突 | WAL + busy_timeout 已就绪；按天小事务 |
| pending 媒体泄漏给 viewer | serve_upload 联查 entries.status，pending 仅管理员（§五） |
| 已发布日期的新照片绕过审核 | 新建"补充"pending 条目而非追加（§五） |
| 备份打包 NAS 挂载目录 | cron 脚本显式排除 data/nas-inbox（§3.4） |
| import app 模块副作用 | recover_pending_conversions 改显式调用（§六） |
| 隐私 | 全流程本地推理，照片不出内网（情景总结除外：用户已确认压缩缩略图发网关，§13.3）；NAS 专用只读账号 |
| 相似去重/9 张限额误删好照片 | 只在同日组内挑选，NAS 原件不动；similar_dup/culled 记日志，清日志后可重新导入；阈值可调 |
| 误拒绝条目 | 回收站保留 3 天可恢复（→ pending 重审）；永久删除需二次确认 |

---

## 十二、实施前待确认清单

已确认：fnOS / 全量备份 / 待审核 / 一天一条（见文首）。

已确认（2026-12-15，挂载实施）：
1. ~~备份落盘目录~~ → `/vol1/1001/zoey-photos`（年/月结构），sshfs 只读挂载 + 免密已完成
2. ~~NAS IP / 账号~~ → `192.168.31.116`，SSH 账号 `zoey`
3. ~~照片总量~~ → 5280 文件（图片 3264 / 视频 2011），首次推理预估 20~55 分钟

剩余待确认（M1 开工前）：
1. 孩子当前年龄；准备 5~10 张不同年龄/角度的基准照
2. ~~到 NAS 的网络~~ → 已确认路由走有线 enp8s0（`ip route get` 验证）
3. buffalo_l 模型下载渠道验证（gh-proxy / 镜像站）
4. ~~审核拒绝策略~~ → 用户已确认（2026-12-15）：**留回收站 3 天可恢复**，到期自动清理；
   另确认：每天照片 ≤9 张、同日相似图去重（dHash）
5. ~~fstab 持久化~~ → 已执行并验证（2026-12-15）：root 挂载 + allow_other，
   宿主机/容器（uid 1000）均可读，写入被拒（Read-only file system），重启后自动挂载
6. ~~情景总结视觉后端~~ → 已实测网关识图可用；**用户已确认（2026-12-15）接受**压缩缩略图发给 aigw.telecomjs.com 网关
7. ~~逆地理编码选型~~ → 用户已确认（2026-12-15）：免费 nominatim（带本地缓存）
8. ~~总结文风~~ → 用户已确认（2026-12-15）：**温暖幽默、少于 30 字、可带表情**
9. ~~导入起点/去重优选~~ → 用户已确认（2026-12-15）：仅 **2026-07-24 及之后**；
   相似簇保留**质量最高**的一张（清晰度→分辨率→曝光），不是第一张

新发现待确认：
10. **NAS 当前没有 2026-07-24 之后的照片**（最新约 2026-06-07）：
    需确认飞牛 App 备份是否暂停/未同步，或新照片在另一账号的备份目录
    （用户已表态：不急，后续再处理）
11. ~~草稿通知渠道~~ → 用户已确认（2026-12-15）：**Bark**，.env 已配置，
    实测推送成功（code 200）；站内角标 M1 默认，外部推送 M3 接入

---

## 十三、同日情景总结（自动生成日记草稿，2026-12-15 新增需求）

需求：对同一天的照片，结合**地址（地点）**与**图片内容**自动生成一段短总结
（温暖幽默、少于 30 字、可带表情），
记录当时的情景，作为条目正文草稿；管理员审核时可修改，通过后连文带图发布。

### 13.1 流水线（接在 §六 步骤 4 按天归组之后）

```
当天命中照片组
 ├─ 地点线：EXIF GPS 提取（新增 extract_gps，支持 JPEG/HEIC）
 │    → 按邻近度聚类（一天可能多地）→ 逆地理编码取地名
 │    → 无 GPS → 跳过地点线（尽力而为）
 └─ 内容线：抽样 ≤ NAS_SUMMARY_MAX_PHOTOS 张代表照
      （时间段均匀分布 + 近似场景去重）→ 压缩至长边 1024
      → 视觉模型多图输入 + 日期/地名上下文
      → 直接输出总结（温暖幽默、少于 30 字、可带表情）
 → 写入 entries.content（草稿，content_auto=1）
```

- **每天一次视觉调用**（多图输入），不是每张图一次，成本可控
- 总结失败不阻塞导入：content 回落模板文案（"自动导入 N 张照片"），
  标记失败，审核页可重试
- 本地后端 CPU 约 30~60s/图，每天 ≤6 图 ≈ 2~6 分钟，随夜间批处理跑；
  首次仅总结 NAS_START_DATE 之后的照片，量小；可限流分批、断点续跑
- 总结与导入解耦：先完成 pending 导入，总结异步补写，不拖慢主流程

### 13.2 逆地理编码（已确认：nominatim）

| 方案 | 说明 | 隐私 |
|------|------|------|
| offline | 中国行政区划/GeoNames 数据本地最近邻，仅到城市/区级 | 坐标不出内网 |
| nominatim | OSM 免费 API，WGS-84，限速 1 req/s，可到街道级 | GPS 发给 OSM |
| amap | 中文地址最好，需 key；EXIF 为 WGS-84，需先转 GCJ-02 | GPS 发给高德 |

- 缓存 `nas_geo_cache`：坐标按 ~100m 网格取整作 key，同一地点只查一次
- 注意：相当比例照片无 GPS（关闭定位标签/截图/微信存图），地点线是尽力而为
- 隐私权衡：原方案承诺"照片不出内网"；在线逆地理编码仅发送坐标（非照片），
  但仍泄露位置轨迹，需用户明确接受

### 13.3 视觉后端（已实测，2026-12-15）

宿主机现状：无 GPU、4 核 CPU、7GB 内存——本地跑 7B 视觉模型不现实。
但 **pi 已在用的 TeleNetModel 网关（`https://aigw.telecomjs.com/v1`，OpenAI 兼容）
已实测支持图片输入**（纯色测试图验证）：

| 模型 | 实测结果 | 建议 |
|------|----------|------|
| `qwen3.8-omni-flash` | ✅ 正确识图 | 首选：快、便宜，适合批量日记总结 |
| `qwen4-max` | ✅ 正确识图 | 备选：质量更高，成本略高 |
| `vlt_mm_31_vis` 等别名 | ❌ 401 无权限 | 不用 |

- 推荐配置：`NAS_SUMMARY_BACKEND=cloud` + 上述网关，key 复用 pi 的 local-qwen 配置，
  零新增基础设施；worker 走 HTTP chat/completions（多图 base64），不新增重依赖
- **隐私：用户已确认（2026-12-15）**接受压缩缩略图（长边 1024）发给该网关；
  仅发压缩图不发原图，不发送 GPS 给网关（地名由 nominatim 单独解析后以文本传入）
- 提示词模板可配置（默认：温暖幽默、中文、**少于 30 字**、可带表情、不虚构未见的细节、
  可提及地点与活动，语气像家长记录孩子成长）

### 13.4 数据模型增量（向后兼容）

```sql
ALTER TABLE entries ADD COLUMN content_auto INTEGER NOT NULL DEFAULT 0;
  -- 1=AI 草稿；管理员手动编辑后置 0，后续补充照片不再覆盖正文

CREATE TABLE IF NOT EXISTS nas_geo_cache (
    geo_key TEXT PRIMARY KEY,      -- lat/lon 按 ~100m 网格取整
    place TEXT NOT NULL,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
```

- 总结缓存：以（entry_date + 照片 hash 集合）为键，照片集不变不重复生成；
  审核页"重新生成"按钮强制刷新（仅 content_auto=1 时允许覆盖）

### 13.5 审核页集成（M1 最小审核页的扩展）

- 待审核条目展示总结草稿：可编辑 textarea + "重新生成"按钮
- 手动编辑后 content_auto=0；后续同日补充照片只追加媒体，不覆盖正文
- 手动上传条目：M3 可选提供"生成总结"按钮，复用同一流水线

### 13.6 风险补充

| 风险 | 对策 |
|------|------|
| 视觉模型虚构细节（幻觉） | 提示词约束"只描述可见内容"；审核兑底，管理员可改可删 |
| 无 GPS 照片占比高 | 地点线尽力而为，总结仅基于内容；不虚构地点 |
| 首次历史全量总结耗时长 | NAS_START_DATE 限定范围；按天分批限流、断点续跑；总结与导入解耦（导入不等总结） |
| 本地推理服务不可用 | 总结失败不阻塞导入，回落模板文案，审核页重试 |
| 孩子隐私（云后端） | 用户已确认接受网关（2026-12-15）；仅发压缩缩略图（长边 1024） |

---

## 十四、草稿通知（新 pending / 总结草稿如何告知管理员）

### 14.1 两层通知

| 层 | 阶段 | 机制 |
|----|------|------|
| 站内（默认，零配置） | M1 | admin 导航待审核角标计数；审核页新条目置顶；NAS 来源 📥 标记 |
| 外部推送（可选） | M3 | 聚合推送到手机/邮箱，渠道可插拔，默认 none 不发 |

### 14.2 触发与聚合规则（防骚扰）

- 每轮扫描结束：若本轮有**新 pending 条目**（M2 起含新完成的总结草稿），
  且距上次通知 ≥ NAS_NOTIFY_MIN_INTERVAL（默认 3600s）→ 发**一条聚合消息**
- 不逐张/逐条通知；无新增不发；失败仅记日志，不阻塞导入
- 消息模板：
  "📥 新增 N 条待审核（M月D日~M月D日，共 X 张照片）。
  草稿预览：'在公园撒欢的一天 🔋'。审核：https://<域名>/admin/review"

### 14.3 渠道（待用户选型，§十二 项 11）

| 渠道 | 配置 | 适用 |
|------|------|------|
| bark | NAS_NOTIFY_BARK_URL（含 key 的推送 URL） | iPhone，**已选定并实测成功（2026-12-15）**，免费开源 |
| email | NAS_NOTIFY_SMTP_HOST/PORT/USER/PASS/TO | 通用，需 SMTP 账号 |
| webhook | NAS_NOTIFY_WEBHOOK_URL | 企微/钉钉机器人、ntfy、Telegram 等 |
| none | 默认 | 仅站内角标 |

### 14.4 Bark 实现细节（推荐渠道）

**原理**：Bark 是免费开源的 iOS 推送 App。安装后 App 生成设备专属 key，
得到推送 URL（形如 `https://api.day.app/<key>/`）。服务端向该 URL 发 HTTP 请求，
Bark 服务器经 Apple APNs 转发到 iPhone → 系统通知。**无需公网 IP/开端口**，
容器内出站 HTTPS 即可。

**用户侧准备（2 分钟）**：
1. iPhone App Store 安装 **Bark**
2. 打开 App 复制推送 URL（含 key）
3. 填入 `.env`：`NAS_NOTIFY_CHANNEL=bark`、`NAS_NOTIFY_BARK_URL=https://api.day.app/<key>`

**worker 侧实现**（urllib 标准库，零新增依赖；POST JSON 到 /push，
比 GET 拼 URL 无长度限制且支持更多参数）：

```python
def notify_bark(title, body, click_url):
    base = os.environ['NAS_NOTIFY_BARK_URL'].rstrip('/')
    payload = json.dumps({
        'device_key': base.rsplit('/', 1)[-1],
        'title': title,                 # "📥 新增 2 条待审核"
        'body': body,                   # 日期范围+张数+草稿预览
        'url': click_url,               # 点通知直达 /admin/review
        'group': 'child-diary',         # 通知分组，不刷屏
        'sound': 'minuet',
        'level': 'active',              # 可选 timeSensitive 突破静音
    }).encode()
    req = urllib.request.Request('https://api.day.app/push', data=payload,
                                 headers={'Content-Type': 'application/json'})
    try:
        urllib.request.urlopen(req, timeout=5)
    except Exception as e:
        log.warning('bark push failed: %s', e)   # 失败不阻塞导入
```

**验证**：`python nas_sync.py --test-notify` 发测试通知（新增 CLI）；或手动：
`curl "https://api.day.app/<key>/测试/child-diary 通知通道正常"`

**隐私**：通知文本（日期+总结文字+审核链接）经 api.day.app 与 APNs 转发，
**不发照片**；若连文本也不想经第三方，可自建 bark-server（docker），
但推送仍走 APNs 且服务器需手机可达，家用场景官方免费服务即可。

---

## 十五、本地验证与上线流程（Docker 部署下如何验证新 feat）

原则：**四层递进，每层通过才进下一层**；测试全程不碰生产 DB/uploads，
不依赖 NAS 在线（fixture 替代）。

### 15.1 层级总览

| 层 | 环境 | 依赖 | 验证什么 |
|----|------|------|----------|
| ① 单元测试 | venv + pytest | 无 NAS/无模型/无 Docker（mock） | 全部纯逻辑：去重/挑选/过滤/归组/回收站/权限/通知 |
| ② worker 本地干跑 | venv + fixture 目录 | 真模型+基准照（可选 --mock-face） | 真实推理链路、EXIF/HEIC、断点续跑 |
| ③ 本地 Docker 联调 | compose + override + data-test | 与生产同构 | 双容器共享 SQLite、审核全流程、端到端验收 |
| ④ 生产上线 | make rebuild + nas-up | 真实 NAS | 灰度观察 + 回滚预案 |

### 15.2 ① 单元测试（新增 test_nas_sync.py，沿用 test_app.py 的 unittest 风格）

合成图片（PIL 生成纯色/渐变/噪声/模糊图）+ mock 人脸识别（注入假 embedding）
+ mock 视觉/通知 HTTP，不依赖模型与网络：

| 用例组 | 断言 |
|--------|------|
| 精确去重 | 同内容改名/换路径不重导（source_hash） |
| dHash 聚类 | 连拍聚为一簇；**清晰图胜过模糊图/首图**；阈值边界 |
| 限额挑选 | >9 张只留 9，时段覆盖；超额记 culled |
| 起点过滤 | < NAS_START_DATE 记 before_start 不导入 |
| 按天归组 | 一天一条；pending 追加；published 后新建"补充"；满 9 不追加 |
| 回收站 | 拒绝→trashed；恢复→pending；3 天到期清理（freeze 时间）；永久删除 |
| 权限过滤 | viewer 时间线/API/媒体路由看不到 pending/trashed；管理员可见 |
| 通知 | 聚合一条、间隔防抖、失败不阻塞（mock HTTP） |
| 回归 | 手动上传仍默认 published，行为不变（跑现有 test_app.py） |

```bash
venv/bin/pytest test_nas_sync.py test_app.py test_backup.py -v
venv/bin/ruff check .
```

### 15.3 ② worker 本地干跑（无 NAS、不碰生产数据）

```bash
mkdir -p /tmp/nas-test/inbox /tmp/nas-test/data
# 放入样本：含孩子照/无孩子照/连拍组/无 EXIF 图/起点前旧照（从 NAS 拷少量即可）
cp -r data/nas-inbox/2026/3 /tmp/nas-test/inbox/   # 示例
DATABASE_PATH=/tmp/nas-test/data/diary.db \
UPLOAD_FOLDER=/tmp/nas-test/data/uploads \
NAS_INBOX_PATH=/tmp/nas-test/inbox \
NAS_SYNC_ENABLED=1 \
venv/bin/python nas_sync.py --once        # 单轮模式，跑完即退，便于验证
# 无模型/基准照时可用 --mock-face 跳过推理（只验流水线）
sqlite3 /tmp/nas-test/data/diary.db \
  "SELECT id,entry_date,status,title FROM entries; SELECT action,count(*) FROM nas_import_log GROUP BY action;"
```

验收：pending 条目/日志分类/缓存命中符合预期；再跑一次 --once 零新增（幂等）。

### 15.4 ③ 本地 Docker 联调（与生产**并行**，端口/数据双隔离）

`docker-compose.test.yml`（override，仅验证用）四重隔离：
- **端口**：测试站点 `5001:5000`（`ports: !override` 替换而非合并），生产 5000 不受影响
- **项目/容器名**：`-p child-diary-test` + `child-diary-test`/`child-diary-sync-test`，
  与生产容器互不干扰，可同时运行
- **数据**：DB/uploads 用独立 `./data-test`；inbox 用 `./tests/fixtures/nas-inbox`
  （不挂真实 NAS）；扫描间隔缩短为 30s
- **账号**：override 内置测试密码哈希（test-password / viewer-password），
  不依赖生产 .env 密码

```yaml
services:
  app:
    container_name: child-diary-test
    ports: !override
      - "5001:5000"
    environment:
      DATABASE_PATH: /data-test/diary.db
      UPLOAD_FOLDER: /data-test/uploads
      ADMIN_PASSWORD_HASH: "..."   # 测试专用，$$ 转义
      VIEWER_PASSWORD_HASH: "..."
    volumes:
      - ./data-test:/data-test
  nas-sync:
    container_name: child-diary-sync-test
    environment:
      DATABASE_PATH: /data-test/diary.db
      UPLOAD_FOLDER: /data-test/uploads
      NAS_INBOX_PATH: /fixture-inbox
      NAS_SYNC_INTERVAL: "30"
      TZ: Asia/Shanghai
    volumes:
      - ./data-test:/data-test
      - ./tests/fixtures/nas-inbox:/fixture-inbox:ro
```

```bash
mkdir -p data-test tests/fixtures/nas-inbox   # 放入测试照片；DB 自动 init_db
make nas-test-up      # 启动联调（生产 5000 照常运行）
make nas-test-logs    # 观察 worker
# 首次需添加基准照（写入 data-test 库）：
#   docker compose -p child-diary-test --env-file .env.docker \
#     -f docker-compose.yml -f docker-compose.test.yml --profile nas \
#     run --rm nas-sync python nas_sync.py --add-ref /data/face-refs/<照片>
venv/bin/python tests/acceptance_nas.py       # 21 项验收，默认 http://localhost:5001
make nas-test-down    # 移除联调环境，生产不受影响
```

**端到端验收清单（对应 M1 验收标准）**：

| # | 操作 | 预期 |
|---|------|------|
| 1 | fixture 放入含孩子新照 | ≤30s 出现 pending 条目 |
| 2 | 放入无孩子照片 | 不出现，日志 not_child |
| 3 | 放入 5 张连拍 | 只留最清晰 1 张，日志 similar_dup |
| 4 | 同天 >9 张命中 | 只留 9，日志 culled |
| 5 | 放入 2026-07-24 前旧照 | 不导入，日志 before_start |
| 6 | 审核通过 | 时间线可见，viewer 可见 |
| 7 | 拒绝 → 回收站恢复 | trashed → 恢复回 pending |
| 8 | 模拟 trashed 超 3 天 | worker 自动永久清理 |
| 9 | viewer 直访 pending 媒体 URL | 404/403，不泄漏 |
| 10 | 重启 nas-sync 容器 | 断点续跑，重复扫描零重复 |
| 11 | 手动上传一张 | 仍直接 published（回归） |
| 12 | 拔掉 fixture（模拟 NAS 离线） | 状态 error，不误判"无新照片" |

### 15.5 ④ 生产上线（前提：①②③ 全绿）

```bash
make backup                 # 上线前先备份
git checkout master && git merge feature/nas-auto-import
make rebuild                # 更新 app 镜像：DB 迁移+status 过滤+审核页
# 验证主站无回归：手动上传/时间线/登录正常
make nas-up                 # 启用 worker（profile nas，默认不启）
make nas-logs               # 观察首轮：挂载健康/模型加载/基准照/扫描统计
```

首轮安全性：NAS_START_DATE 限定只处理 2026-07-24 之后（当前为 0 张），
即使误启也不会批量导入历史照片；无基准照时 worker 置 error 不导入。

### 15.6 回滚预案

| 场景 | 操作 |
|------|------|
| worker 异常/误导入 | `make nas-down`（停 worker 即可，主站不受影响） |
| 新 app 代码异常 | `git revert` + `make rebuild`；DB 迁移全部为**加列/加表**，旧代码兼容 |
| 已产生的 pending | 审核页批量拒绝进回收站，或直接 SQL 清理（NAS 原件始终无损） |

### 15.7 Makefile 新增目标

```makefile
nas-up:    ## 启用 NAS 同步 worker
	$(COMPOSE) --profile nas up -d nas-sync
nas-down:  ## 停用 worker
	$(COMPOSE) --profile nas stop nas-sync
nas-logs:  ## worker 日志
	$(COMPOSE) logs -f --tail=100 nas-sync
nas-ref:   ## 添加基准照：make nas-ref PHOTO=path/to/face.jpg
	$(COMPOSE) --profile nas run --rm nas-sync python nas_sync.py --add-ref $(PHOTO)
test:      ## 单元测试
	venv/bin/pytest test_app.py test_backup.py test_nas_sync.py -v
```
# NAS 照片自动导入方案（飞牛OS · 全量备份 · 审核发布）

> 状态：设计稿 v2（分支 `feature/nas-auto-import`，仅文档，未实现）
> 日期：2026-12-14
> 关联：`app.py`（媒体流水线）、`docker-compose.yml`（部署）、`DEPLOYMENT.md` 第十五节

## 已确认的需求决策

| 问题 | 决策 |
|------|------|
| NAS 系统 | **飞牛OS（fnOS）**，Debian 系，支持 SMB/NFS/WebDAV |
| NAS 照片范围 | **手机全量备份**（未按孩子筛选）→ 网站侧必须做人脸识别筛选 |
| 发布方式 | **先待审核**：自动导入的条目为 pending，管理员审核通过后才上时间线 |
| 归组粒度 | **一天一条**（按 EXIF 拍摄日期） |
| 当前阶段 | 仅设计文档，不实现 |

---

## 一、背景与目标

手机通过飞牛 App 自动全量备份照片到 NAS（内网）。网站需要：
1. 自动发现 NAS 新增照片，**识别出有孩子的照片**（全量备份中筛选）
2. 按拍摄日期一天一条，自动创建**待审核**条目
3. 管理员在后台审核：通过 → 上时间线；拒绝 → 删除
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
                                     │ SMB 只读挂载（宿主机 fstab）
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

### 3.2 NAS → 宿主机：SMB 只读挂载（推荐）

fnOS 原生支持 SMB（设置 → 文件服务 → SMB 开启）。宿主机 fstab：

```
//<NAS内网IP>/<备份共享名>  /home/steven/child-diary/data/nas-inbox  cifs  credentials=/etc/nas-cred,ro,uid=1000,gid=1000,vers=3.0,_netdev,nofail  0  0
```

- `/etc/nas-cred`：fnOS 账号密码（root 600，建议专用只读账号）
- `ro` 只读 + `nofail` 防止 NAS 离线卡住宿主机启动
- compose 追加：`./data/nas-inbox:/nas-inbox:ro`

备选通道（SMB 不可用时）：
| 方案 | 说明 |
|------|------|
| NFS | fnOS 支持 NFS，性能更好；权限按 uid 映射，配置略繁 |
| WebDAV + rclone mount | fnOS 支持 WebDAV；rclone 挂载带缓存，适合小文件多的场景 |
| fnOS Docker 跑 Immich | 重方案：手机改传 Immich，走其公开 API。仅在 SMB 方案受阻时考虑 |

### 3.3 挂载健康检测

worker 每轮扫描前检查：
- `os.path.ismount('/nas-inbox')` 为真
- 目录非空且可读（放一个探针：能否列出至少 1 个文件）

失败 → `nas_sync_state.status='error'`，message 提示"NAS 挂载不可用"，
**绝不把挂载断开误判为"没有新照片"**。

### 3.4 备份排除

`data/nas-inbox` 是 NAS 原件的挂载视图，**必须排除**在一切备份之外：
- `backup.py`：遍历 uploads 时不涉及（路径独立），但 cron 的
  `~/backups/child-diary/backup.sh` 打包 `data/` 时需显式排除 `data/nas-inbox`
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
- 首次全量（假设 1 万张）：约 1~3 小时，**限流夜间跑**：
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
  -- 'published' | 'pending'
CREATE INDEX IF NOT EXISTS idx_entries_status ON entries(status);

-- 2) media：溯源 + 去重
ALTER TABLE media ADD COLUMN source_hash TEXT DEFAULT '';
ALTER TABLE media ADD COLUMN source_path TEXT DEFAULT '';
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
    action TEXT NOT NULL,             -- imported | dup | no_face | not_child | no_date | failed
    detail TEXT DEFAULT '',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_nas_import_log_hash ON nas_import_log(source_hash);
```

### 去重策略（三层）

1. `media.source_hash` 唯一索引：同内容文件绝不重复导入（改名/换路径也能识别）
2. `nas_face_cache` + `nas_import_log`：no_face / not_child / no_date 的文件
   结论持久化，重扫直接跳过，不重复推理
3. 与手动上传的重复：M1 不做（压缩图与原图 hash 不同）；M4 可选 pHash
   近似匹配，仅提示"疑似重复"，不自动删

### 审核状态规则

- 公开时间线 `/`、条目 API、`/uploads/<fn>` 媒体路由：
  **pending 条目的媒体仅管理员可见**（viewer 也不可见），
  `serve_upload` 需联查 entries.status
- 手动上传条目默认 published，行为完全不变
- NAS 条目默认 pending；审核通过 → published；拒绝 → 删除条目
  （级联删 media 与 uploads 文件，现有删除逻辑复用；NAS 原件不动）
- **同一天补充照片**：若当天 NAS 条目仍 pending → 追加媒体；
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
        无日期或 < 2000 年 → 记 no_date，进"未归类"清单（M2 人工处理）
     d. 命中且日期有效 → 加入当天待导入组
  4. 按天导入（每天一个事务）：
     a. 找当天 source='nas' 条目：
        pending → 复用；published → 新建"补充"pending 条目；无 → 新建
        标题：NAS_ENTRY_TITLE_TEMPLATE（默认 "{m}月{d}日 · 自动导入"）
     b. 每文件走现有流水线：
        复制到 uploads/<eid>/ → originals/ 留原图 → convert_heic →
        compress_image → generate_thumbnail → INSERT media(status='ready')
     c. 写 import_log(imported)，更新统计
  5. 更新 cursor 与 nas_sync_state
  6. 单文件失败不中断整批：记 failed，下轮重试（连续 3 次失败放弃并告警日志）
```

实现要点：
- **小重构前置**：app.py 模块级的 `recover_pending_conversions()` 改为
  显式函数调用（app 启动时调用），避免 worker `import app` 时产生副作用
- **原子性**：先复制文件再写 DB；事务失败清理已复制文件
- **只读**：对 `/nas-inbox` 只读打开，不删不改不移动
- **时区**：EXIF 无时区，按宿主机本地时区解释（与手动上传一致）
- **模型加载失败 / 无基准照**：worker 置 error 状态并明确提示
  "请先添加孩子基准照"，不盲目导入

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
`nas-down`、`nas-ref`（CLI 添加基准照）。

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
| `NAS_FULL_SCAN_HOURS` | `24` | 全量兜底扫描周期 |

---

## 九、审核与管理界面

### 9.1 审核页 `/admin/review`（M1 最小版，仅管理员）

- 待审核条目列表（按日期倒序），每条展示全部照片缩略图
- 操作：**通过**（单条/批量）、**拒绝并删除**（二次确认）、进入编辑页修改后再通过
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
| **M1 核心闭环** | DB 迁移；Dockerfile.sync + nas_sync.py（扫描/去重/人脸识别/按天归组/pending 导入）；SMB 挂载文档；CLI 基准照管理；**最小审核页**（列表/通过/拒绝）；时间线与媒体路由 status 过滤；backup 排除 nas-inbox | 手机传含孩子的照片到 NAS → 一个扫描周期内出现 pending 条目（无孩子照片不出现）→ 审核通过后上时间线；重复扫描零重复；重启续传正常 |
| **M2 管理完善** | /admin/nas 状态页、手动触发、导入历史、未归类处理、基准照 UI、阈值调节、来源标记 | 后台可观测同步全貌，失败可重试，基准照可在线维护 |
| **M3 视频** | Live Photo / MOV 导入（人脸抽帧判定 + convert_video_async 复用） | NAS 的 MOV 自动转 MP4 进 pending 审核 |
| **M4 可选优化** | pHash 疑似重复提示；基准照更新批量重算 UI；NFS/WebDAV 通道适配 | 按需 |

工作量估计：M1 约 3~4 天（人脸识别调参占大头），M2 约 1~2 天，M3 约 1 天。

---

## 十一、风险与对策

| 风险 | 对策 |
|------|------|
| 儿童人脸识别准确率（孩子长相变化快、侧脸/遮挡） | 多年龄基准照 5~10 张；阈值略宽松 + 审核兜底；定期补基准照 |
| 首次全量推理耗时长（万张级） | 缓存永久化 + 限流夜间跑 + 可中断续跑 |
| SMB 断开被误判为"无新照片" | ismount + 探针检测，异常置 error（§3.3） |
| NAS mtime 不可靠漏文件 | 每 24h 全量 hash 兜底（缓存使命中文件零推理成本） |
| worker 镜像体积大（~1GB+） | 独立 Dockerfile.sync，app 镜像不受影响 |
| 模型下载受网络限制 | 一次性下载放 data/models/，文档给出 gh-proxy 地址 |
| 两容器写 SQLite 冲突 | WAL + busy_timeout 已就绪；按天小事务 |
| pending 媒体泄漏给 viewer | serve_upload 联查 entries.status，pending 仅管理员（§五） |
| 已发布日期的新照片绕过审核 | 新建"补充"pending 条目而非追加（§五） |
| 备份打包 NAS 挂载目录 | cron 脚本显式排除 data/nas-inbox（§3.4） |
| import app 模块副作用 | recover_pending_conversions 改显式调用（§六） |
| 隐私 | 全流程本地推理，照片不出内网；NAS 专用只读账号 |

---

## 十二、实施前待确认清单

已确认：fnOS / 全量备份 / 待审核 / 一天一条（见文首）。

剩余待确认（M1 开工前）：
1. **飞牛 App 备份的实际落盘目录**与 SMB 共享名（fnOS 网页端可查）
2. NAS 内网 IP / 主机名；是否可建专用只读 SMB 账号
3. 现有照片总量（估算首次推理时长）；孩子当前年龄（准备基准照）
4. 宿主机到 NAS 的网络是否稳定有线（SMB 挂载质量）
5. buffalo_l 模型下载渠道验证（gh-proxy / 镜像站）
6. 审核拒绝的条目：直接删除（本方案默认）还是留回收站 N 天？
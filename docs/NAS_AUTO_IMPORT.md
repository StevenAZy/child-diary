# NAS 照片自动导入方案（Auto Import from NAS）

> 状态：设计稿（分支 `feature/nas-auto-import`）
> 日期：2026-12-14
> 关联：`app.py`（媒体流水线）、`docker-compose.yml`（部署）、`DEPLOYMENT.md` 第十五节

---

## 一、背景与目标

手机照片已自动备份到 NAS（内网）。希望网站**自动发现 NAS 中与孩子相关的照片**，
按拍摄日期**自动创建时间线条目**，无需手动上传。

目标：
1. 增量同步：只处理新增照片，重启/断网后能续传，不重复导入
2. 自动归组：按 EXIF 拍摄日期，一天一条日记（可配置）
3. 复用现有流水线：HEIC 转换、图片压缩、缩略图、原图保留，与手动上传效果一致
4. 可管理：后台能看到同步状态、导入历史，能一键删除误导入的条目
5. 安全：NAS 侧只读，绝不修改/删除 NAS 原始文件

非目标（本期不做）：
- 手机 → NAS 的上传链路（由现有备份方案完成，见 §3.1）
- 视频导入（M3 阶段，见 §10）
- 人脸识别筛选（M4 可选阶段，见 §4.2）

---

## 二、总体架构

```
┌────────┐  自动备份   ┌─────────────┐   只读挂载    ┌──────────────────┐
│  手机   │ ─────────> │     NAS     │ ───────────> │ 宿主机            │
│(照片App)│  SMB/WebDAV │ /child-photos│  SMB/NFS/    │ ./data/nas-inbox │
└────────┘  /Immich    └─────────────┘  rclone      └────────┬─────────┘
                                                            │ 只读 bind mount
                                                            ▼
                                              ┌──────────────────────────┐
                                              │ nas-sync 容器（新增）      │
                                              │ 扫描→去重→日期提取→按天归组 │
                                              │ →压缩/转换→写入 SQLite     │
                                              └────────────┬─────────────┘
                                                           │ /data（共享卷，WAL）
                                                           ▼
                                              ┌──────────────────────────┐
                                              │ app 容器（现有 Flask）     │
                                              │ 时间线直接展示新条目        │
                                              └──────────────────────────┘
```

关键决策：**独立 worker 容器**而非 app 内线程。
- 同步是长时批处理（扫描上万张照片），放 gunicorn worker 里会占用请求线程、
  重启 app 会中断同步；独立容器互不影响
- 与现有 `convert_video_async` 线程模式解耦，崩溃只影响同步本身
- SQLite WAL 已支持多进程并发读写（`connect_db` 已设 busy_timeout=5000），
  两个容器共享 `/data` 即可，无需引入消息队列

---

## 三、NAS 接入方式

### 3.1 手机 → NAS（前置条件，不在本项目范围）

任选其一，只要最终照片落在 NAS 的一个**专用目录/相册**中：

| 方案 | 说明 |
|------|------|
| Synology Photos / QNAP QuMagie | 手机 App 自动备份，按人物/相册归类 |
| Immich（自建） | 手机 App 自动备份，API 完善，推荐自建场景 |
| PhotoSync / FolderSync | 直接 SMB/WebDAV 上传到指定目录 |

### 3.2 NAS → 网站：候选方案对比

| 方案 | 原理 | 优点 | 缺点 | 结论 |
|------|------|------|------|------|
| **A. 宿主机只读挂载**（推荐） | SMB/NFS 挂到 `./data/nas-inbox`，worker 当本地目录扫描 | 零 API 依赖、实现最简单、NAS 品牌无关 | 需宿主机配置挂载；SMB 断连需处理 | **M1 采用** |
| B. Immich API | worker 调 `/api/assets` 增量拉取 | 有相册/人物筛选、元数据全 | 绑定 Immich；需 API key | M2 可选适配器 |
| C. Synology Photos API | FileStation/Synology Photos API | 群晖原生 | API 私有、版本差异大 | 不做 |
| D. SFTP/WebDAV 直连 | worker 内用 paramiko/webdavclient 拉取 | 不依赖宿主机挂载 | 多一套凭据管理、增量遍历慢 | 备选 |

**推荐 A**：架构上把"取文件"抽象为 `Source` 接口，挂载目录是默认实现，
后续加 Immich 适配器不动核心流水线。

挂载示例（宿主机 `/etc/fstab`，只读）：

```
//nas.local/child-photos  /home/steven/child-diary/data/nas-inbox  cifs  credentials=/etc/nas-cred,ro,uid=1000,gid=1000,vers=3.0,_netdev,nofail  0  0
```

compose 中追加挂载：`./data/nas-inbox:/nas-inbox:ro`

> 注意：`data/nas-inbox` 是挂载点，**不能**被 backup.py / cron 备份打包进去
> （备份的是 NAS 原件的副本，无意义且巨大）。backup.py 需排除该目录。

---

## 四、"与孩子相关"的判定

### 4.1 M1：目录约定（简单可靠，推荐起步）

NAS 上建专用目录，手机备份规则只往这里传孩子的照片：

```
/child-photos/
├── inbox/          # 待导入（手机自动上传落这里）
└── archive/        # 可选：导入后由 NAS 侧任务归档（网站不动 NAS 文件）
```

worker 只扫 `inbox/`（可配置子目录）。是否"孩子相关"由**上传端**保证，
网站不做内容判断。误传的照片在后台删除条目即可（不影响 NAS 原件）。

### 4.2 M4（可选）：人脸识别筛选

若 NAS 是全量照片备份、无法按目录区分：
- 用 InsightFace（buffalo_l 模型）检测+ embedding，与 3~5 张孩子基准照比对，
  余弦相似度 > 阈值（如 0.4）才导入
- 作为独立过滤步骤插在流水线中，CPU 可跑（每张 ~0.5s），不阻塞主站
- 代价：镜像体积 +1GB、需维护基准照；**默认关闭**，`NAS_FACE_FILTER=1` 启用

### 4.3 通用排除规则（M1 即做）

- 跳过截图/无 EXIF 拍摄时间的图（可配置 `NAS_REQUIRE_EXIF_DATE=1`，
  无日期的落到"未归类"待人工处理，而不是错误地归到导入当天）
- 跳过小于 50KB 的图（表情包/缩略图缓存）
- 扩展名白名单：jpg/jpeg/png/heic/heif（与 `allowed_file` 一致）
- Live Photo 的 .mov 配对文件 M1 跳过，M3 处理

---

## 五、数据模型变更

全部向后兼容（`init_db` 迁移模式，与现有 `media.status` 迁移一致）：

```sql
-- entries 增加来源标记（手动上传为 'manual'）
ALTER TABLE entries ADD COLUMN source TEXT NOT NULL DEFAULT 'manual';
-- source: 'manual' | 'nas'

-- media 增加溯源字段
ALTER TABLE media ADD COLUMN source_hash TEXT DEFAULT '';   -- 原文件 SHA256
ALTER TABLE media ADD COLUMN source_path TEXT DEFAULT '';   -- NAS 相对路径
CREATE UNIQUE INDEX IF NOT EXISTS idx_media_source_hash
    ON media(source_hash) WHERE source_hash != '';

-- 同步状态（单行表，存游标）
CREATE TABLE IF NOT EXISTS nas_sync_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_scan_at TIMESTAMP,
    last_success_at TIMESTAMP,
    cursor TEXT DEFAULT '',          -- 目录模式: 上次扫描时间戳；Immich: updatedAfter
    status TEXT DEFAULT 'idle',      -- idle | scanning | importing | error
    message TEXT DEFAULT ''
);

-- 导入日志（后台展示 + 失败重试依据）
CREATE TABLE IF NOT EXISTS nas_import_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_path TEXT NOT NULL,
    source_hash TEXT NOT NULL,
    entry_id INTEGER,                -- 成功时关联的条目
    action TEXT NOT NULL,            -- imported | skipped_duplicate | skipped_rule | failed
    detail TEXT DEFAULT '',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_nas_import_log_hash ON nas_import_log(source_hash);
```

去重策略（三层）：
1. `source_hash` 唯一索引：同一文件内容绝不重复导入（跨路径改名也能识别）
2. `nas_import_log` 中 `skipped_rule/failed` 记录：失败文件下轮重试，
   规则跳过的不再反复计算
3. 与手动上传的重复：M1 不做感知去重（手动传的压缩图与 NAS 原图 hash 不同）；
   可选 M2 用 pHash 近似匹配提示"疑似重复"，不自动删

---

## 六、同步流水线（worker 核心逻辑）

新文件 `nas_sync.py`（与 app.py 同级，复用其函数）：

```
loop（每 NAS_SYNC_INTERVAL 秒，默认 300）:
  1. 扫描 inbox，列出候选文件（扩展名白名单 + 大小过滤）
  2. 增量过滤：mtime > cursor 的文件优先；每 N 轮做一次全量 hash 兜底
     （防止 mtime 不可靠的 NAS 文件系统漏文件）
  3. 对每个候选：
     a. 计算 SHA256 → 查 media.source_hash / import_log，重复则跳过
     b. 提取 EXIF 拍摄日期（复用 extract_image_date）
        无日期 → 记 skipped_rule，进"未归类"清单
     c. 按日期归组：entry_date = 拍摄日（本地时区）
  4. 按天批量导入（每天一个事务）：
     a. 查当天是否已有 source='nas' 的条目 → 有则追加媒体，无则新建
        标题："{M}月{D}日 · 自动导入"（可配 NAS_ENTRY_TITLE_TEMPLATE）
        内容：空（或 "来自 NAS 自动导入 N 张照片"）
     b. 每个文件走现有流水线（复用 app.py 函数，不重写）：
        复制到 uploads/<eid>/ → 保留 originals/ → convert_heic →
        compress_image → generate_thumbnail → INSERT media(status='ready')
     c. 写 import_log(imported)，更新 cursor
  5. 更新 nas_sync_state（last_success_at / status / 统计）
  6. 异常：单文件失败不中断整批，记 failed 下轮重试；
     连续整批失败 → status=error，后台可见
```

实现要点：
- **复用而非复制**：`from app import compress_image, convert_heic, extract_image_date, ...`
  导入 app 模块会触发 `init_db()`（幂等，安全）；注意 app 导入时不应启动
  视频恢复线程的副作用——`recover_pending_conversions()` 在模块级执行，
  worker 里执行一次也无害（幂等），但建议将其移入函数由 app 启动时显式调用（小重构）
- **限流**：每批最多 `NAS_BATCH_SIZE`（默认 50）张，批间 sleep，
  避免 NAS 挂载 IO 打满影响主站读图
- **原子性**：文件先复制到 uploads 再写 DB；DB 事务失败则清理已复制文件
- **只读 NAS**：worker 对 `/nas-inbox` 只读打开；不删除、不移动、不改名
- **时区**：EXIF 无时区信息，按宿主机本地时区解释（与现有手动上传一致）

---

## 七、部署变更（docker-compose.yml）

```yaml
  nas-sync:
    build: .
    image: child-diary:latest          # 与 app 同镜像，不同 command
    container_name: child-diary-sync
    restart: unless-stopped
    command: python nas_sync.py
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

- `NAS_SYNC_ENABLED=0` 时 worker 直接 sleep 循环（容器在但不干活），
  或用 compose profile `nas` 控制是否创建容器（推荐 profile，默认不启用）
- 宿主机挂载点 `data/nas-inbox` 由 fstab 保证；未挂载时 worker 检测到
  目录为空/不存在 → status=error 并提示，不误判为"没有新照片"
- 镜像无需新增依赖（M1）；M4 人脸识别才加 insightface/onnxruntime

---

## 八、配置项（.env / .env.example 追加）

| 变量 | 默认 | 说明 |
|------|------|------|
| `NAS_SYNC_ENABLED` | `0` | 总开关 |
| `NAS_INBOX_PATH` | `/nas-inbox` | 待导入目录（容器内路径） |
| `NAS_SYNC_INTERVAL` | `300` | 扫描间隔（秒） |
| `NAS_BATCH_SIZE` | `50` | 每批最多导入张数 |
| `NAS_REQUIRE_EXIF_DATE` | `1` | 无拍摄时间的照片跳过（进未归类清单） |
| `NAS_MIN_FILE_SIZE` | `51200` | 小于此字节数跳过 |
| `NAS_ENTRY_TITLE_TEMPLATE` | `{m}月{d}日 · 自动导入` | 自动条目标题 |
| `NAS_GROUP_BY` | `day` | 归组粒度：day（M2 可加 month） |
| `NAS_FACE_FILTER` | `0` | M4：人脸识别筛选开关 |

---

## 九、管理界面（M2）

后台新增「NAS 同步」页（`/admin/nas`，仅管理员）：

1. **状态卡片**：上次扫描/成功时间、cursor、累计导入数、当前状态
2. **手动触发**：`POST /api/nas/sync`（写标志文件/DB 标志，worker 下轮立即执行）
3. **导入历史**：`nas_import_log` 分页列表，failed 项可单条重试
4. **未归类清单**：无 EXIF 日期的文件，可手动指定日期后导入
5. 时间线上 `source='nas'` 的条目显示小标记（如 📥），编辑页可正常改标题/正文/删除
   （删除条目即删除导入副本，NAS 原件不受影响）

API 全部走现有 CSRF + 管理员会话校验。

---

## 十、分阶段实施计划

| 阶段 | 内容 | 验收标准 |
|------|------|----------|
| **M1 核心导入** | DB 迁移；nas_sync.py（目录扫描+去重+按天归组+复用流水线）；compose worker；fstab 挂载文档；backup.py 排除 nas-inbox | 手机传 3 张不同日期照片到 inbox，5 分钟内时间线出现对应条目；重复扫描不产生重复；重启容器续传正常 |
| **M2 管理界面** | /admin/nas 状态页 + 手动触发 + 导入历史 + 未归类处理；时间线来源标记 | 后台可见同步状态，可手动触发，失败可重试 |
| **M3 视频** | Live Photo / MOV 导入，复用 convert_video_async + status='pending' 机制 | NAS 的 MOV 自动转 MP4 并出现在时间线 |
| **M4 可选** | Immich API 适配器；人脸识别筛选；pHash 疑似重复提示 | 按需求启用 |

工作量估计：M1 约 1~2 天，M2 约 1 天，M3 约半天。

---

## 十一、风险与对策

| 风险 | 对策 |
|------|------|
| SMB 挂载断开，worker 把"目录空"当"无新照片" | 检测挂载点（`os.path.ismount` + 探针文件），异常置 error 状态 |
| NAS 文件 mtime 不可靠导致漏扫 | 周期性全量 hash 兜底（每 24h 一轮） |
| 大批量首次导入（上万张）打满 IO/CPU | NAS_BATCH_SIZE 限流 + 批间 sleep；首晚低峰跑 |
| 两容器写 SQLite 冲突 | WAL + busy_timeout 已就绪；导入按天小事务，避免长事务 |
| 误导入非孩子照片 | 目录约定从源头控制；后台可删；M4 人脸过滤兜底 |
| EXIF 日期错误（相机时间没设对） | 未归类/异常日期（早于 2000 年）进人工清单 |
| 备份把 NAS 挂载目录打包 | backup.py 与 cron 脚本显式排除 nas-inbox |
| worker 导入 app 模块的副作用 | 将 recover_pending_conversions 改为显式调用（小重构，M1 内完成） |

---

## 十二、待确认问题（实施前需回答）

1. **NAS 品牌/型号与文件系统**？（决定挂载方式：SMB/NFS/其他）
2. **手机用什么 App 备份到 NAS**？能否指定上传到专用目录/相册？
   （若用 Immich，M1 可直接考虑 API 适配器替代挂载）
3. NAS 照片是**全量备份**还是**已经按孩子筛选**？（决定是否需要 M4 人脸识别）
4. 自动创建的条目**直接发布**还是**先待审核**？（本方案默认直接发布 + 来源标记，
   如需审核模式，entries 加 `published` 字段，时间线过滤）
5. 一天照片很多时（如生日 100+ 张），一天一条是否合适？（可按 NAS_GROUP_BY 调整）
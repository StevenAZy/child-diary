# 🍑 小宝的成长日记 (Child Growth Diary)

一个记录孩子成长的私人网站，支持图片/视频上传、时间线展示、管理后台等功能。

## ✨ 功能特性

- 📅 **时间线展示** - 按日期排序，文字+图片/视频交替显示
- 📝 **日记管理** - 创建、编辑、删除日记
- 🖼️ **媒体上传** - 支持图片和视频上传
- 📱 **手机适配** - 响应式设计，支持手机端
- 🔒 **全站密码保护** - 浏览需登录；管理员可编辑，访客（家人）只读；禁止搜索引擎收录
- 🔄 **自动转换** - iPhone HEIC 图片自动转 JPG，MOV 视频自动转 MP4
- 🖼️ **自动生成缩略图** - 视频自动截取封面
- 📸 **图片压缩** - 上传时自动压缩，生成缩略图
- 🚀 **性能优化** - 图片懒加载、浏览器缓存

## 🛠️ 技术栈

| 组件 | 技术 |
|------|------|
| 后端 | Python + Flask |
| 数据库 | SQLite |
| 图片处理 | Pillow + pillow-heif |
| 视频处理 | FFmpeg |
| WSGI | Gunicorn |

## 📦 安装步骤

### 1. 克隆仓库

```bash
git clone https://github.com/yourusername/child-diary.git
cd child-diary
```

### 2. 创建虚拟环境

```bash
python3 -m venv venv
source venv/bin/activate  # Linux/Mac
# 或
venv\Scripts\activate  # Windows
```

### 3. 安装依赖

```bash
pip install -r requirements.txt
```

### 4. 配置环境变量

```bash
cp .env.example .env
# 编辑 .env 文件，设置你的密码和密钥
```

### 5. 生成密码哈希

```bash
python3 -c "from werkzeug.security import generate_password_hash; print(generate_password_hash('your-password'))"
```

将生成的哈希值填入 `.env` 文件的 `ADMIN_PASSWORD_HASH`。

### 6. 启动应用

```bash
# 开发模式
python3 app.py

# 生产模式
gunicorn -w 2 -b 0.0.0.0:5000 app:app
```

## 📁 项目结构

```
child-diary/
├── app.py                    # Flask 主程序
├── requirements.txt          # Python 依赖
├── .env.example              # 环境变量示例
├── .gitignore                # Git 忽略文件
├── README.md                 # 项目说明
├── templates/                # HTML 模板
│   ├── timeline.html         # 时间线页面
│   ├── admin.html            # 写日记页面
│   ├── edit.html             # 编辑日记页面
│   └── login.html            # 登录页面
├── static/                   # 静态文件
│   └── favicon.svg           # 图标
├── Dockerfile                # Docker 镜像定义
├── docker-compose.yml        # Docker 编排（含可选 cloudflared）
├── Makefile                  # make up / logs / backup 等运维命令
└── data/                     # 数据目录（不提交到 Git）
    ├── diary.db              # SQLite 数据库
    └── uploads/              # 上传的媒体文件
```

## 🔧 配置说明

### 环境变量

| 变量 | 说明 | 默认值 |
|------|------|--------|
| `SECRET_KEY` | Flask 会话密钥 | 随机生成 |
| `ADMIN_PASSWORD_HASH` | 管理员密码哈希 | 无默认值，必须设置 |
| `VIEWER_PASSWORD_HASH` | 访客（只读）密码哈希 | 可选；不设置则仅管理员可登录 |
| `TRUST_PROXY` | 反向代理后设为 1（正确识别 IP/HTTPS，启用 Secure cookie） | 未设置 |
| `BACKUP_KEEP` | 备份保留份数 | 30 |

### 数据库

数据库会在首次运行时自动创建，包含以下表：
- `entries` - 日记条目
- `media` - 媒体文件记录

## 🚀 部署

### 使用 Docker（推荐）

仓库已包含 `Dockerfile`、`docker-compose.yml` 和 `Makefile`：

```bash
# 1. 配置 .env（密码哈希）和 .secret_key（会话密钥文件，必须存在）
cp .env.example .env   # 编辑填入密码哈希
touch .secret_key      # 或写入随机密钥: python3 -c "import os; print(os.urandom(32).hex())" > .secret_key

# 2. 准备数据目录（已有数据则迁移进去）
mkdir -p data
# mv diary.db data/ && mv uploads data/uploads

# 3. 构建并启动
make up        # 等价于 docker compose --env-file .env.docker up -d --build
make logs      # 查看日志
make backup    # 手动备份到 backups/
```

数据持久化：`data/`（数据库 + uploads）、`backups/`、`.env`、`.secret_key` 均挂载到容器，重建镜像不丢数据。

> 注意：数据库使用 WAL 模式，必须挂载整个目录（不能只挂载 diary.db 单文件）。
> compose 使用 `--env-file .env.docker`，避免应用 `.env` 中密码哈希的 `$` 被当作变量插值。

### 使用 Systemd (Linux)（旧方式）

创建服务文件 `/etc/systemd/system/child-diary.service`:

```ini
[Unit]
Description=Child Growth Diary
After=network.target

[Service]
Type=simple
User=your-username
WorkingDirectory=/path/to/child-diary
ExecStart=/path/to/child-diary/venv/bin/gunicorn -w 2 -b 0.0.0.0:5000 app:app
Restart=always
RestartSec=5
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
```

启动服务：

```bash
sudo systemctl daemon-reload
sudo systemctl enable child-diary
sudo systemctl start child-diary
```

## 📸 截图

(添加你的截图)

## 🤝 贡献

欢迎提交 Issue 和 Pull Request！

## 📄 许可证

MIT License

## 🙏 致谢

- [Flask](https://flask.palletsprojects.com/)
- [Pillow](https://python-pillow.org/)
- [FFmpeg](https://ffmpeg.org/)

# Child Diary Docker 运维命令
# 用 --env-file .env.docker 避免 compose 解析应用 .env 中密码哈希的 $ 符号
COMPOSE = docker compose --env-file .env.docker

.PHONY: up down restart logs ps build rebuild backup shell tunnel

up:            ## 启动（后台）
	$(COMPOSE) up -d

down:          ## 停止并移除容器（数据在 data/ 不受影响）
	$(COMPOSE) down

restart:       ## 重启
	$(COMPOSE) restart

logs:          ## 跟踪日志
	$(COMPOSE) logs -f --tail=100

ps:            ## 查看状态
	$(COMPOSE) ps

build:         ## 构建镜像
	$(COMPOSE) build

rebuild:       ## 重新构建并重启（代码更新后）
	$(COMPOSE) up -d --build

backup:        ## 手动备份（输出到 backups/）
	$(COMPOSE) exec app python backup.py

shell:         ## 进入容器 shell
	$(COMPOSE) exec app sh

tunnel:        ## 启动容器版 Cloudflare Tunnel（需先在 .env.docker 填 token）
	$(COMPOSE) --profile tunnel up -d
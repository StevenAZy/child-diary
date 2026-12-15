# Child Diary Docker 运维命令
# 用 --env-file .env.docker 避免 compose 解析应用 .env 中密码哈希的 $ 符号
COMPOSE = docker compose --env-file .env.docker
# 联调环境：独立项目名/容器名，测试站点端口 5001，与生产并行互不影响
TEST_COMPOSE = docker compose -p child-diary-test --env-file .env.docker -f docker-compose.yml -f docker-compose.test.yml

.PHONY: up down restart logs ps build rebuild backup shell tunnel nas-up nas-down nas-logs nas-ref test nas-test-up nas-test-down nas-test-logs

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

nas-up:        ## 启用 NAS 同步 worker
	$(COMPOSE) --profile nas up -d nas-sync

nas-down:      ## 停用 NAS worker（主站不受影响，即回滚开关）
	$(COMPOSE) --profile nas stop nas-sync

nas-logs:      ## NAS worker 日志
	$(COMPOSE) logs -f --tail=100 nas-sync

nas-ref:       ## 添加基准照：make nas-ref PHOTO=path/to/face.jpg
	$(COMPOSE) --profile nas run --rm nas-sync python nas_sync.py --add-ref $(PHOTO)

test:          ## 单元测试
	venv/bin/pytest test_app.py test_backup.py test_nas_sync.py -v

nas-test-up:   ## 启动联调环境（端口 5001，不影响生产 5000）
	$(TEST_COMPOSE) --profile nas up -d --build

nas-test-down: ## 停止并移除联调环境（生产不受影响）
	$(TEST_COMPOSE) --profile nas down

nas-test-logs: ## 联调 worker 日志
	$(TEST_COMPOSE) logs -f --tail=100 nas-sync
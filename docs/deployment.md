# FormuNex 部署指南

一页生产部署说明。开发环境搭建见 `docs/QUICKSTART.md`。

## 环境要求

- Docker Engine 24+ / Compose v2（生产推荐；本沙箱内核限制容器无法启动，仅做配置校验）
  - 使用 Docker Desktop 需遵守 Docker Desktop 许可条款，详见 Docker 官网法律条款页（docker.com/legal）。
- 或：Python 3.11+、Node 20+、Redis 7（裸机部署）
- 磁盘：`./data` 卷至少 20 GB（SQLite + ColBERT 索引 + 备份）

## 配置

1. 复制环境变量模板并填写：
   ```bash
   cp .env.example .env   # 若无模板，直接新建 .env
   ```
2. 必需项（缺失则后端启动直接 fail-fast，见 `backend/app/startup_checks.py`）：
   - `FORMUNEX_API_TOKEN` —— 生产 bearer 令牌（`docker-compose.prod.yml` 强制开启鉴权）
   - `FORMUNEX_API_AUTH_ENABLED=true` 与 `FORMUNEX_ENVIRONMENT=production` —— 生产必查项（阶段 0 / SR-013：代码默认鉴权已改为 fail-closed，未设置即开启；但生产部署仍须显式核对这两项，缺一不可——只设其一、或误用开发 compose 上生产，都是部署事故）
   - `FORMUNEX_DB_URL` —— 默认 `sqlite:///./data/formunex.db`；多 worker 生产改 `postgresql://…`
3. 可选项：LLM vendor key 缺失时自动降级为离线实现，不阻塞启动。
4. 出站代理（阶段 5 / SR-082）：文献 / 全文抓取走 SSRF 安全客户端，直接连接时只连解析后全为公网地址的 host；一旦环境设置了 `HTTPS_PROXY`（或 `HTTP_PROXY`），请求会经代理发出，解析与判定由代理负责。为此代理模式下代码再做一道白名单校验：`FORMUNEX_EGRESS_PROXY_ALLOWED_HOSTS`（JSON 列表，如 `'["www.ebi.ac.uk"]'`）列出允许经代理抓取的 host，未列出的 host 直接拒绝；**该列表为空时所有经代理的抓取都会被拒绝**——在代理后方部署时必须按实际抓取源填写，否则文献 / 全文抓取会失败。只设代理、不配白名单不是“放行”，是 fail-closed。
4. 文档字体：受控文档（SDS / TDS / COA / 标签）的 PDF 必须嵌入中文字体，否则审核被拒。后端镜像已内置文泉驿微米黑（TrueType，Apache-2.0 / GPLv3 双许可）并设置 `FORMUNEX_PLM_DOC_FONT_PATH`；如需换用企业字体，挂载 TrueType（`.ttf` / TrueType `.ttc`）文件并改此变量即可（CFF 字体如 Noto CJK `.otc` 无法嵌入）。

## 启动

```bash
# 开发（docker-compose.yml 显式设置 FORMUNEX_API_AUTH_ENABLED=false，启动时会打 SECURITY 警告；裸机直接跑 uvicorn 时代码默认鉴权开启，需显式关闭或登录）
docker compose up -d

# 生产（鉴权强制开、environment=production、前端仅绑 127.0.0.1）
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d
```

健康检查：`GET http://localhost:8000/health`（compose healthcheck 已配）。

对外提供 HTTPS 时，在应用之外加反向代理，由反代层终止 TLS（应用内不做 TLS 终止；不要直接把 5173 暴露到公网）。
示例配置与步骤见 `deploy/reverse-proxy/README.md`（含 Let's Encrypt 取证、自签证书仅供内网测试）。

## 端口与凭据

- **前端（5173）与后端（8000）默认只发布在 `127.0.0.1`**：基础 compose 鉴权默认关，nginx 又把 `/api/` 全量反代到后端，全网卡发布等于把未鉴权的设置/入库/依赖安装端点交给整个局域网。本机 `http://localhost:5173` 不受影响。确需局域网访问，先设 `FORMUNEX_API_AUTH_ENABLED=true` 并配置 `FORMUNEX_API_TOKEN`，再设 `FORMUNEX_FRONTEND_BIND=0.0.0.0`（host 网络 overlay 同理：nginx 与 uvicorn 均绑 loopback，放宽前先开鉴权）。
- **Redis（6379）与 Neo4j（7474 / 7687）只发布在 `127.0.0.1`**：宿主机上的脚本照常可用，网络上的其他机器不能直连
  （Redis 没有密码，Neo4j 的默认密码在仓库里是公开的）。确需远程访问，请自行在防火墙 / 隧道后显式发布。
- **Neo4j 密码走 `.env`**：在**第一次**启动 `kg` 之前设置 `FORMUNEX_NEO4J_PASSWORD`。Neo4j 只在初始化 `data/neo4j` 时读取它，
  之后改变量不会改库里的密码——已有安装需先在库里改密码（`cypher-shell` → `ALTER CURRENT USER SET PASSWORD FROM '旧' TO '新'`），
  再设置变量。未设置时沿用旧默认值，保证已初始化的安装不会因升级而连不上；`FORMUNEX_ENVIRONMENT=production` 且启用了
  Neo4j 时，后端启动会为默认密码打一条警告。

## 运维诊断接口（只有 API，没有界面）

这些接口是给运维看的，刻意不做界面。`python scripts/ops_check.py` 一次读完并打印一页（`--strict` 有发现时退出码为 2，可进 cron / 监控）：

| 接口 | 看什么 |
|---|---|
| `GET /api/ops/kb-health` | 知识库：解析器分布、向量覆盖率、空文档率（索引不可用时 `available=false`） |
| `GET /api/ops/evidence-stats` | 证据压缩（第二层 LLM）触发率与节省的 token；进程内计数，重启清零 |
| `GET /api/ops/recommend-stats?days=N` | 推荐被采纳 / 被实验验证的比例（需要 `recommend_outcomes` 表） |
| `GET /api/kb/relevance-shadow/stats` | 主题相关性"影子模式"的拒绝率与重叠度——决定何时把 `kb_relevance_shadow` 切到强制 |

## 可选：主题雷达

`formunex.topic_sweep` 周期性检索某个主题，按主题筛选后把相关文献在后台回填知识库。

- 手动触发一次：`POST /api/search/topic-sweep`（`{"query": "...", "project_id": "..."}`，返回 202 任务句柄，
  `GET /api/tasks/{id}` 看 `found` 与 `ingest_task_id`）。
- 周期触发：在 `.env` 设置 `FORMUNEX_TOPIC_RADAR_ENABLED=true` 与 `FORMUNEX_TOPIC_RADAR_TOPICS`（JSON 数组，
  每项 `query` / `project_id` / `cron`（分 时 日 月 周，默认每周一 01:00）/ `total_limit` / `source_types`），
  然后起一个 beat 进程：`docker compose --profile radar up -d`。**每个部署只起一个 beat**，否则每次扫描会触发两遍。
  非法的条目会被跳过并写一条警告，不会让 worker 起不来。

## 备份与恢复

```bash
# 一键备份（SQLite 在线快照，可在服务运行时执行）
bash scripts/backup_db.sh                       # -> ./data/backups/formunex-<时间戳>.db

# 恢复（先停服务；自动校验备份完整性，并先把当前库另存为 pre-restore-*）
docker compose stop backend worker
bash scripts/restore_db.sh ./data/backups/formunex-<时间戳>.db
docker compose start backend worker
```

建议用 cron 每天凌晨备份一次；备份目录在 `./data/backups`，随数据卷一起持久化。

## 常见故障

| 现象 | 排查 |
|------|------|
| 后端启动即退出，日志 `Startup configuration check failed` | 按错误信息补 `.env` 缺失项（token / DB URL） |
| 日志 `SQLite ... production ... postgresql` 警告 | 单机可忽略；多 worker 生产必须切 Postgres（SQLite 写锁） |
| 日志 `SQLite ... write lock is disabled ...` 警告 | 未配 `FORMUNEX_REDIS_URL`，跨进程写锁已关闭：单进程可忽略；uvicorn + celery 共写或多 worker 请配 Redis 或切 Postgres |
| 前端 502 / 空白 | 先看 `backend` healthcheck 是否 healthy，再看 `docker compose logs backend` |
| 401 UNAUTHORIZED（ELN 相关） | ELN 连接器凭据（eLabFTW API key）缺失或错误，值放 `.env` |
| 文档审核提示“PDF 未嵌入中文字体” | 后端未找到可嵌入的 TrueType 中文字体：确认用的是当前镜像，或 `FORMUNEX_PLM_DOC_FONT_PATH` 指向的文件存在且为 TrueType |
| 磁盘满（Errno 28） | 清理 `./data/backups` 旧备份；检查 pytest 临时目录 |

## 回滚

代码回滚：`git checkout <上一个 tag/commit>` 后重建镜像。
数据恢复：用 `scripts/restore_db.sh` 恢复最近一次备份。

## 法规库月度更新（P1-1 更新包流程）

静态法规库不再靠改代码更新。每月一次（人工执行，不是自动任务——
更新必须经 EHS 审批才生效）：

1. **抓取/建包**：EHS 专员用管理端点建包——EPA CTX 按 CAS 抓取物质
    enrichment（`POST /api/plm/regulatory/updates/ctx-fetch`，需
   `FORMUNEX_EPA_CTX_API_KEY`；沙箱网络不通，生产网络执行；CTX 搜索端点
   只返回 DTXSID/首选名/SMILES，不含分子式与别名，建包内容以此为准），或把
   ECHA 当期 ATP 表转成 JSON 后建包（`POST /api/plm/regulatory/updates/clp-stage`；
   ECHA 只发 XLS、无公开批量 API，ATP 文件由 EHS 从 ECHA 官网下载转换）。
   建包只写草稿文件，不动线上数据。
2. **审批**：EHS 专员检查包内容后批准（`POST /api/plm/regulatory/updates/{id}/approve`，
   需 `regulatory.review` 权限）。批准时包文件提升进线上资源目录
   （旧文件归档进包目录 `archive/`），并种子出一个新的 **approved** 版本；
   草稿版本对门禁不可见，批准前存量文档不受影响。
3. **生效与门禁**：新版本生效后，引用旧版本的 SDS/标签在发布门禁
   被判“法规数据已更新”，须重分类后重新发布（fail-closed）。
4. **回退**：某版本有问题时用 `POST /api/plm/regulatory/releases/{id}/rollback`
   恢复归档文件并重种子，生成一个新的回退版本（可追溯，不是静默改写）。
   线上文件在批准后被手动改过时拒绝自动回退，需人工处理。
5. **版本展示**：SDS §16 同时印规则集版本与法规数据版本
   （`data_release`，含各来源文件的 version/last_updated），两者并列不混用。

前提：批准步骤要写线上资源目录（默认 `backend/app/resources/regulatory`），
生产部署须保证该目录可写，否则批准会失败并自动还原文件。

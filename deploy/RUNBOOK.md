# RUNBOOK（第 1–6 节：公网接入）

> **所有 `docker compose` 命令都必须带 `-f deploy/docker-compose.yml --project-directory .` 这两个参数**——
> 仓库根没有 compose 文件；不带会报 `no configuration file provided`，或把 `./data ./config ./cf`
> 按 `deploy/` 解析成 `deploy/data` 等错误路径。下文统一简写为 `DC`：
>
> ```bash
> DC="docker compose -f deploy/docker-compose.yml --project-directory ."
> ```

域名：下文 `<域名>` 换成你自己的域名（例 `example.com`）。三处必须一起改，别只改一处：

| 位置 | 键 |
|---|---|
| `config/notify.yaml` | `public_host`、`ntfy_url`、`topic` |
| `deploy/ntfy/server.yml` | `base-url` |
| `cf/config.yml` | 两个 `hostname` |

**验证顺序**：第 1–5 节是配置，第 6 节才 build/启动。第 2–4 节的公网检查**留到第 6 节统一做**——
在隧道跑起来之前访问公网域名只会得到 Cloudflare 1033/530，那不是配置错误。

---

## 1. 同步仓库与 env 文件

在 VM（`<你的服务器>`）上：

```bash
mkdir -p ~/stock-screener && cd ~/stock-screener      # 仓库根
mkdir -p ~/.config/stock-screener && chmod 700 ~/.config/stock-screener
mkdir -p ntfy/cache ntfy/auth data/logs cf
```

### 三份 env 文件

**compose 解析项目时就会检查 `env_file` 是否存在**——哪怕只 `up -d ntfy`。
所以第 1 节先把三个文件建出来（值可后填），否则第 4 节第一条命令就会以
`env file .../llm.env not found` 失败，且报错指向 api 而不是 ntfy。

```bash
mkdir -p ~/.config/stock-screener/state
touch ~/.config/stock-screener/{llm,notify,web}.env \
      ~/.config/stock-screener/state/westock.env \
      ~/.config/stock-screener/wb_client.json \
      ~/.config/stock-screener/wb_session.json
chmod 600 ~/.config/stock-screener/*.env \
          ~/.config/stock-screener/*.json \
          ~/.config/stock-screener/state/*.env
```

**`wb_client.json` / `wb_session.json` 必须存在**：compose 单文件 bind mount
在这两个路径上，文件不存在时 docker 会在**宿主机**建一个同名空目录顶替，
容器内读它直接 `EISDIR`。这个目录通常归 root，补建前要先 `sudo rm -rf`。

**`westock.env` 必须放在 `state/` 子目录**：compose 只把 `state/` 挂到容器内
`/state`，而 `jobs/main.py` 从 `/state/westock.env` 读取。放在
`~/.config/stock-screener/` 根目录容器是读不到的。

| 文件 | 键 | 何时填 |
|---|---|---|
| `llm.env` | `DEEPSEEK_API_KEY` | 现在填 |
| `notify.env` | `NTFY_TOKEN` | **只有这一个**；第 4 节生成后填 |
| `state/westock.env` | `WESTOCK_MCP_URL`、`WESTOCK_ACCESS_TOKEN` | 现在填 |

`public_host` / `ntfy_url` / `topic` 是**非密钥配置，唯一来源是 `config/notify.yaml`**，不要往 env 里再复制一份。

验证：

```bash
ls -l ~/.config/stock-screener/*.env     # 期望：三个文件都是 -rw-------（600）
ls -d ntfy/cache ntfy/auth data/logs cf  # 期望：四个目录都存在
```

---

## 2. cloudflared 授权与 DNS

**这一步在你自己的电脑上做，不是在 VM 上**（VM 按项目约束只跑 Docker，没有 cloudflared 二进制）。

```bash
# 你自己的电脑
cloudflared tunnel login                     # 浏览器里选域名并授权
cloudflared tunnel create stock-screener     # 记下 TUNNEL-UUID
cloudflared tunnel route dns stock-screener stock.<域名>
cloudflared tunnel route dns stock-screener ntfy.<域名>
```

把凭据 JSON 拷到 VM 的 `~/stock-screener/cf/<TUNNEL-UUID>.json`，然后：

```bash
cd ~/stock-screener
cp deploy/cf/config.yml.example cf/config.yml
# 编辑 cf/config.yml：替换 <TUNNEL-UUID> 与两个 hostname；
# 最后一条 `- service: http_status:404` 是兜底，不要删。
```

验证（在**你自己的电脑**上）：

```bash
cloudflared tunnel list       # 期望：stock-screener 一行为 RUNNING（该列叫 CONNECTIONS，值为节点数）
```

VM 侧要到第 6 节 `up` 之后再验：`$DC ps cloudflared` 显示 running，`$DC logs cloudflared` 无反复重连。

---

## 3. 网页访问保护

**当前采用应用内置口令（HTTP Basic），不依赖 Cloudflare Access。**

理由：Access 需要建 API Token 或手工点面板，且**会拦住手机 ntfy App**
（App 走 `https://ntfy.<域名>`，无法完成浏览器登录）。内置口令零外部依赖、
手机浏览器原生记住，够一个人用。

- 口令来自 VM 上 `~/.config/stock-screener/web.env`（`SS_WEB_USER` / `SS_WEB_PASS`，mode 600，不进 Git）
- `deploy/docker-compose.yml` 只把它挂给 **api** 服务（agent/jobs 不对外）
- **`/healthz` 与 `/auth` 免鉴权**：healthcheck 不带凭据，挡了会被判 unhealthy 并无限重启
- 未配 `SS_WEB_PASS` 时保持开放（本机开发 / 纯内网），不会把自己锁在门外
- **推送链接免密**：通知里的每个链接都带签名票据 `?t=..&exp=..`，点开即进，
  不再弹原生登录框；首次进入后拿 `HttpOnly` 会话 Cookie，之后刷新也不再问。
  裸敲域名（无票据无 Cookie）仍然要口令。
  票据有效期 30 天（`SS_SESSION_DAYS` 可改，**同时作用于 Cookie 与推送链接**）。
  **本地 http 调试时 Secure Cookie 不会持久化**：浏览器与 httpx 都不回传，
  每次请求仍要 Basic。这是 `Secure` 属性的应有行为，别为了本地方便去掉它。**要让所有在飞链接立刻失效**：
  删掉 `sqlite3 data/market.db "DELETE FROM app_secret WHERE name='hmac_key'"`
  再重启 **api / jobs / agent 三个服务**（`docker compose restart api jobs agent`）。

  **只重启 api 是不够的**：`Dispatcher` 在构造时就把密钥缓存进实例，而 jobs 与
  agent 各自长期持有一个 `Dispatcher`（`jobs/main.py`、`agent/main.py`）。只重启 api
  的话，api 用新密钥验签，而 jobs/agent 仍用**旧密钥**渲染新通知——那些通知点开
  一律验签失败，直到签名方重新加载密钥。
  访问日志里的 `t`/`exp` 会自动打码成 `***`，不会把凭据写进 `docker logs`。
- 口令比较用 `hmac.compare_digest`（常量时间），避免前缀时序泄露

验证（三条都要对）：

```bash
curl -s -o /dev/null -w "%{http_code}\n" https://stock.<域名>/api/status          # 401
curl -s -o /dev/null -w "%{http_code}\n" -u user:pass https://stock.<域名>/api/status  # 200
curl -s -o /dev/null -w "%{http_code}\n" https://stock.<域名>/healthz             # 200
```

### 附：如果以后确实要上 Cloudflare Access

Zero Trust → Access → Applications 新建 **Self-hosted** 应用：

- 域名：`stock.<域名>`
- Policy：`Allow`，Include → Emails → 你的邮箱
- **Session Duration = 1 个月**（默认 24 小时）
- 认证方式选 **One-time PIN**
- 再加一条 **Bypass** 策略，路径 **`/api/hook/*`**
  （通知按钮是 ntfy App 直接 POST，不带浏览器会话；`/api/hook/*` 下每条 URL 都带 HMAC `?t=`，
  且只放「一条 URL 一个动作」的接口）

**ntfy 子域名不套 Access**：它有自己的 auth（deny-all + token）。

### `/auth` 的访问控制（Task 24 落地，规则先定死）

- **生产只允许「一次性随机 token + TTL ≤ 5 分钟」**：登录/扫码链接由 VM 内命令生成，用后即焚。
- VM 上通过 SSH 隧道做本机调试：`ssh -L 5000:127.0.0.1:5000 <vm>`，然后访问 `http://127.0.0.1:5000/auth`。
- **坑**：经 cloudflared 隧道进来的请求，`request.client.host` 是**隧道容器 IP**，不是 `127.0.0.1`——
  所以「127.0.0.1 白名单」在生产会静默失效，**绝不能依赖它**，生产必须走一次性 token。

验证：留到第 6 节（浏览器访问 `https://stock.<域名>/healthz`，**应当直接返回 JSON**）。

**注意**：当前默认方案是应用内置 Basic，`/healthz` 在免鉴权清单里，浏览器不会弹任何
登录框；出现 Access 邮箱验证只在你**额外启用**了第 3 节末尾那个可选方案时才成立。

---

## 4. ntfy 用户与 token

```bash
cd ~/stock-screener
$DC up -d ntfy
$DC exec ntfy ntfy user add --role=admin <你的用户名>
# deny-all 下默认 role 没有主题权限，带 token 也会 403 —— --role=admin 不能省
$DC exec ntfy ntfy token add --label stock-screener <你的用户名>    # 输出 tk_xxx
```

把 `tk_xxx` 填进 `~/.config/stock-screener/notify.env` 的 `NTFY_TOKEN=`，并**在本机 shell 里导出**，
后面的验证与 `soak.sh` 都读这个变量：

```bash
chmod 600 ~/.config/stock-screener/notify.env
export NTFY_TOKEN=tk_xxx          # 每条新 shell 都要重新 export（或写进 ~/.bashrc）
$DC restart ntfy
```

验证（容器内本地检查，不经过公网）：

```bash
$DC exec ntfy ntfy user list      # 期望：<你的用户名> 一行，role=admin
$DC ps ntfy                       # 期望：running
```

公网的 200/403/health 检查留到第 6 节。

---

## 5. 手机 App 与 MIUI

- 安装 **ntfy** 安卓 App（**≥ 1.25.1**）
- 订阅 `https://ntfy.<域名>` 的 `<topic>`，填 token
- MIUI 五项设置（缺一项都会在锁屏后收不到）：
  1. 忽略电池优化
  2. 允许自启动
  3. 后台无限制
  4. 省电策略 → 无限制
  5. 最近任务里加锁

验证：留到第 6 节的「Wi-Fi 与 4G 各收一条」。

---

## 6. 启动与验证

```bash
cd ~/stock-screener
$DC build            # 首次必须显式 build：prod 镜像与 web/dist 都在这一步生成
$DC up -d
$DC ps               # 期望：api healthy；ntfy / cloudflared running（本任务未给它们配 healthcheck）
```

### 公网入口

```bash
curl -s https://ntfy.<域名>/v1/health        # 期望：{"healthy":true}
```

```bash
# 不带 token 发布 → 403
curl -s -o /dev/null -w '%{http_code}\n' -d hi https://ntfy.<域名>/<topic>
# 带 token 发布 → 200（NTFY_TOKEN 必须已 export，见第 4 节）
curl -s -o /dev/null -w '%{http_code}\n' -H "Authorization: Bearer $NTFY_TOKEN" -d hi https://ntfy.<域名>/<topic>
```

```bash
# WebSocket 订阅 → 101（必须带升级头，否则 ntfy 回 400 "client not using the websocket protocol"）
curl -si -N --http1.1 \
  -H "Connection: Upgrade" -H "Upgrade: websocket" \
  -H "Sec-WebSocket-Version: 13" -H "Sec-WebSocket-Key: $(openssl rand -base64 16)" \
  -H "Authorization: Bearer $NTFY_TOKEN" \
  "https://ntfy.<域名>/<topic>/ws" | head -1
# 期望：HTTP/1.1 101 Switching Protocols
```

`https://stock.<域名>/healthz`：**默认方案下直接 curl 就行**——它在免鉴权清单里，
不弹口令、也不要 Access。期望 200、正文 `{"ok":true,"version":"x.y.z"}`。
（**带 `version`**：这是确认「线上跑的是哪一版」的唯一权威出口。）

```bash
curl -s https://stock.<域名>/healthz    # {"ok":true,"version":"x.y.z"}
```

**只有在你额外启用了 Cloudflare Access 那个可选方案时**，才需要走浏览器登录或：

```bash
cloudflared access curl https://stock.<域名>/healthz    # Access 登录后输出同样内容
```

### 跨容器连通性

容器内 healthcheck 打的是 `127.0.0.1`，uvicorn 若没绑 `0.0.0.0` 它照样绿而公网全断。
从同一 compose 网络发起一次真实请求：

```bash
docker run --rm --network stock-screener_default python:3.12-slim \
  python -c "import urllib.request; print(urllib.request.urlopen('http://api:5000/healthz', timeout=3).status)"
# 期望：200
```

（`stock-screener_default` 是 compose 项目 `stock-screener` 的默认网络名。
cloudflared 镜像里没有 python，不要用 `exec cloudflared python`。）

### 手机

Wi-Fi 与 4G 下各发一条测试推送，手机都收到。

### 开始 3 天挂机

```bash
cd ~/stock-screener
NTFY_URL=https://ntfy.<域名> NTFY_TOKEN=$NTFY_TOKEN TOPIC=<topic> ./scripts/accept/soak.sh
```

**期望**：3 天后 App 里 **71/71** 条；这期间你随手记下的几次「手机响了」与消息时间相差 **< 1 分钟**。

---

## 7. 回填（D18：与 jobs 互斥）

> **硬性条款：执行 `backfill` 前必须 `docker compose stop jobs`，完成后 `start`。**
> backfill 与 jobs 共用同一上游限速出口（§6.1.2.2 的预算表按单进程算），
> 同时跑会把预算翻倍、触发上游风控，403 后反而更慢。

```bash
# **不要 `export UID GID`**：bash 里 UID 是只读变量，`export UID` 直接报
# `UID: readonly variable`。它们本来就已在环境里，compose 能读到；
# 要显式传就在命令行给：`make backfill UID=$(id -u) GID=$(id -g)`
cd ~/stock-screener

# 1) 停 jobs（不只是停调度——快照三循环也在 jobs 里）
docker compose -f deploy/docker-compose.yml --project-directory . stop jobs

# 2) 小批量先验证数据源与落库
docker compose -f deploy/docker-compose.yml --project-directory . --profile tools \
  run --rm backfill python -m jobs.backfill --limit 300
# 验证：docker compose -f deploy/docker-compose.yml --project-directory . exec jobs python - <<'PY'
#   import sqlite3; c=sqlite3.connect('/app/data/market.db')
#   print(c.execute("select count(*) from daily_bars").fetchone()[0], "bars")
# PY
# 期望：> 0 且 fetch_log 里 backfill 行 status=ok

# 3) 全量回填（约 40–60 分钟）
docker compose -f deploy/docker-compose.yml --project-directory . --profile tools \
  run --rm backfill python -m jobs.backfill

# 4) 恢复 jobs
docker compose -f deploy/docker-compose.yml --project-directory . start jobs
```

## 7.5 从备份恢复数据库

备份由 `cleanup` 之后的 `backup` 任务每天 23:30 写 `data/backups/market-YYYYMMDD.db`
（`sqlite3.backup` 在线快照 + `integrity_check`，保留 `jobs.backup.BACKUP_KEEP = 5` 份——覆盖一周业务日；98G 盘上每份 1.3G，从 7 份降到 5 份省下 2.5G）。

**恢复是唯一必须停服务的数据操作**——SQLite 文件被换成旧版时，若 jobs/api 还开着，
它们要么继续写旧句柄（改动丢失），要么在 WAL 上读到混搭状态。

```bash
cd ~/stock-screener

# 1) 先看清楚要恢复到哪一天（没有这一步就别动手）
ls -la data/backups/

# 2) 停全部写者：jobs/api/agent 都会写 market.db
docker compose -f deploy/docker-compose.yml --project-directory . stop jobs api agent

# 3) 把当前库挪开留证据（**不要直接覆盖**：覆盖后无法回答"坏成什么样"）
mv data/market.db data/market.db.broken-$(date +%Y%m%d%H%M)
rm -f data/market.db-wal data/market.db-shm      # 留着会让 SQLite 把旧 WAL 重放到新库上

# 4) 拷回备份
cp data/backups/market-YYYYMMDD.db data/market.db

# 5) 恢复前先验一次（不验就起服务，等于把事故变成两次）
docker run --rm -v "$PWD/data:/d" python:3.12-slim-bookworm \
  python -c "import sqlite3; c=sqlite3.connect('/d/market.db'); print(c.execute('PRAGMA quick_check').fetchone()[0]); print('bars', c.execute('select count(*) from daily_bars').fetchone()[0])"
# 期望：ok 且 bars > 0
#
# **用 quick_check，别用 integrity_check**（2026-11-28 实测）：1.3 GB 库在
# 512 MB 内存上限的 api 容器里跑 integrity_check **跑不完**（试了 4 分钟仍无输出、
# 进程堆叠），换宿主机后 quick_check 只需 **2.8 秒**。备份创建时已经跑过完整
# integrity_check，恢复前要确认的是「文件能开、数据在」，quick_check 够用。
# 也**不要 `docker exec` 进 api 容器**做这件事——那是 512m 内存的容器。

# 6) 起服务
docker compose -f deploy/docker-compose.yml --project-directory . start jobs api agent

# 7) 验证真的回来了
curl -s https://stock.example.com/healthz          # version 正确
docker logs --tail 30 stock-screener-jobs-1       # 无 traceback、心跳恢复
```

**三个坑**：

1. **必须删 `market.db-wal` 和 `-shm`**。只换主库不删 WAL，SQLite 会把旧 WAL 重放到
   新库上，等于把"恢复"变成了"恢复 + 未知增量"，且 `integrity_check` 仍可能报 ok。
2. **备份是"那一天 23:30 的库"**，不是"每一天的库"。恢复到 N 天前意味着丢掉 N 天
   的 bar/事件/信号——恢复后要跑一次 `eod` 补当天，必要时用 §7 的回填补缺口。
3. **别用 `docker compose down -v` 图省事**：`data/` 是 bind mount，`down -v` 删的是
   命名卷，对 bind mount 无影响，但会顺带停掉 ntfy/cloudflared，恢复面变大。

### 7.5.1 恢复演练（已做，结果为「可恢复」）

2026-11-28 在 81.4 上按只读方式演练过一整套（拷备份到 `/tmp` 临时目录、验
`quick_check`、查关键表，**全程不碰生产库**）：

```
[1] 拷贝 1311 MB 用时 9.6s
[2] quick_check = ok（2.8s）
[3] daily_bars      (8226203, 20261127)
[3] daily_bars_adj  (8226203,)
[3] push_log        (541,)
[3] event_log       (5941,)
[3] signals         (230,)
[4] 结论：**备份可恢复**
```

结论：备份文件本身完好，恢复路径通。**建议每次改完备份逻辑后重跑一次**，
因为「备份生成成功」和「备份能恢复」是两件事。

## 7.6 LLM 冗余（当前**单端点**，故障转移不会生效）

站点现在只配了 1 个端点，`llm.fallbacks` 为空。这意味着：

- 供应商侧一旦出问题（密钥权限被收、限流、宕机），**agent 整段静默，没有替代路径**；
- 代码里的故障转移、熔断、`llm_failover` 告警这套机制**不会执行**——不是坏了，是没有对象；
- 启动日志会打一行 `LLM 只有 1 个端点（无 llm.fallbacks）…`，看到它就是当前状态。

**2026-11-27 的实例**：唯一供应商 `403 权限丢失`，agent 从 09:15 静默到 10:53，
四小时里所有行情都没说。当天 `llm_down` P0 告警正常发出，但发告警不能替代备用渠道。

要开冗余，在 `config/llm.yaml` 加（**该文件是站点保留文件，部署不会覆盖**）：

```yaml
llm:
  base_url: https://主渠道/v1
  model: 主模型
  api_key_env: LLM_API_KEY
  fallbacks:
    - base_url: https://备用渠道/v1
      model: 备用模型
      api_key_env: LLM_FALLBACK_KEY     # 在 ~/.config/stock-screener/llm.env 里放这个键
```

配好后：启动日志不再告警、`LlmClient.endpoints` 变 2、主渠道失败自动切换并写
`job_state: llm_failover.last` + 推一条 P1「LLM 已切换备用端点」。

> **v0.2.164 之前，这一段是彻头彻尾的谎话**：`core/config.py::_freeze()` 把 YAML 的
> `list` 递归变成 **tuple**，而客户端判定写的是 `isinstance(raw, list)` —— 生产拿到
> tuple 直接 `return`，`fallbacks` **配了也永远不生效**，启动日志还会告诉你「无
> `llm.fallbacks`」，把已经配好的运维引向错误结论。单测用普通 list 假配置，全绿。
> 现在收 `(list, tuple)`，并有一条走**真实 `load_config`**（经 `_freeze`）的回归用例。

### 7.6.1 启动日志里这几行要会读

这三个告警都只在**启动**打一次，出现即代表对应能力不可用，不是噪音：

| 日志片段 | 含义 | 怎么办 |
|---|---|---|
| `LLM 只有 1 个端点` | 没配 `llm.fallbacks`，供应商故障即全静默 | 按 §7.6 加备用端点 |
| `LLM 配置：llm.base_url 仍是占位值` | 跑的是 `api.example.com` 这种保留域名 | 改 `config/llm.yaml` 或设 `LLM_BASE_URL` |
| `LLM 配置：llm.api_key_env 指向 …` | 变量名对，但环境里没有值 | 查 `deploy/web.env` 与 compose 的 `environment` |
| `交易日历：…` | 内置节假日表覆盖到 **2027-10-07**，临近或已超出 | 按新年度国办发明电补 `core/clock.py::builtin_holidays` |

> **交易日历过期不报错、只静默跑错**：`is_trading_day()` 的判据是「周一至周五
> 且不在 `builtin_holidays` 里」。表过期后，元旦/春节这些**落在工作日的假**会被
> 当成正常交易日——开盘扫描、EOD、agent 回合照跑，推出来的是空转，日志里
> 一个字都不提。所以加了这条启动提醒，2027-07-01 起开始喊。

## 8. 上线（首次与日常）

```bash
cd ~/stock-screener
# 首次 up 前先建宿主机目录并改属主（user: ${UID} 下容器对 bind mount 没有写权限）：
mkdir -p ntfy/cache ntfy/auth data/logs && chown -R $UID:$GID ntfy data
chmod 700 ~/.config/stock-screener && chown -R $UID:$GID ~/.config/stock-screener

# 构建镜像（前端产物在这一步生成；不先 build，up 会找不到镜像）
docker compose -f deploy/docker-compose.yml --project-directory . build

# 起常驻服务（backfill 在 tools profile 里，不会跟 up 启动）
docker compose -f deploy/docker-compose.yml --project-directory . up -d

# 核对 user 解析值（UID 没导出时会静默变 1000）
docker compose -f deploy/docker-compose.yml --project-directory . config | grep 'user:'
# 验证：docker compose … ps → 5 个常驻服务 Up（jobs 可能 starting，等 start_period）
# 验证：curl -s http://127.0.0.1:5000/healthz 不通是正常的（无 ports），用下面这条：
docker compose -f deploy/docker-compose.yml --project-directory . exec api \
  python -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:5000/healthz').status)"
# 期望：200

# down 之后宿主机零残留（数据都在 ./data ./ntfy，密钥都在 ~/.config）
docker compose -f deploy/docker-compose.yml --project-directory . down
```

## 9. 清理、备份、升级与回滚

### 9.1 自动备份（每日 23:30）

`jobs` 在容器内用 `sqlite3.Connection.backup()` 备份（`python:3.12-slim` **没有 sqlite3 CLI**；
WAL 模式下也不能用 `cp` 热拷——未 checkpoint 的数据在 `-wal` 里）。写完
`integrity_check == ok` 才原子改名，保留最近 `jobs.backup.BACKUP_KEEP = 5` 份；失败发 P0 `backup` 告警。

```bash
ls data/backups/          # 期望：market-YYYYMMDD.db，≤ 5 份
```

> 备份落在同一块盘上挡不住磁盘故障。**必须配异地副本**，见 §9.1.1。

### 9.1.1 异地副本（`scripts/backup_offsite.py`）

单盘机器上的 `data/backups/` 和生产库同生共死，所以另有一份推到别处。脚本跑在
**宿主机**上（容器里既没有 rsync/ssh，也不该有宿主机的私钥），只推最新一份，
推完校验 sha256，再按份数轮转。

**目标怎么选**：另一台能 ssh 的机器（`user@host:/绝对路径`），或挂载到本机的
另一块盘/U 盘（`/mnt/...` 绝对路径）。不要指向本机同一块盘上的目录——那不叫异地。

```bash
# 1) 先 dry-run，看它准备推什么、删什么
ssh qdm@<目标机> 'mkdir -p /srv/stock-backups'         # 首次
SS_OFFSITE_DEST=qdm@<目标机>:/srv/stock-backups \
    python3 scripts/backup_offsite.py --data-dir data --keep 7 --dry-run

# 2) 真跑一次
SS_OFFSITE_DEST=qdm@<目标机>:/srv/stock-backups SS_OFFSITE_KEEP=7 \
    python3 scripts/backup_offsite.py --data-dir data
# 期望：已推送 market-YYYYMMDD.db → ...；第二次跑显示「已经是最新（sha256 一致）」
```

**定时**（沿用本机既有 cron 惯例；装在哪台由目标决定，建议在生产机上）：

```cron
# 每日 04:17，避开 23:30 的备份与 03:xx 其它项目的任务
17 4 * * * cd /home/qdm/stock-screener && flock -n /tmp/ss-offsite.lock \
    env SS_OFFSITE_DEST=qdm@<目标机>:/srv/stock-backups SS_OFFSITE_KEEP=7 \
    python3 scripts/backup_offsite.py --data-dir data >> data/backups/offsite.log 2>&1
```

要点与边界：

- **没配 `--dest` / `SS_OFFSITE_DEST` 时退出 3**，不会静默成功——"装了定时任务却忘了配目标"
  必须在日志里一眼看见。
- 最新备份超过 48 小时会在 stderr 告警：`SS_BACKUP_ENABLED` 没开时，**推上去的一直是旧的那份**。
- 传输先写 `.<名字>.offsite-tmp`，sha256 对上才改成正式名；校验不过就删掉远端那份并退出 2，
  半截文件永远不会以正式名存在。
- 清理**只删**目标目录下整名匹配 `market-YYYYMMDD.db`、超出 `--keep` 的普通文件；
  `-shm`/`-wal`/`.pre-upgrade`/别人的文件一概不动。`--dry-run` 会先列出要删的。
- 恢复：从目标机把 `market-YYYYMMDD.db` 取回 `data/backups/`，按 §7.5 走。

**当前状态（2026-12-11）**：脚本已就绪，但**还没有配置目标**（本机没有第二块盘、
也没有可用的对象存储凭据）。配好目标并跑通一次之后，再按上面的 cron 装上。

### 9.2.1 不可逆迁移前会自动备份

`deploy.py`在构建之前会读一次目标机的 `schema_version`，找出**还没应用、
且不可逆**的迁移（改结构：`DROP TABLE`/`RENAME TO`；或改数据：`UPDATE`/`DELETE`），
命中时**自动**用 `sqlite3` 的 backup API 生成 `data/market.db.pre-upgrade`。
备份失败会**中止部署**（除非显式 `--skip-backup`）。

为什么不用 `cp`：WAL 模式下未 checkpoint 的事务在 `-wal` 里，`cp` 出来的库
会缺最近的数据，正在写入时还可能拷出半个页。

§9.2 的手工备份仍然保留——自动备份只覆盖「不可逆迁移」这一种情形，
跨大版本升级仍建议先手工备一份。

### 9.2 升级前手工备份

```bash
docker compose -f deploy/docker-compose.yml --project-directory . exec jobs python - <<'PY'
import sqlite3
s = sqlite3.connect('/app/data/market.db')
d = sqlite3.connect('/app/data/market.db.pre-upgrade')
s.backup(d); d.close(); s.close()
print('backup ok')
PY
# 验证：ls data/*.pre-upgrade → 文件存在且 > 100MB
```

### 9.3 升级与回滚

**版本号是唯一落点**（不再用日期 tag 这种只能靠记忆对号的东西）。

升级前先确认「当前线上是哪一版」——`/healthz` 会直接吐出来：

```bash
curl -s https://stock.example.com/healthz          # {"ok":true,"version":"x.y.z"}
```

打新版本（`make release` 会做校验、改四处版本号、收口 changelog、提交并打 tag）：

```bash
make check-version                    # 先确认没有漂移（纯文本检查，不用 Docker）
make release VERSION=x.y.z            # 干跑，看它打算改什么
make release VERSION=x.y.z APPLY=1    # 真执行（**只有 1 算真**，0/false 都是干跑）
```

`APPLY=1` 会**连推送一起做**（commit + tag 都推）。不需要再手动
`git push && git push --tags` —— 原来那一步靠人记得，`v0.2.141/142/144/147`
四次 CI 变红全是「tag 打了没推」。要只做本地不推，加 `--no-push`：

```bash
python3 scripts/release.py x.y.z --apply --no-push
```

部署新版本：

```bash
# **必须 build**：容器只挂 config/ 与 data/，不挂源码；只 up -d 会继续跑旧代码
docker compose -f deploy/docker-compose.yml --project-directory . build api
docker compose -f deploy/docker-compose.yml --project-directory . up -d --force-recreate api jobs agent

# 验证真的换过去了（镜像重建但没 recreate 时这里会露馅）
curl -s https://stock.example.com/healthz          # version 应变成新版本
```

回滚到上一个发布版本：

```bash
git tag --list --sort=-v:refname          # 先看有哪些真实落点（别凭记忆写版本号）
git checkout <上一个 tag>                  # 用上面列出来的真实 tag，别凭记忆写版本号
docker compose -f deploy/docker-compose.yml --project-directory . build api
docker compose -f deploy/docker-compose.yml --project-directory . up -d --force-recreate api jobs agent
curl -s https://stock.example.com/healthz  # version 应变成回滚到的版本
git checkout main
```

**回滚落点 = `git tag --list` 里最早的那个 `v0.2.x`**。本仓库是公开版重建过的
历史，`v0.1.0` / `de56875` 等影子期之前的对象**不在其中**（见 CHANGELOG 的
`[0.1.0]` 小节说明）。事故中先 `git tag --list --sort=-v:refname` 看真实落点，
再动手。

###9.3.1部署现在会自己验收、自己回滚

`scripts/deploy.py`从 v0.2.116起带部署后验收，v0.2.117修掉了
「0.8秒就放行」的假验收，v0.2.119补上 build/up失败也回滚。

**流程**：

1.构建前把 `stock-screener:rollback`指向**上一次验收通过的镜像**
 （记在目标机的 `.last_good_image`；没有这个文件时才退回用当前 `latest`）。
2. `compose build` + `up -d --force-recreate`。
3. **验收**（最多 `--verify-wait`秒，默认90）：
 -先无条件观察 `--settle`秒（默认20），期间任何容器
 `Restarting` / `unhealthy` →立即失败；
 - `api`/`jobs`/`agent`必须都在 running；
 -有 healthcheck的必须变成 `healthy`；
 - **容器跑的镜像 ID必须等于这次构建的 ID**；
 -最近4分钟启动日志里不能有 `Traceback`。
4.通过 →把镜像 ID写进 `.last_good_image`，退出0。
5.确认失败（`FAIL:`）→自动回滚并**再验收一次**，退出1。
6. **无法确认**（`UNKNOWN:`）→ **只报警、不自动回滚，退出码3**。
退出码3与1不同是有意的：这时**新代码已经上线**（`up -d`已返回0），
只是没验成。当成「部署失败」去手工回滚，会把健康的新版本切回旧版。
6. **无法确认**（`UNKNOWN:`，ssh抖动/脚本异常）→ **只报警，不自动回滚**。
自动回滚会把一次成功的部署强行切回旧版本，代价比报警大。

**为什么要 settle和 health**：`up -d`返回时容器状态就是 `Up0 seconds`。
旧实现「看到 running就通过」实测 **0.8秒**就返回 OK——部署后30秒
才崩的容器根本等不到。

**手工排障**：

```bash
python3 scripts/deploy.py --host <ip> --dir <path> --no-verify #跳过验收（仅排障）
python3 scripts/deploy.py --host <ip> --dir <path> --settle 0 --verify-wait 30
```

**回到某个历史版本**（跨多个版本、或 `rollback`标签已经不对时）：

```bash
git tag --list --sort=-v:refname #先看真实落点，别凭记忆写版本号
git checkout <上一个 tag>
docker compose -f deploy/docker-compose.yml --project-directory . build api
docker compose -f deploy/docker-compose.yml --project-directory . up -d --force-recreate api jobs agent
curl -s https://stock.example.com/healthz # version应变成回滚到的版本
git checkout main
```

⚠️ **`docker image prune -a`会删掉回滚镜像**。`stock-screener:rollback`
是带标签的镜像，`docker image prune -f`（不带 `-a`）只删 dangling，
不会动它；但 `-a` / `system prune -a`会把"没有被容器引用"的标签镜像
一并清掉，回滚能力随之消失。`deploy.py` 的 `prune_old_images()` 只按项目标签删悬空镜像，
从不用 `-a`；手工清理时也别加。

- **回滚后会自动比对库结构**：`deploy.py`部署前读一次 `schema_version`，
 回滚后再读一次；如果这次部署**应用了新迁移**，会打印
 「**警告：数据库结构已经前进，回滚只回代码、不回数据**」并列出具体的迁移名。
 看到这条就去查：加列/加表通常无碍，重建过表的（如 `004_fetch_log_gap.sql`）
 可能让旧代码读不了，此时按 §9.2 用 `data/market.db.pre-upgrade` 恢复。

⚠️ **回滚只回代码，不回数据**。`data/market.db`是 bind mount，
`core/db.py`的 `migrate()`只前进没有 down。跨大版本回滚前，
先按 §9.2备一份库。

**三个坑**（都踩过）：

1. `docker compose build` 输出被 `tail -1` 吞掉时可能静默失败（拉 Docker Hub token
   超时的 TLS 错误），镜像没更新但 `up -d` 报 `Running`（不是 `Started`）——
   看到 `Running` 就说明**容器没重建**，代码没换。
2. **Docker Hub 直连不稳**（`TLS handshake timeout`）。虚拟机已配镜像加速
   （`/etc/docker/daemon.json` 的 `registry-mirrors`：`docker.m.daocloud.io`、
   `docker.1ms.run`）。即便如此，`dockerfile:1` 前端镜像仍可能取不到——
   此时先显式拉一次基座再构建：

   ```bash
   docker pull docker/dockerfile:1
   docker pull python:3.12-slim-bookworm
   docker pull node:20-bookworm-slim
   ```

   基座在本地有缓存后，`build` 不再需要联网。
3. 因此部署后一律用 `/healthz` 的 `version` 复验，别信命令的退出码。

### 9.3.1 整站 1033（Cloudflare 找不到源站）

**症状**：公网 URL 返回 Cloudflare 错误页 `Error 1033`（Tunnel error），
但 `docker ps` 里所有容器都是 `Up`。

**真实案例（2026-11-26）**：`cloudflared` 容器 **Up 41 小时**后，4 条 QUIC
连接全部 `timeout: no recent network activity`，之后一直
`Retrying connection in up to 4-8s`，**再也没连上**：

```
ERR Failed to dial a quic connection error="failed to dial to edge with quic:
    timeout: no recent network activity" connIndex=3
ERR Connection terminated error="accept stream listener error: failed to accept
    QUIC stream: timeout: no recent network activity" connIndex=0
```

同时主机出网正常（`curl https://www.cloudflare.com` → 200），
`api`/`jobs` 都 healthy。**重启 cloudflared 后 precheck 立刻全绿、站点恢复。**

**处理**：

```bash
cd ~/stock-screener
env -u TAG docker compose -p stock-screener -f deploy/docker-compose.yml restart cloudflared
curl -s https://stock.431695.xyz/healthz      # 应返回 {"ok":true,...}
```

**为什么必须手工**：`restart: unless-stopped` 只在**进程退出**时生效，
而这个故障里容器一直活着（进程没崩），Docker 不会动它。
`cloudflared` 镜像基于 distroless（没有 `sh`/`wget`），也放不了自愈脚本。

**⚠️ 不要给它加 healthcheck**：试过 `cloudflared tunnel --metrics ... ready`，
实测**恒为 exit 0**——隧道已全断、公网 1033 时，`docker inspect` 仍显示
`ExitCode: 0` / `Status: healthy` / `FailingStreak: 0`。
"出事时说没事"的探针比没有更糟。镜像是 distroless（无 sh/curl/wget），
也写不出别的探针。

**根治办法（已落地）**：`cf/config.yml` 里写 `protocol: http2`，走 TCP 而不是
默认的 QUIC（UDP）。本机 UDP 长时间运行后会卡死——**precheck 报
"QUIC connection successful" 也不能说明它稳**，那是刚建连时测的。
改 http2 后连续观察均正常。

```bash
grep protocol ~/stock-screener/cf/config.yml     # 应为 http2
docker logs stock-screener-cloudflared-1 --tail 8
```

**⚠️ 一个必须知道的结构性弱点**：`ntfy` 推送走的是**同一条隧道**。
隧道断的时候，`jobs` 发的告警**也发不出去**——告警通道和故障源一起死。
所以这类故障只能靠"人看公网"或"人看 `docker ps`"，不能指望告警。

要根治得给自愈加 `docker.sock`（例如 autoheal 容器），但那等于把
root 权限交给一个容器，与"最小暴露面"的取舍冲突，目前**不做**：
同机上 `langbot_box` 挂着 `docker.sock`，本项目不挂。

### 9.3.2 不能部署的时间窗口

`scripts/deploy.py` 会拒绝在下列窗口部署，除非显式加 `--force-window`：

| 窗口 | 原因 |
|---|---|
| `15:00–15:40` | EOD 写库（约 3 分钟）+ `archive` 归档（15:30） |
| `23:25–23:50` | 每日备份（23:30 起，约 8 分钟，含 `integrity_check`） |
| `08:35–09:10` | 开盘前补跑 EOD / 除权刷新 / 自检（08:40~09:00） |

**为什么必须挡**：`up -d --force-recreate` 会重启 `jobs`，正在写库/拷文件
的任务会被杀。2026-11-24 的真实事故：

```
23:30:14 部署  →  23:33:12 新容器起来  →  吃掉 23:30 的备份
残留 .market-20261124.db.tmp  →  那一晚的备份永久丢失
直到次日 08:55 才报一条 backup_stale
```

现在 `jobs` 有 `stop_grace_period: 180s`（能等 EOD 做完），但备份要 8 分钟，
仍会被杀，所以在源头挡住。备份本身另有启动补跑兜底
（`jobs/backup.py::catch_up_missed_backup`，见 §9.1）。

### 9.3.2.1 LLM 鉴权失败（agent 整段静默）

**症状**：网页对话报错、agent 不再发言，`event_log`/`push_log` 里出现
`llm_down`；`agent_turn.decision` 连续是 `error`，`why` 是
`LLM 状态码 403`（或 401）。

**2026-11-27 实例**（值得记住，因为排查看起来像代码问题，其实是账号权限）：

```
HTTP 403 {"error":{"message":"No permission to access group 国模 ..."}}
```

关键判断：**`/v1/models` 能列出模型 → 密钥本身有效**，
只是它所属的**分组没有该模型组的访问权限**（new-api 网关：分组、欠费、换套餐）。
逐个试 `deepseek-flash` / `deepseek-v4.1-flash` / `glm-5.3-flash` **全是同一个 403**，
就说明是账号级、不是模型级的。

排查与恢复：

```bash
# 1. 在 agent 容器里直接打一次（不打印 key）
docker exec stock-screener-agent-1 python3 - <<'PY'
import json, os, urllib.request, urllib.error
base = os.environ["LLM_BASE_URL"].rstrip("/")
req = urllib.request.Request(base + "/models",
        headers={"Authorization": "Bearer " + os.environ["DEEPSEEK_API_KEY"]})
try:
    print("models OK:", len(json.loads(urllib.request.urlopen(req, timeout=20).read())["data"]))
except urllib.error.HTTPError as e:
    print("HTTP", e.code, e.read()[:200])
PY
```

- `/models` 也 401/403 → key 无效或被禁用，换 key；
- `/models` 能列、`/chat/completions` 全 403 → **分组权限问题**（本文这次）；

**改配置必须改两个地方，缺一个都不生效**：

| 位置 | 作用 | 备注 |
|---|---|---|
| `~/.config/stock-screener/llm.env` | key（`DEEPSEEK_API_KEY`）、可选 `LLM_BASE_URL` / `LLM_MODEL` | **在仓库外**，不进 git |
| `<部署目录>/config/llm.yaml` | `base_url` / `model` | 站点保留文件，`deploy.py` 不会覆盖 |

改完要 `up -d --force-recreate agent api`（**两个都要**：网页对话走 api）。

**`LLM_MODEL` 曾经完全不被读取**（v0.2.149 修）：以前只有 `config/llm.yaml`
里的 `model` 生效，`.env` 里改它毫无反应——排查时会误以为"已经换模型了"。
现在三个变量统一：非空就用 env，否则回退 yaml。

**为什么 403 不自动重试**：`config/llm.yaml` 的 `retry.never_retry` 显式包含
`403`。权限错误重试一万次也不会变好，只会把日志刷满。真正缺的是
**换供应商**（failover），不是重试——见下方"已知缺口"。

### 9.3.3 部署互斥

部署会在目标机的 `<部署目录>/.deploy.lock` 上拿一个**内核 `flock`**，
已被占时直接拒绝（退出码 1，容器不动）。

**实现方式**：部署是几十条独立 ssh 命令，`ssh 'flock -n 9'` 一退出锁就没了。
所以由**一条常驻 ssh** 专门持锁——拿到 fd 9 上的 `flock` 后，远端脚本阻塞在
`read` 上不退出；本地关 stdin（或部署结束）时远端读到 EOF、进程退出、
**内核**释放锁。

**锁不会残留**，不需要（也不能）手工清：

- 部署进程崩溃 / 断网 / `kill -9` → 那条 ssh 随之断开 → 内核释放；
- 所以**不要 `rm .deploy.lock`**。`flock` 锁的是 inode，删掉文件后内核锁还挂在
  那个已 unlink 的 inode 上，下一个部署新建同名文件会立刻拿到锁 →
  **两个部署并行**，正是这把锁要防的事。"删文件解锁"等于绕过锁。

持锁连接带 `ServerAliveInterval=20` 保活：它几乎不发数据，而 NAT/防火墙的
空闲超时普遍是 5–30 分钟，首次构建十几分钟就够把这条最闲的连接掐掉。
即便被掐掉，`deploy.py` 会在**构建前**与**验收前**各查一次锁是否还活着
（`_lock_lost`），断了就中止，不会"锁没了还继续部署"。

如果确实怀疑有僵尸部署占着锁：

```bash
# 看是谁持着（flock 没有"持有者"可查，只能看有没有 ssh/bash 在等你）
ss -tnp | grep ':22' | grep <你的部署机IP>
# 让它自己退出，或 kill 那条 ssh —— 锁由内核释放
```

### 9.4 清理

每日 16:00 由 jobs 自动清理（`push_log`/`event_log` 30 天、`pool` 90 天、
`upstream_calls` 2 小时、过期的 agent 计划改 `cancelled`）。
磁盘水位由**独立巡检**每 10 分钟查一次（不是跟着 16:00 的清理跑）：
75% P2 / 85% P1 / 95% P0，阈值在 `jobs/cleanup.py`。
同一档位内水位变化不到 3 个百分点不会重复推（否则稳态下一天十几条一样的）。
手工看水位：

```bash
df -h data
# 验证：/api/status 的 disk_used_pct 与 df 一致（±2%）
```

## 10. agent 上线（第二批）

**两阶段，不能跳**：先 `shadow` 观测 ≥ 3 个交易日标定阈值，再正式启用。没有那 3 天的
`salience` 分布就直接开 `shadow_mode: false`，等于拿未标定的阈值上线——上线首日要么一条不推，
要么把手机刷爆。

### 10.0 上线前自检（每次切阶段前都跑）

```bash
# 准备开始 shadow 观测
docker compose -f deploy/docker-compose.yml --project-directory . --profile tools \
    run --rm agent python scripts/accept/preflight.py --for-shadow

# 准备正式启用（shadow_mode 已改 false、容器已重建之后）
docker compose -f deploy/docker-compose.yml --project-directory . --profile tools \
    run --rm agent python scripts/accept/preflight.py
```

它查的是**切阶段才会暴露**的那几类问题：`budget.write_failed` 这个 fail-closed 标志
（一旦写入，所有回合都会被拒，必须手动清）、`shadow_mode` 与库里 `decision` 分布是否一致
（改了 yaml 没重建容器是最常见的坑）、预算表与 `agent_turn.tokens_*` 是否对得上（漏账会在这里现形）、
预留有没有残留未对账、agent 心跳在不在、三份 env 齐不齐、容器里有没有代理变量。

**不通过就别往下走**，脚本会直接给出该删的表项或该改的配置。

### 10.1 shadow 观测期

```bash
# config/agent.yaml 保持 attention.shadow_mode: true（默认值，先别改）
docker compose -f deploy/docker-compose.yml --project-directory . up -d --build agent api jobs

# 每日收盘后标定一次
docker compose -f deploy/docker-compose.yml --project-directory . --profile tools \
    run --rm agent python scripts/accept/batch2.py --salience-histogram --date YYYYMMDD
```

shadow 期 `poll()` 只写 `agent_turn(decision='shadow')`、不调用 LLM、不改 `agent_status`——
所以这段时间**不会有 LLM 花费**，agent 自己也**不会主动发消息**，可以放心挂着观察。

**但「不会推送」这句话只对通道 B（agent 主动开口）成立**，别误读成全站静默：

| 通道 | shadow 期行为 |
|---|---|
| A：确定性信号（突破/破位/滞涨…） | **照常推送**，这是产物本身，不是 agent 的决策 |
| B：agent 主动开口（心跳/计划/事件唤醒后的发言） | 被拦下，只记 `decision='shadow'` |
| C：运维告警（自检失败、磁盘、断流） | **照常推送**，与 shadow 无关 |

看几个数就能确认 shadow 真的生效：`push_log` 有 `accepted` 行（通道 A 照常）、
`llm_budget` **零行**、所有回合的 `tokens_in/out` 均为 **NULL**。
看到有推送不代表 shadow 没生效——判断依据是**回合表的 `decision` 全为 `shadow`、
且零 LLM 花费**。

**标定口径**：让通道 B 被 `suppressed` 的比例落在 **20–40%**。按直方图调
`config/strategy.yaml` 的 `attention.salience_min` 与 `attention.base`，**不改代码**。

### 10.2 正式启用

```bash
# 1. 确认已经标定过（见 10.1 的记录），再把 shadow_mode 改成 false
# 2. 重建三个服务
docker compose -f deploy/docker-compose.yml --project-directory . up -d --build agent api jobs
# 3. 确认没有代理变量（有代理会连不上中转站）
docker compose -f deploy/docker-compose.yml --project-directory . exec agent env | grep -i proxy
# 4. 首个交易日 09:15 起，库里应该有心跳行
docker compose -f deploy/docker-compose.yml --project-directory . exec api \
    python -c "import sqlite3;print(sqlite3.connect('/app/data/market.db').execute(\"select wake_kind,count(*) from agent_turn where substr(ts,1,10)=date('now','+8 hours') group by 1\").fetchall())"
```

**每日收盘后跑一次统计**（不达标非零退出，直接看输出）：

```bash
docker compose -f deploy/docker-compose.yml --project-directory . --profile tools \
    run --rm agent python scripts/accept/batch2.py --date YYYYMMDD
```

## 11. 故障演练（第二批）

**演练必须与生产数据面隔离**。`docker compose run agent` 默认复用同一 `./data`、同一
`service_heartbeat('agent')` 主键、同一 `llm_budget`——不隔离的话：演练会写生产 `agent_turn`、
每 30 秒覆盖真实心跳（「stop 3 分钟收 P0」那条演练会假绿）、而且烧真实额度。

```bash
cp data/market.db /tmp/drill.db
docker compose -f deploy/docker-compose.yml --project-directory . run --rm \
  -v /tmp/drill.db:/tmp/drill.db \
  -e SS_DB_PATH=/tmp/drill.db -e HEARTBEAT_SERVICE=agent-drill -e SS_DRILL=1 \
  -e LLM_BASE_URL=http://blackhole:1 agent
```

`SS_DRILL=1` 时 `AgentPusher` 全部方法只写日志不推送，心跳服务名用 `HEARTBEAT_SERVICE`。

逐条对照 spec §10 第二批的演练项，结果记进
``docs/architecture.md`（验收记录已并入）`。**演练与正式统计分在两个交易日做**，
否则统计里会混进演练回合（脚本的 `--exclude-drill` 只是双保险，防的是有人忘了传
`SS_DB_PATH` 直接 `docker compose run agent`）。

## 12. 磁盘维护

反复 `docker compose build` 会累积构建缓存（实测一天 20 次构建攒到 11.9 GB）。
`/` 曾从 56G 涨到 60G，清一次回到 53G：

```bash
docker builder prune -f          # 只清未被使用的缓存层，不动在用镜像
docker system df                 # 确认回收量（**看 Reclaimable 那一列，不止 Build Cache**）
df -h /                          # 目标：可用空间 > 30G

# 可回收里还有悬空镜像/未用卷时，再补这两条（都是安全的，不动活着的容器）
docker image prune -f
docker volume prune -f
```

2026-11-21 在 81.4 上实测：`docker builder prune -f` 回收 **15.69 GB**，
根分区从 85%（14G 可用）回到 70%（29G 可用）。

**不需要**动 `data/backups/`（5 份日备份 ≈6.1 GB，是恢复演练依赖的资产）。

### 12.1 测试容器不许长期留守（2026-11-21 事故）

> 本机 Docker Desktop 虚拟磁盘写满（294.65/294.68 GB），PostgreSQL 起不来：
> `could not write lock file "postmaster.pid": No space left on device`。
> 元凶是项目自己的长期测试容器 `ss-dev-run`（`sleep infinity`，**从不删除**）：
> `docker system df` 显示容器占用 **230.4 GB**、其中 230.2 GB 可回收，
> 而那个镜像只有 654 MB。`/tmp` 下统计到 33 万个变更路径。

两条硬规矩：

1. **不要在测试机上养一个常驻容器**。跑测试用 `make test`（内部是
   `docker run --rm`）或 `scripts/test_remote.sh`（远端 `--rm`）。
   `docker run --rm` 会收拾，`sleep infinity` 的守护容器不会。
2. **临时文件必须落在 tmpfs 或 `pytest` 的 `tmp_path` 里**。
   `Makefile` 的 `test` 已带 `--tmpfs /tmp:rw,size=2g`——临时文件进内存、
   随容器销毁、容量封顶。代码侧由 `tests/conftest.py` 的 autouse fixture
   兜底：任何 `tempfile.mkdtemp()` 都会被重定向到本用例的 `tmp_path`。

应用侧巡检（每 10 分钟）：`jobs` 的 `disk` 任务查宿主机根分区，
75% 预警 / 85% P1 / 95% P0。阈值在 `jobs/cleanup.py`。

### 磁盘防护全部在容器内完成（不用宿主机 crontab）

本项目是**容器化部署**，不引入宿主机级的 cron / 脚本。三层防护都在容器或
部署链路里：

**① 应用侧巡检（`jobs` 容器，每 10 分钟）**

`jobs/main.py` 的 `disk_job` 调 `jobs/cleanup.py::check_disk`，监控宿主机根分区
（容器内 `df /` 看到的就是宿主机文件系统，Docker 的可写层也在上面）。
75% / 85% / 95% 三档推 ntfy，`kind` 带档位（`disk_p2/p1/p0`）以免低档去重压掉高档。

> ⚠️ **口径**：必须用 `used/(used+free)`，与 `df -P` 的 Use% 一致。
> ext4 给 root 保留 5%，把保留块算进分母会让读数偏低 4 个多点，
> 于是 P1 要等 `df` 到 89.5%、**P0 要等到 100.2%（永远触发不了）**。
> 详见 `jobs/cleanup.py::disk_used_pct` 的注释。

**② 部署链路回收镜像（`scripts/deploy.py`）**

每次验收通过后自动 `prune_old_images()`：只删带
`com.docker.compose.project=stock-screener` 标签的悬空镜像。
失败时**不清理**——那时 `rollback` 标签是刚需。

**③ 部署链路回收构建缓存（按磁盘压力触发）**

磁盘 ≥ **95%** 时才 `docker builder prune -f --keep-storage 5GB`。

**为什么不是 80%、不是 `--filter until=72h`**（这两个数都改过，别再改回去）：

- `until` 判的是**创建时间**，不是最后使用时间。这台机器一天发十几次版，
  缓存几乎都是新的，实测跑下来返回 `Total: 0B`——**磁盘越线时一个字节都收不回来**。
  `--keep-storage` 判总量，跑完上限就是给定值，行为可预测。
- 阈值定在 95% 而不是 80%：清缓存会把本项目的 pip/npm/vite 层一起删掉，
  下次部署要**满核几分钟**重建（`pip install pandas/numpy/TA-Lib` + 两次 `npm ci`）。
  本机痛点是**负载**（曾实测 ssh 卡住、healthz 530），不是磁盘写满
  （常年还有 10G）。**用 CPU 换磁盘是换错方向**，所以只在真逼近写满时才动。
构建缓存**无法按项目筛**（缓存记录不带 compose 项目标签），所以这条会
连带影响同机其它项目——代价只是它们下次构建慢一点。正因如此才要
「越线才动」，平时清纯属自找麻烦。

**不再需要宿主机 crontab。** 早前的 `scripts/host_disk_guard.sh` 已删除。

#### 为什么「报不出是哪个容器在长」可以接受（已核实的依据）

删掉的那个脚本能指出单个容器的可写层增长。放弃它之前逐条核实过：

| 核实项 | 结论 |
|---|---|
| 本项目容器的可写层实际多大 | **28.7kB ~ 41kB**（`docker ps -s` 实测） |
| 为什么这么小 | 所有写入都落在 bind mount 上：`./data:/app/data`（api/jobs/agent/backfill）、`./ntfy/cache:/var/lib/ntfy`（ntfy）；cloudflared 只挂只读 `cf/` |
| 容器内能不能自查 | **不能**：`jobs` 容器没有 docker CLI，也看不到 `/var/lib/docker` |
| 日志会不会撑爆 | 全部服务都挂了 `x-logging`（`max-size: 50m` / `max-file: 3`），**上限 150MB/服务** |

也就是说：本项目**不存在「容器可写层疯长」这个故障模式**——要写东西
都写在 bind mount 上，而那部分由应用侧巡检（①）按总量监控，`data/backups`
这类已知增长源还有 `keep=7` 的保留策略兜着。

真正的风险形状是「**别的容器**在不相关的项目里长」，那种情况下
「哪个容器」的信息能让运维直接定位；但为此要在 jobs 容器里挂
`/var/run/docker.sock`（等于给它 root 权限）或引入 cAdvisor（多一个服务
要维护），代价明显大于收益——本项目只有 5 个容器，且镜像由部署链路统一管理。

若将来出现「本项目容器可写层确实在长」的迹象（`docker ps -s` 里大小超过
GB 级），再引入 cAdvisor 不迟。

## 10. 已知未修：EOD 漏跑一个交易日时 startup_recovery 补不回来

**现象**：若某天 15:05–15:10 之间 jobs 容器不在（部署/重启/崩溃），且第二天才拉起，
那天的 `sh000300` bar 不会被写入，于是 `TradingCalendar` 里根本没有那一天。

**为什么补不回来**（2026-11-30 审查确认）：
1. `startup_recovery` 的补跑候选来自 `cal.days`——而那正好是漏掉的那天不在的集合；
2. 即使硬塞进去，`_DayClock(day)` 把 `today()` 钉成过去某天，而 `run_eod` 的日期闸
   要求上游快照时间等于那一天；上游快照只能是"现在"，于是必然 `skipped` 并 `break`。

**当前兜底**：人工在收盘后跑 `python -m scripts.backfill --date <缺的日>`（逐只补 K 线），
再 `rebuild_adj`。不要依赖自动补跑。

**正确的修法（未做，需要完整设计）**：候选改成"最后成功 EOD 之后的工作日 − 内置节假日"
独立推算；补跑走独立的"按 K 线日期落库"路径，而不是拿现在的快照合成历史 bar。
不要在收尾阶段仓促改这条路径——它牵涉 EOD 全部写逻辑，错误的修复比漏掉更糟。

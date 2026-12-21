#!/usr/bin/env bash
# 一次性建好宿主机侧需要的目录与空文件。**幂等**：已有的文件不截断、不改内容，
# 重跑不会覆盖你填进去的密钥，也不会静默改掉你为共享调试设的权限（只提示）。
#
# 为什么需要这一步——不同文件的失败方式完全不同：
#   · llm.env / notify.env / web.env 是 compose 的 `env_file`：缺了是**解析期报错**，
#     `docker compose up` 直接拒绝启动，报错里有文件名（还算好查）；
#   · wb_client.json / wb_session.json 是**单文件 bind mount**：宿主机路径不存在时
#     Docker 会建一个同名**目录**顶替，容器里读写它直接 EISDIR，而报错只在容器日志里；
#   · state/westock.env 在目录挂载 `/state` 内：缺了不报错，只是「自选股/除权/停牌
#     降级为空」——这是最安静的一种，容易以为功能坏了。
#
# 用法：
#   bash scripts/init_site.sh            # 建默认位置（~/.config/stock-screener）
#   SS_HOME=/tmp/x bash scripts/init_site.sh
#
# 环境变量（**只给测试/临时目录用**，compose 不读它们）：
#   SS_HOME      凭据与登录态根目录，默认 ~/.config/stock-screener
#   SS_SITE_DIR  站点目录（data/、ntfy/、cf/ 的父目录），默认仓库根
set -eu

ROOT=$(cd "$(dirname "$0")/.." && pwd)
SITE="${SS_SITE_DIR:-$ROOT}"
CFG="${SS_HOME:-$HOME/.config/stock-screener}"

say() { printf '%s\n' "$*"; }

# 记录"这次刚建的"，用来决定要不要收紧权限
MADE=""
created() { case "$MADE" in *"|$1"*) return 0 ;; esac; return 1; }

need_dir() {
    if [ -e "$1" ] && [ ! -d "$1" ]; then
        say "错误：$1 存在但不是目录。先处理它再重跑。" >&2
        exit 1
    fi
    if [ -d "$1" ]; then
        [ "$(ls -ld "$1" | cut -c1-10)" = "drwx------" ] \
            || say "注意    $1 权限 $(ls -ld "$1" | cut -c1-10)（建议 chmod 700）"
        return 0
    fi
    mkdir -p "$1"
    chmod 700 "$1"
    MADE="$MADE|$1"
    say "建目录  $1"
}

need_file() {
    if [ -d "$1" ]; then
        say "错误：$1 是目录而不是文件——单文件 bind mount 在宿主机路径不存在时会" >&2
        say "      建空目录顶替，容器里读写它直接 EISDIR。确认里面没有内容后删掉它，再重跑：" >&2
        say "      rm -rf '$1'" >&2
        exit 1
    fi
    if [ -e "$1" ]; then
        # **不静默改已有文件的权限**：有人为共享调试设过 640，每次都改回去很意外；
        # 文件若属于 root，chmod 失败还会让整个脚本退出（`set -eu`）。
        [ "$(ls -l "$1" | cut -c1-10)" = "-rw-------" ] \
            || say "注意    $1 权限 $(ls -l "$1" | cut -c1-10)（含凭据，建议 chmod 600）"
        return 0
    fi
    : > "$1"
    chmod 600 "$1"
    MADE="$MADE|$1"
    say "建文件  $1"
}

need_dir "$CFG"
need_dir "$CFG/state"

need_dir "$SITE/data"
need_dir "$SITE/data/logs"
need_dir "$SITE/ntfy/cache"
need_dir "$SITE/ntfy/auth"
need_dir "$SITE/cf"

# env 文件：compose 的 env_file 缺一个连 up 都起不来（解析阶段就校验）
need_file "$CFG/llm.env"
need_file "$CFG/notify.env"
need_file "$CFG/web.env"
need_file "$CFG/state/westock.env"
# 这两个是 westock 扫码脚本回写的登录态，先建成空文件即可启动；
# 它们缺失时会被 Docker 建成目录（EISDIR），所以必须是真的文件
need_file "$CFG/wb_client.json"
need_file "$CFG/wb_session.json"

# 隧道配置从示例复制；已经存在就不动（里面有隧道 UUID）
if [ ! -e "$SITE/cf/config.yml" ]; then
    if [ -f "$SITE/deploy/cf/config.yml.example" ]; then
        cp "$SITE/deploy/cf/config.yml.example" "$SITE/cf/config.yml"
        say "复制    $SITE/cf/config.yml（来自 deploy/cf/config.yml.example，记得填隧道 UUID 与域名）"
    else
        say "跳过    cf/config.yml：找不到 deploy/cf/config.yml.example（只在本机调试可以不用隧道）"
    fi
fi

if [ "${SS_HOME:-}" != "" ] || [ "${SS_SITE_DIR:-}" != "" ]; then
    say "注意    你覆盖了 SS_HOME/SS_SITE_DIR：docker-compose.yml 固定读 \$HOME 与仓库根，"
    say "        这两个变量只对测试/临时目录有意义。要换位置请自行改 compose。"
fi

cat <<'NEXT'

好了。接下来三步：

1. 填配置（不填也能启动，但对应功能不可用）：
     ~/.config/stock-screener/llm.env      LLM_BASE_URL / LLM_API_KEY  不配则 agent 不工作
     ~/.config/stock-screener/web.env      SS_WEB_USER / SS_WEB_PASS   公网部署必须配口令
     config/notify.yaml                    public_host 换成你的域名（本机调试可留 example.com）

2. 灌历史数据（至少 265 个交易日；全市场约数小时，先看效果用限量回填，见 README）：
     docker compose -f deploy/docker-compose.yml --project-directory . build api
     docker compose -f deploy/docker-compose.yml --project-directory . \
       --profile tools run --rm backfill python -m jobs.backfill --count 750 --limit 400

3. 启动：
     docker compose -f deploy/docker-compose.yml --project-directory . up -d api jobs agent ntfy

   容器以 ${UID:-1000}:${GID:-1000} 运行。bash 的 UID/GID **不进环境**，所以直接
   docker compose 会按 1000 处理；账号 uid 不是 1000 时，把变量放在命令前：
     UID=$(id -u) GID=$(id -g) docker compose -f deploy/docker-compose.yml \
       --project-directory . up -d api jobs agent ntfy
   （或者把 compose 里的 user: 改成你的 uid:gid）
NEXT
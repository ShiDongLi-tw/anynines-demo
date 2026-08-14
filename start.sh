#!/bin/bash
# anynines-node 启动脚本
# 作用：可选启动 Cloudflare Argo 命名隧道（cloudflared），再启动代理中继 app.py
# 隧道仅在设置了 ARGO_AUTH 时启用；未设置则纯直连 a9s 路由。

set -u

# 兼容 Argo 端口约定：ARGO_PORT 存在时让代理监听该端口，cloudflared 连 localhost:$ARGO_PORT
PORT="${ARGO_PORT:-${PORT:-3000}}"
ARCH="$(uname -m)"

# 架构判定 -> 私有镜像里的 cloudflared 二进制（用户 cloud.1050609.xyz，无条件信任）
case "$ARCH" in
  x86_64|amd64)  CF_URL="https://cloud.1050609.xyz/f/ApSW/bot" ;;
  aarch64|arm64) CF_URL="https://cloud.1050609.xyz/f/Grf0/bot" ;;
  *) echo "[start] 不支持的架构: $ARCH，隧道将不启用"; CF_URL="" ;;
esac

CF_BIN="$HOME/cloudflared"

# 仅当配置了 Argo 命名隧道 token 时才下载 cloudflared
if [ -n "${ARGO_AUTH:-}" ] && [ -n "$CF_URL" ] && [ ! -x "$CF_BIN" ]; then
  echo "[start] 下载 cloudflared ($ARCH) ..."
  if curl -fsSL "$CF_URL" -o "$CF_BIN"; then
    chmod 755 "$CF_BIN"
    echo "[start] cloudflared 就绪: $CF_BIN"
  else
    echo "[start] 警告：cloudflared 下载失败，隧道将不启用"
    ARGO_AUTH=""
  fi
fi

# 启动 Cloudflare Argo 命名隧道（后台常驻）
if [ -n "${ARGO_AUTH:-}" ] && [ -x "$CF_BIN" ]; then
  echo "[start] 启动 Cloudflare Argo 命名隧道 -> ${ARGO_DOMAIN:-<未设置域名>}"
  "$CF_BIN" tunnel --no-autoupdate run --token "$ARGO_AUTH" > /tmp/cloudflared.log 2>&1 &
fi

echo "[start] 启动代理中继 (port $PORT)"

# 兼容不同 buildpack 的 python 解释器命名（python3 优先，回退 python）
PYBIN=""
for p in python3 python; do
  if command -v "$p" >/dev/null 2>&1; then
    PYBIN="$p"
    break
  fi
done
if [ -z "$PYBIN" ]; then
  echo "[start] 错误：未找到 python 解释器"
  exit 1
fi

exec "$PYBIN" app.py

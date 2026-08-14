# anynines (a9s) 代理节点 —— 纯净版（无 Nezha / 无闭源二进制）

基于网友分享的 `paas.anynines.com-ws` 模板**重写优化**：

- ❌ 移除 Nezha Agent 及其闭源 `main.so`（5.17 MB 黑盒二进制）
- ❌ 移除 `deploy.yml` 中的硬编码 anynines 账密，改回 GitHub Secrets
- ✅ 代理中继（VLESS / Trojan / Shadowsocks over WebSocket）保持纯 Python，全可审计
- ✅ 支持 **Cloudflare Argo 命名隧道**（`ARGO_DOMAIN` + `ARGO_AUTH`），订阅域名稳定不变
- ✅ 保活为「自 ping 自身 `/healthz`」，**不泄露 URL 给任何第三方**
- ✅ 配置项全部走环境变量 / `manifest.yml`，无写死凭证

## 📁 目录结构

```
anynines-node/
├── .github/workflows/deploy.yml   # GitHub Actions 部署（凭证走 Secrets）
├── app.py                         # 主程序（纯 Python 代理中继）
├── start.sh                       # 启动脚本：可选启动 cloudflared Argo 隧道 + 代理中继
├── index.html                     # 自定义落地页（你上传的 A-Frame VR 场景）
├── manifest.yml                   # Cloud Foundry 部署清单 + 环境变量
├── requirements.txt               # 仅 aiohttp
└── runtime.txt                    # python-3.12.x
```

## 🛠️ 使用步骤

### 1. 准备仓库
- 新建 **Private** 仓库，把本目录内容放进去。
- 仓库 `Settings → Secrets and variables → Actions` 添加：
  - `CF_USER` = 你的 anynines 账号邮箱（本次为 `tungli@gapps.mdu.edu.tw`）
  - `CF_PASS` = 你的 anynines 密码
  - `ARGO_DOMAIN` = **（可选）** Argo 隧道公网域名，如 `a9sapp.1050609.xyz`
  - `ARGO_AUTH` = **（可选）** Argo 命名隧道 token（Base64 JSON）；留空则不启用隧道
  - `ARGO_PORT` = 代理监听端口（默认 `10086`，cloudflared 会连 `localhost:ARGO_PORT`）
  - `CFPORT` = 订阅链接端口（Argo 默认 `443`）

> 本次已把 `UUID`、`SUB_PATH`、`WSPATH`、`NAME`、`ARGO_DOMAIN`、`ARGO_PORT`、`CFPORT`、`AUTO_ACCESS` 等默认值按你提供的信息写入 `manifest.yml`。若走 GitHub Actions 部署，Secrets 会覆盖 manifest 里的同名变量。

### 2. 部署
- 仓库 `Actions → anynines平台 → Run workflow`
- 部署成功后，日志末尾会打印 `订阅链接` 与解码后的节点配置（vless / trojan / ss）

## ☁️ Cloudflare Argo 命名隧道（可选，推荐）
启用后节点经 CF 边缘进出，订阅域名用你的 Argo 域名（稳定不变、抗封锁），a9s 实例重启也不影响：
1. `start.sh` 会在应用启动时下载 `cloudflared`（来自你的私有镜像 `cloud.1050609.xyz`）。
2. 若配置了 `ARGO_AUTH`，`cloudflared` 以命名隧道 token 运行：`cloudflared tunnel --no-autoupdate run --token $ARGO_AUTH`。
3. 代理中继监听 `ARGO_PORT`（默认 10086），cloudflared 把 `a9sapp.1050609.xyz` 流量反向代理到 `localhost:10086`。
4. 未配置 `ARGO_AUTH` 时，`start.sh` 跳过 cloudflared，纯直连 a9s 默认路由。

## 🔒 安全说明
- 本版本不含任何远程控制 / 文件管理 / 闭源组件（无 Nezha / 无 `main.so`）。
- 出站流量由你的客户端经 WebSocket 隧道转发，平台侧只看到一条到本服务的 WS 连接。
- 部署凭证（a9s 账号、Argo token）全部走 GitHub Secrets，代码内无硬编码。
- 订阅端点 `/{SUB_PATH}` 即节点凭证入口，请务必使用随机 `SUB_PATH`。

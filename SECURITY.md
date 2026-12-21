# 安全策略

## 报告漏洞

**不要开公开 issue。** 用 GitHub 的私密渠道：

1. 仓库页 → **Security** → **Report a vulnerability**（Security Advisories）；
2. 写清：影响版本（`/healthz` 的 `version`）、复现步骤、影响面（能读什么、能写什么、
   是否需要已登录）、以及你建议的修法（可选）。

48 小时内会回一次，确认收到与否、需要什么补充信息。

## 影响面优先级

以下问题按 P0 处理：能绕过 `SS_WEB_PASS` 访问网页/接口；能通过 `/api/hook/`
绕过签名验证执行确认操作；能读到 `.env`、`westock.env`、`wb_session.json` 里的凭据；
能通过聊天或 agent 工具在宿主上执行任意命令。

## 已知边界（不是漏洞）

- **不配 `SS_WEB_PASS` 时网页不鉴权**：这是 fail-open 的历史行为，已在 README
  第一条「部署前必读」写清。你报告「没设口令就能访问」属于配置问题，不算漏洞；
  但如果**设了口令仍能绕过**，那是漏洞，请走上面的渠道。
- **非官方行情接口**：腾讯/新浪接口没有官方授权，限速与封禁属于使用风险，
  不属于本项目安全边界，见 `docs/datasource.md`。
- **westock 登录态**：扫码得到的凭据只代表你本人账号，项目不提供账号池，
  也不支持多账号轮换。

## 支持范围

只支持仓库 `main` 上的最新 tag。部署在公网时请务必：

1. 设 `SS_WEB_PASS`（至少 16 位随机串）；
2. 不要直接暴露 `api` 端口，唯一入口走 Cloudflare Tunnel（`deploy/docker-compose.yml`
   默认不发布端口）；
3. 定期 `git pull` 到最新 tag——安全修复只会出现在新版本里。
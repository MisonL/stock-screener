---
name: Bug 报告
about: 装上之后跑不对、跑不起来、推送异常
title: ""
labels: bug
assignees: ""
---

## 现象

（一句话说清楚：什么功能、什么表现、和预期差在哪）

## 复现步骤

1.
2.
3.

**期望**：
**实际**：

## 环境

| 项 | 值 |
| --- | --- |
| 版本 | `/healthz` 里的 `version`（如 `0.2.242`） |
| 部署方式 | 本机 compose / 公网隧道 / 其他 |
| 宿主系统 | 如 Ubuntu 24.04、macOS 15 |
| Docker / Compose | `docker version`、`docker compose version` |
| 是否配了 LLM | 是／否（只影响 agent 回合） |
| 是否配了 westock | 是／否（只影响自选股、除权、停牌） |

## 证据

- 容器状态：`docker ps` 里 `api` / `jobs` / `agent` 是否 healthy、有无重启
- 相关日志（**脱敏后**再贴，去掉域名、口令、token、自选股代码）：

```
docker logs --tail 100 stock-screener-jobs-1
```

- 如果是数据/推送问题，附上时间点（北京时间）与当时的告警或网页截图

## 已经排查过的

（改过什么配置、试过重启哪几个容器、结果如何）

> 不要贴 `SS_WEB_PASS`、`LLM_API_KEY`、`web.env` / `llm.env` 的原文。安全问题请走
> `SECURITY.md` 里的私密渠道，不要开公开 issue。
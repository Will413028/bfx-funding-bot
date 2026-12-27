---
title: 本 repo 不再有網頁，webapi 只提供 API
date: 2026-12-27
status: active
tags: [bfx-funding-bot, decision, frontend, operator]
---

# 本 repo 不再有網頁，webapi 只提供 API

> 取代 [2026-06-06](2026-06-06-frontend-saas-architecture.md) 的前端架構；[2026-10-15](2026-10-15-tailscale-native-operator-ingress-and-cli-only-high-risk-operations.md) 的入口（tailnet 節點與 operator capability）不變。

## Context

operator 只有一個人，放貸狀態與停止、恢復已經改在 operator 自己的內部網站操作（[webapi 可以 resume](2026-12-27-web-api-may-resume-and-enable.md) D4）。留著這裡的前端，等於同一件事有兩個畫面，還要維護第二套 npm 依賴、瀏覽器測試與瀏覽器錯誤回報通道。

## Decision

- **D1**：刪除 `frontend/`、它的 CI job、image 的 build stage，以及只給它用的 `/fe-events` 與 `BFX_FE_SENTRY_DSN`。
- **D2**：webapi 只有 `/api/v1` 與 probe。每個回應都帶 sandbox CSP，瀏覽器不會把它當網頁顯示。
- **D3**：`/api/v1` 一條都不刪，契約仍是 `backend/openapi.json`。

## Consequences

- 內部網站壞掉時沒有第二個網頁；備援是 operator CLI（`sudo bfx-op status`、`kill`、`resume`），與 webapi 無關。
- 憑證清單、策略草稿、績效明細與 UNKNOWN 證據目前沒有畫面，只能從 API 或 CLI 讀。
- 退回之前的 release 會帶回舊網頁。它開機要 `BFX_FE_SENTRY_DSN`，所以主機的 `webapi.env` 要保留這個值，直到不再需要退回那些 release。

## Revocation Triggers

- 出現第二個 operator，或需要給 operator 以外的人看的畫面。

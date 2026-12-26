---
title: webapi 可以排入 resume 與啟用幣別
date: 2026-12-27
status: active
tags: [bfx-funding-bot, decision, security, operator]
---

# webapi 可以排入 resume 與啟用幣別

> 修改 [2026-10-15](2026-10-15-tailscale-native-operator-ingress-and-cli-only-high-risk-operations.md) 的 D4：resume 與啟用幣別不再只走 CLI。換憑證與 UNKNOWN 裁決維持只走 CLI，D1–D3 不變。

## Context

operator 只有一個人。放貸的日常操作要在 operator 自己的內部網站完成，停止之後要能在同一處恢復，而 D4 讓恢復必須登入主機。

D4 要擋的是：拿到 operator 瀏覽器或 webapi 的人把已停的交易重新打開。這個風險仍在，但效果有上限：resume 與 enable 只讓 bot 照已套用的 CapitalPolicy 掛單，每筆新單仍受包絡檢查；API key 沒有提領權限；webapi 不能改 policy、憑證或裁決。

## Decision

- **D1**：webapi 提供 `POST …/trading-control/resume` 與 `POST …/trading-control/currencies/{symbol}/enable`，與 kill／disable 同一套請求：只排入 outbox，由 bot 在帳戶鎖內以 `operator_authorized` 重驗後套用。
- **D2**：資料庫的 trigger 維持允許清單，加入 `bfx_webapi`（migration `b8e2c5a1f647`）。其他持有 INSERT 的 role 仍被拒絕。
- **D3**：換憑證與 UNKNOWN 裁決只走 CLI。前者改變 bot 用誰的身分動用資金，後者人為改寫資金帳，錯了都不能靠再按一次停止復原。
- **D4**：呼叫端可以是另一個 tailnet 節點上的伺服器。tailnet policy 對該節點授予 operator capability；該伺服器必須自己確認使用者是 operator 並檢查 `Origin`，因為 webapi 只看得到節點的 capability。

不選「網站只能停止、恢復仍走 CLI」：operator 決定兩個動作要在同一處。不選「在網站上改放貸條件」：不在這次範圍，policy 仍由 script 改。

## Consequences

- 入侵 webapi、operator 的裝置，或 D4 那個節點的人可以恢復已停的放貸，包括自動保護停下的；所以懷疑入口被盜時，先關入口再 kill（`docs/runbooks/security-incident.md` §2）。代價限於資金照原本的條件再借出去；自動保護的條件若還在，會再次停機。
- operator CLI 的 resume／enable 保留，web 不可用時照樣能用。

## Revocation Triggers

- API key 取得提領權限，或 webapi 能改 CapitalPolicy。
- operator 不再只有一個人。
- 出現一次不是 operator 本人送出的 resume 或 enable。

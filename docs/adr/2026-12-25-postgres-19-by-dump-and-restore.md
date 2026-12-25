---
title: 正式資料庫以匯出匯入升到 Postgres 19，資料放新的 volume
date: 2026-12-25
status: active
tags: [bfx-funding-bot, decision, database, operations]
---

# 正式資料庫以匯出匯入升到 Postgres 19，資料放新的 volume

> owner 於 2026-12-25 要求以 19.0 切換，不等 19.1。

## Context

正式庫是單機 Docker 上的 Postgres 18.6，3.3 GB，放貸 bot 可以停幾分鐘。資金紀錄必須逐列相同，而且在放行之前要能無損退回。官方映像檔看到 volume 裡有 18 的資料就拒絕初始化 19（實測）。

## Options Considered

- **A（選用）. `pg_dump --create`／`pg_restore` 到新的 volume，逐表比對後放行**：18 只被讀取；停機隨資料量增加。
- **B. `pg_upgrade`**：大資料庫的常見做法，較快；要另做同時有兩個版本執行檔的映像檔，只用一次。
- **C. 邏輯複寫後切換**：停機最短；序列與 schema 要另外處理，對能停幾分鐘的單機系統太複雜。

## Decision

1. 用 A。比對角色、權限、schema、序列與每張表的內容，有任何差異就不放行。
2. compose 以 `BFX_PG_MAJOR` 與 `BFX_PG_VOLUME` 指名版本與資料，沒有預設值，volume 是 external：漏設或打錯會報錯，不會啟動停在切換當下的 18，也不會生出空的資料庫。
3. 還原演練用正式容器當下的映像檔，另可明確指名 18 的映像檔。

## Consequences

- 實際停機 7 分 46 秒（含停寫後的備份、比對與 19 的第一份完整備份），86 張表差異 0。
- 採用沒有小版本修正的 19.0；19.1 預計 2027-02 發布，照一般映像檔更新處理。
- 改到映像檔版本的 release 要先重啟資料庫再部署（`docs/runbooks/deploy.md`）。

## Revocation Triggers

- 資料量大到匯出匯入的停機超過 30 分鐘：下次大版本改評估 `pg_upgrade`。

## Amendment (2026-12-25)

owner 核准提前清掉 18：資料 volume、映像檔與能建、能還原 18 的程式都已刪除。Decision 第 2 點的變數只為防止誤啟動 18，跟著移除，compose 直接寫 `bfx-postgres:19` 與 `bfx_pgdata_19`（volume 仍是 external）；第 3 點只剩「用正式容器當下的映像檔」。

R2 上切換前的 18 備份照保留期過期。過期前若必須還原，從 `961708cb` 建 18 的映像檔，並用該版的 `restore-drill.sh --backup-label <label> --postgres-image bfx-postgres:18`。轉換與比對工具在 `5ad0364d` 的 `deploy/vm/postgres/`。

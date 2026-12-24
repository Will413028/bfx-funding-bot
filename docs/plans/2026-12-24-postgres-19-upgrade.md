# 正式資料庫 Postgres 18 升級到 19

**Goal：** `bfx-postgres` 跑 Postgres 19，資料與切換前逐表相同，備份與還原演練在 19 上通過，本機測試與 CI 也跑 19。步驟 6 的驗收全過才算完成。

**上層：** 見本機個人脈絡檔；沒有主計畫，下面的「全域約束與完成定義」暫代。

**附件：** 無。現況數字寫在「前提」，附來源。

## 全域約束與完成定義（暫代主計畫）

- 測試的 Postgres 大版本必須等於 `deploy/vm/postgres/Dockerfile` 的 `FROM`（真限制：`backend/tests/pg_local.py` 會拒絕其他版本）。
- 正式資料庫的停機、切換與刪除舊資料，每次執行前都要 Will 核准（真限制：正式環境授權規則）。
- 從停 bot 到放行的整段時間，不得有任何程式寫入資料庫（真限制：切換後 18 那份就停在匯出當下）。
- 新版本與工具都要發布滿 7 天才採用（自訂：repo `AGENTS.md`「供應鏈與依賴」）。
- 完成定義：步驟 1–6 的驗收都有輸出為證；runbook 描述的是 19；舊的 18 資料有刪除條件。

## 前提（核對日 2026-12-24）

- 會改到的既有部署是否在線：**在線**，真錢放貸中。改到正式環境的步驟（1、5）都寫了回滾。
- 正式庫是 18.6、資料庫 3,331 MB、checksums 開、UTF8、`en_US.utf8`（libc）、擴充只有 `plpgsql` 與 `pg_stat_statements`、沒有 GIN／GiST 索引、密碼都是 SCRAM（已確認：唯讀查詢正式庫）。官方列出的 `inet` 索引、`MULE_INTERNAL`、MD5、全文檢索幾項不相容因此都不影響我們。
- Postgres 19.0 於 2026-11-19 發布；`postgres:19-alpine` 映像檔與 Homebrew `postgresql@19` 都已有（已確認：release notes、Docker Hub、`brew info`）。
- 19 的 `max_locks_per_transaction` 預設由 64 變 128、JIT 預設關閉、`io_workers` 換成新參數（已確認：release notes）。我們沒有設定這些參數（已確認：`pg_settings` 沒有非預設值），但效能影響**未量測**，由步驟 3 量。
- 現用的 pgBackRest 2.59.1 只支援到 19beta3；beta4 改了 `pg_control` 版本，2.59.2 起支援 beta4 與 rc（已確認：pgBackRest release notes）。release notes **沒有明寫支援 19 正式版**（未確認，由步驟 2 實測）。
- 資料目錄含大版本：18 在 `/var/lib/postgresql/18/docker`，19 會在 `/var/lib/postgresql/19/docker`，可以放在同一個 volume（預設，可推翻；步驟 2 確認）。
- VM 是 ext4，剩 130 GB（已確認）；空間夠放兩份資料。
- Postgres 18 的社群支援到 2030-11（未確認：依五年慣例推算），所以沒有期限壓力。

**驗收基線：** `dev` 在 `1618db0b` 上 CI 與 Security 必要檢查全綠；單元 5,725 項通過。

## 本階段依賴的不變量

| 不變量 | 依賴它的機制 |
|---|---|
| 切換期間沒有寫入 | `bfx-bot`、`bfx-webapi`、`bfx-deploy.timer`、`bfx-weekly-report.timer`、`bfx-public-site.timer`、一次性研究容器；執行前以 `pg_stat_activity` 為準 |
| ledger 的 append-only 觸發器 | `pg_dump` 先載資料再建觸發器；還原後觸發器總數必須與切換前相同（現在 157 個） |
| 每張表的內容不變 | 步驟 2 的比對腳本；ledger 表的 `deploy/vm/pgbackrest/ledger_digest.py` |
| 角色權限不變 | `bfx_bot`、`bfx_webapi`、`bfx_operator`、`bfx_research` 的 GRANT、`pg_default_acl` 與密碼 |
| 隨時有一份能還原的備份 | `backup.sh`、`status.sh`、`restore_drill.py`、`dr-restore-entrypoint.sh`；切換後第一份完整備份成功之前，靠 18 的資料目錄與切換前的完整備份 |

## 範圍

- 做：升級 pgBackRest；測試、CI、映像檔、還原工具改 19；演練；切換；runbook。
- 不做：採用 19 的新功能；調參數（除非步驟 3 量到變慢）；改備份保留期。
- 延後：刪除 18 的資料目錄與舊映像檔（觸發：切換滿 14 天、19 上一次每月還原演練通過，再由 Will 核准）。

## 步驟

- [ ] **1. 先在 18 上把 pgBackRest 升到 2.60.2**（被擋於：無；2.60.2 於 2026-12-28 滿 7 天）
  - 範圍：修改 `deploy/vm/postgres/Dockerfile` 的版本與 SHA256、`backend/tests/scripts/test_offsite_dr_image.py`；VM 重建 `bfx-postgres:local` 並重啟資料庫。和大版本升級分開，出問題時才分得出是誰造成的。
  - 消費端：`rg -n "PG_BACKREST|pgbackrest.version|2\.59\.1" .`
  - 不能動：Postgres 版本、備份加密與保留設定。
  - 驗收：CI 全綠；`pgbackrest check` 通過；一份 `--type full` 備份成功；`restore_drill.py` 通過。
  - 停止條件：任一項失敗就換回舊映像檔（重建前先另外加 tag 保留）。
  - 需要人做的事：核准一次約數分鐘的資料庫重啟（bot 先停）。
- [ ] **2. 用正式資料的副本實測轉換**（被擋於：1、D1）
  - 範圍：新增 `deploy/vm/postgres/compare_clusters.py`：對兩個資料庫列出每張表的筆數與內容摘要、序列值、觸發器、約束、索引、函式、GRANT 與預設權限，任何差異就 exit 1。在隔離的容器與 volume 還原最新備份到 18，照 D1 選的做法轉成 19，再跑比對，並記錄每一段時間。同時確認 2.60.2 能對 19.0 做 `stanza-create`、完整備份與還原（用本機測試 repo，不碰 R2）。
  - 消費端：無（新工具）；步驟 3、5 會用它。
  - 不能動：正式容器、正式 volume、R2 上的 `bfx` stanza。
  - 驗收：比對 exit 0；在 19 副本改一列、刪一個觸發器、收回一個 GRANT，三種情況各自讓比對 exit 1。
  - 停止條件：pgBackRest 對 19.0 備份或還原失敗，整個計畫停下等新版；比對有無法解釋的差異。
- [ ] **3. 程式與測試在 19 上跑**（被擋於：2）
  - 範圍：本步驟的改動放在同一個分支，**步驟 5 切換當天才合進 `main`**。修改 `deploy/vm/postgres/Dockerfile` 的兩個 `FROM` 與 base-digest label、`backend/tests/pg_local.py`、`backend/tests/test_pg_local.py`、`backend/tests/conftest.py`、`deploy/vm/postgres/dr-restore-entrypoint.sh`、`deploy/vm/pgbackrest/pgbackrest.conf`、`.github/workflows/ci.yml` 與相關測試；`.github/actions/postgres-18` 改名為 `postgres-19`；修改 `AGENTS.md`、`docs/runbooks/offsite-dr.md`、`docs/runbooks/deploy.md`。
  - 消費端：`rg -n "postgresql/18|postgresql@18|postgres:18|postgres-18|postgresql-18|PG18|\\\$root/18" . -g '!docs/plans' -g '!docs/adr'`
  - 不能動：migration 內容、schema。
  - 驗收：CI 全綠；`alembic check` 無差異；上面的搜尋只剩刻意保留的歷史說明；在步驟 2 的 19 副本上，對帳、每週報告與營運 UI 的主要查詢用 `EXPLAIN (ANALYZE)` 與 18 副本比較，慢超過 1.5 倍的逐一說明。
  - 停止條件：有測試只在 19 失敗而原因不明。
- [ ] **4. 完整演練切換與退回**（被擋於：2、3）
  - 範圍：新增 `docs/runbooks/postgres-major-upgrade.md`，把步驟 5 寫成逐條指令；在 VM 的隔離容器照著做一次，再演練退回 18 一次。
  - 不能動：正式容器與 R2。
  - 驗收：兩次演練的指令輸出與總時間；停機時間的估計值來自這裡。
  - 停止條件：演練的停機超過 30 分鐘（自訂門檻，擬稿時定，可推翻），回來重看 D1。
- [ ] **5. 正式切換**（被擋於：4、D2，以及 Will 當天核准）
  - 範圍，依序：
    1. 確認 CI 綠燈、當天備份成功；停 `bfx-deploy.timer` 與所有備份、報告、狀態 timer。
    2. 停 bot 與 webapi；確認 `pg_stat_activity` 沒有其他連線；跑一份 18 的完整備份。
    3. 停 18；資料目錄保留不動，18 的映像檔另外加 tag。
    4. 照 runbook 轉成 19，只開本機連線，跑 `compare_clusters.py`。
    5. 換上 19 的 `pgbackrest.conf`，跑 `stanza-upgrade`、`check`，再跑一份完整備份。
    6. 合併步驟 3 的 PR，由 `bfx-deploy` 部署並啟動 bot；確認對帳 `conserved`。
    7. 恢復所有 timer。
  - 不能動：交易狀態與資金政策。掛在交易所的單不撤，恢復後由對帳處理，跟一般發版相同。
  - 驗收：比對 exit 0；完整備份成功；連續 3 次對帳 `conserved`；營運 UI 開得起來；備份檢查 timer 綠燈。
  - **回滾**：第 6 點啟動 bot 之前，停 19、換回 18 的映像檔與設定、啟動 18，不會遺失資料；若已跑過 `stanza-upgrade`，退回後要對 18 再跑一次並重做完整備份（步驟 4 演練）。**bot 在 19 上寫入之後就不能退回**：18 那份沒有新的資金紀錄，只能往前修，或用 19 的備份還原。
  - 停止條件：比對有任何差異、備份失敗，或停機超過演練時間的 2 倍，就在啟動 bot 前退回。
  - 需要人做的事：Will 核准日期與切換。
- [ ] **6. 收尾**（被擋於：5）
  - 範圍：在 19 上跑一次正式的還原演練；獨立設計審查；確認 `compare_clusters.py` 的測試在 CI；延後項搬回主清單；寫 ADR。
  - 驗收：還原演練報告通過；消費端搜尋沒有殘留；完成定義逐項附輸出。

## 決定

- **D1 用什麼方法轉換資料**（狀態：未決；擋住步驟 2；需要的事實：步驟 2 的實測時間）
  - A：匯出再匯入（`pg_dump`／`pg_restore`，角色用 `pg_dumpall --globals-only`）——原本的 18 完全不動，索引全部重建，映像檔不必同時裝兩個版本；停機時間隨資料量增加，3.3 GB 推測在數分鐘內（未量測）。（建議）
  - B：`pg_upgrade --copy`——大資料庫的常見做法，較快；要另做一個同時有 18 與 19 執行檔的映像檔，只為用一次。
  - C：邏輯複寫（兩邊同步後切換）——停機最短；序列與 schema 要另外處理，對單機、能停幾分鐘的系統太複雜。
- **D2 什麼時候切換**（狀態：未決；擋住步驟 5；需要的事實：無）
  - A：等 19.1 發布滿 7 天再切換，步驟 1–4 先做——避開新大版本第一批錯誤；依官方每季小版本的慣例，大約在 2027 年 2 月（未確認）。（建議）
  - B：步驟 4 一過就用 19.0 切換——快約兩個月；目前沒有哪項需求要靠 19 才能做到。

拍板順序：D1 與 D2 互不相依，可以現在一起拍；D1 若被步驟 2 或 4 的實測推翻，再回來改。

## 進度

狀態值：未開始／進行中／程式完成待驗收／完成。

| 步驟 | 狀態 | 已跑的驗收 | 未跑的驗收與原因 | commit |
|---|---|---|---|---|
| 1 pgBackRest 2.60.2 | 未開始 | | | |
| 2 副本實測轉換 | 未開始 | | | |
| 3 程式與測試改 19 | 未開始 | | | |
| 4 演練 | 未開始 | | | |
| 5 正式切換 | 未開始 | | | |
| 6 收尾 | 未開始 | | | |

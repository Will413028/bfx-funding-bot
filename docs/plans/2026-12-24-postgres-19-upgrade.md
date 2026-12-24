# 正式資料庫 Postgres 18 升級到 19

**Goal：** `bfx-postgres` 跑 Postgres 19，資料與切換前逐表相同，備份與還原演練在 19 上通過，本機測試與 CI 也跑 19。步驟 6 的驗收全過才算完成。

**上層：** 見本機個人脈絡檔；沒有主計畫，下面的「全域約束與完成定義」暫代。

**附件：** 無。現況數字寫在「前提」，附來源。

## 全域約束與完成定義（暫代主計畫）

- **切換當天不合併、不部署。** 18 與 19 都要用的程式先在一般發版上線；切換只換資料庫容器（真限制：`bfx-deploy` 會寫 `deployments` 表，碰到 DR 路徑還會先跑最長 7,500 秒的還原測試，放進停機裡就不能乾淨退回）。
- 測試的 Postgres 大版本必須是正式環境會跑的版本；切換前後的過渡期 CI 兩個版本都跑（真限制：`backend/tests/pg_local.py` 拒絕其他版本）。
- 正式資料庫的停機、切換與刪除舊資料，每次執行前都要 Will 核准（真限制：正式環境授權規則）。
- 從停 bot 到放行的整段時間，不得有任何程式寫入資料庫（真限制：切換後 18 那份就停在匯出當下）。
- 新版本與工具都要發布滿 7 天才採用（自訂：repo `AGENTS.md`「供應鏈與依賴」）。
- 完成定義：步驟 1–6 的驗收都有輸出為證；runbook 描述的是 19；舊的 18 資料有刪除條件。

## 前提（核對日 2026-12-24；步驟 2 實測後更新 2026-12-25）

- 會改到的既有部署是否在線：**在線**，真錢放貸中。改到正式環境的步驟（1、3、5）都寫了回滾。
- 正式庫是 18.6、資料庫 3,331 MB、checksums 開、UTF8、`en_US.utf8`（libc）、擴充只有 `plpgsql` 與 `pg_stat_statements`、沒有 GIN／GiST 索引、密碼都是 SCRAM（已確認：唯讀查詢正式庫）。官方列出的 `inet` 索引、`MULE_INTERNAL`、MD5、全文檢索幾項不相容因此都不影響我們。
- Postgres 19.0 於 2026-11-19 發布；`postgres:19-alpine` 映像檔與 Homebrew `postgresql@19` 都已有（已確認：release notes、Docker Hub、`brew info`）。
- 19 的 `max_locks_per_transaction` 預設由 64 變 128、JIT 預設關閉、`io_workers` 換成新參數（已確認：release notes）。我們沒有設定這些參數（已確認：`pg_settings` 沒有非預設值），但效能影響**未量測**，由步驟 2 量。
- 現用的 pgBackRest 2.59.1 只支援到 19beta3；beta4 改了 `pg_control` 版本，2.59.2 起支援 beta4 與 rc（已確認：pgBackRest release notes）。release notes 沒有明寫支援 19 正式版；**2.60.1（2026-11-16 發布）對 19.0 的 `stanza-upgrade`、`check`、完整備份與還原都實測成功**（步驟 2），所以採用 2.60.1，不等 2.60.2。
- 資料目錄含大版本：18 在 `/var/lib/postgresql/18/docker`，19 會在 `/var/lib/postgresql/19/docker`，但**不能放在同一個 volume**：官方映像檔看到 volume 裡有 18 的資料就拒絕初始化 19（步驟 2 實測）。19 用自己的 volume，由 `.env` 的 `BFX_PG_VOLUME` 指定。
- 資料庫層的設定要另外帶過去：`PUBLIC` 的 CONNECT 已被收回、四個角色各自授予（已確認：`docs/runbooks/fresh-host-setup.md`）；`pg_dumpall --globals-only` 不含這些，要用 `pg_dump --create`。
- 還原演練比對映像檔 label 的寫死值（`deploy/vm/pgbackrest/evidence.py` 的 `_IMAGE_LABELS`），而且直接用 VM 上的 `bfx-postgres:local`（`docker-compose.dr.yml`）；所以映像檔與 release 的 label 不一致時，還原演練與碰到 DR 路徑的部署都會失敗（已確認：讀程式）。
- 資料服務的 compose 與 `pgbackrest.conf` 來自 VM 的手動 checkout，不由 `bfx-deploy` 更新（已確認：`docs/runbooks/deploy.md`）。
- VM 是 ext4，剩 130 GB（已確認）；空間夠放兩份資料。
- Postgres 18 的社群支援到 2030-11（未確認：依五年慣例推算），所以沒有期限壓力。

**驗收基線：** `dev` 在 `1618db0b` 上 CI 與 Security 必要檢查全綠；單元 5,725 項通過。

## 本階段依賴的不變量

| 不變量 | 依賴它的機制 |
|---|---|
| 切換期間沒有寫入 | `bfx-bot`、`bfx-webapi`、`bfx-deploy.timer`、`bfx-weekly-report.timer`、`bfx-public-site.timer`、手動執行的 `bfx-deploy`、一次性研究容器；執行前以 `pg_stat_activity` 為準 |
| ledger 的 append-only 觸發器 | `pg_dump` 先載資料再建觸發器；還原後觸發器總數必須與切換前相同（現在 157 個） |
| 每張表的內容不變 | 步驟 2 的比對腳本；ledger 表的 `deploy/vm/pgbackrest/ledger_digest.py` |
| 角色權限不變 | `bfx_bot`、`bfx_webapi`、`bfx_operator`、`bfx_research` 的 GRANT、`pg_default_acl` 與密碼 |
| 隨時有一份能還原的備份 | `backup.sh`、`status.sh`、`restore_drill.py`、`dr-restore-entrypoint.sh`；切換後第一份完整備份成功之前，靠 18 的資料目錄與切換前的完整備份 |

## 範圍

- 做：升級 pgBackRest；測試、CI、映像檔、還原工具改 19；演練；切換；runbook。
- 不做：採用 19 的新功能；調參數（除非步驟 2 量到變慢）；改備份保留期。
- 延後：刪除 18 的資料目錄、舊映像檔與還原 18 備份的程式（觸發：切換滿 14 天、19 上一次每月還原演練通過，再由 Will 核准）。

## 步驟

- [x] **1. pgBackRest 升級**：併入步驟 3（2026-12-25）。兩者都要在 18 上換一次映像檔並重啟資料庫，2.60.1 也已滿冷卻期，合成一次就好；代價是出問題時要多分辨一個來源，由步驟 2 在 18 上單獨驗過 2.60.1 還原 2.59.1 的正式備份來抵銷。
- [x] **2. 用正式資料的副本實測轉換**（被擋於：無；D1 先照建議的 A 做，結果用來確認 D1）
  - 範圍：新增 `deploy/vm/postgres/compare_clusters.py`：對兩個資料庫列出每張表的筆數與內容摘要、序列值、觸發器、約束、索引、函式、schema 與物件的 GRANT、預設權限、角色與成員關係，以及資料庫本身的擁有者、CONNECT 權限、編碼、locale 與設定，任何差異就 exit 1。在隔離的容器與 volume 還原最新備份到 18，轉成 19 後跑 `ANALYZE`，再跑比對，並記錄每一段時間。同時確認 2.60.1 能對 19.0 做 `stanza-create`、`stanza-upgrade`、完整備份與還原（用本機測試 repo，不碰 R2）。
  - 消費端：無（新工具）；步驟 4、5 會用它。
  - 不能動：正式容器、正式 volume、R2 上的 `bfx` stanza。
  - 驗收：比對 exit 0；在 19 副本改一列、刪一個觸發器、收回一個 GRANT、把 CONNECT 還給 `PUBLIC`，四種情況各自讓比對 exit 1。同一批副本上，對帳、每週報告與營運 UI 的主要查詢用 `EXPLAIN (ANALYZE)` 比較，慢超過 1.5 倍的逐一說明。
  - 停止條件：pgBackRest 對 19.0 備份或還原失敗，整個計畫停下等新版；比對有無法解釋的差異。
- [x] **3. 工具與 CI 同時支援 18 與 19，用一般發版上線**（被擋於：2）
  - 範圍：正式資料庫這時仍是 18。
    - 映像檔：`deploy/vm/postgres/Dockerfile` 由 build 參數 `PG_MAJOR` 選 18 或 19，各自釘 digest；pgBackRest 2.60.1；映像檔自己帶 `PGBACKREST_PG1_PATH`，所以 `pgbackrest.conf` 只要一份。tag 是 `bfx-postgres:18` 與 `bfx-postgres:19`；舊的 `bfx-postgres:local` 保留到步驟 6，退回舊 release 時要用。
    - compose：`docker-compose.bot.yml` 用 `BFX_PG_MAJOR` 選映像檔、`BFX_PG_VOLUME` 選 volume（external，名稱錯就報錯）。**兩個變數都沒有預設值，沒設就報錯**，值存在 VM checkout 的 `.env`（compose 自動讀，不進版控）；否則切換後漏設一次就會啟動停在切換當下的 18 資料，bot 會接著寫進去。
    - 還原工具：`restore_drill.py` 直接用正式容器當下的映像檔還原，大版本與 label 自然一致；還原 18 時期的備份時用 `--postgres-image` 明確指定 18；`evidence.py` 接受兩個釘死的 base digest。
    - 轉換與比對：`deploy/vm/postgres/upgrade.sh`、`compare_clusters.py`。
    - 測試：`backend/tests/pg_local.py`、`backend/tests/test_pg_local.py`、`backend/tests/conftest.py`、`test_offsite_dr_*.py`、`test_dr_restore_entrypoint.py`；CI 的整合測試兩個版本都跑，`.github/actions/postgres-18` 改名為 `postgres` 並接受版本參數。
    - 文件：`AGENTS.md`、`README.md`、`backend/ARCHITECTURE.md`、`docs/runbooks/offsite-dr.md`、`docs/runbooks/deploy.md`（含「套用資料服務的 compose 變更」的指令）。
  - 上線順序（必須連著做）：停 `bfx-deploy.timer` → 合進 `main`，等 `release.yml` 推完映像檔並核對 revision → VM checkout 拉到該 commit、寫 `.env`、建 `bfx-postgres:18` 與 `:19` → 停 bot 後用新映像檔重啟 18 → `pgbackrest check` → 啟動 bot → 手動跑一次 `bfx-deploy`（它會用新映像檔跑還原測試）→ 恢復 timer。
  - 消費端：`rg -n --hidden -g '!.git' -g '!docs/plans' -g '!docs/adr' -g '!docs/incidents' "postgresql/18|postgresql@18|postgres:18|postgres-18|postgresql-18|PG18|pg18|PostgreSQL 18|Postgres 18|root/18|bfx-postgres:local|d3e1620b530c" .`（現在含 `ci.yml`、`capital-rules.yml`、`mutation-kill-matrix.yml`、`backend/scripts/migration_ddl.py`、`capital_mutation_gate.py`）
  - 不能動：migration 內容、schema、正式資料庫的大版本。
  - 驗收：CI 在兩個版本都全綠；`alembic check` 在兩個版本都無差異；上線後 `restore_drill.py` 對 18 的正式備份通過；未列入的 base digest 要被拒絕；`.env` 沒有 `BFX_PG_MAJOR` 或 `BFX_PG_VOLUME` 時 compose 要報錯，有的話在新的 shell 跑 dry-run 要選到 18。
  - 停止條件：有測試只在 19 失敗而原因不明。
  - 回滾：checkout 退回前一個 commit，用 `bfx-postgres:local` 重新啟動資料庫，再 revert 並部署；資料目錄沒有變。
  - 需要人做的事：核准一次約數分鐘的資料庫重啟（換映像檔）。
- [x] **4. 完整演練切換與退回**（被擋於：2；映像檔與步驟 3 上線的內容相同時，可以在步驟 3 上線前先做）
  - 範圍：新增 `docs/runbooks/postgres-major-upgrade.md`，把步驟 5 寫成逐條指令；用**切換要用的那個映像檔**，在 VM 的隔離容器照著做一次，再演練退回 18 一次，包括 `stanza-upgrade` 之後的退回；並用新的還原 entrypoint 與 19 的設定檔，從本機測試 repo 還原一份 19 備份。
  - 不能動：正式容器與 R2。
  - 驗收：19 的備份還原後比對 exit 0；兩次演練的指令輸出與總時間；停機時間的估計值來自這裡，含備份時間。
  - 停止條件：演練的停機超過 30 分鐘（自訂門檻，擬稿時定，可推翻），回來重看 D1。
- [x] **5. 正式切換**（被擋於：4，以及 Will 當天核准）
  - 範圍，依序；bot 與 webapi 全程用原本的 release，不合併、不部署：
    1. 確認當天備份成功；停 `bfx-deploy.timer` 與所有備份、報告、狀態 timer；確認沒有正在跑的部署。
    2. 停 bot 與 webapi；確認 `pg_stat_activity` 沒有其他連線；跑一份 18 的差異備份（完整備份在停機前先跑好，縮短停機）。
    3. 停 18；資料目錄與 `bfx-postgres:18` 都保留不動。
    4. 照 runbook 轉成 19，只開本機連線，跑 `ANALYZE` 與 `compare_clusters.py`。
    5. 把 VM checkout 的 `.env` 改成 `BFX_PG_MAJOR=19` 與 19 的 volume，在新的 shell 跑 dry-run 確認選到 19，用同一個 commit 的 compose：先離線跑 `stanza-upgrade`，再啟動 19，跑 `check` 與一份完整備份。
    6. **放行點**：以上全過才啟動原本的 webapi 與 bot 容器；確認對帳 `conserved`。
    7. 立刻跑一次正式的還原演練（從 R2 還原 19 的備份），不等收尾；恢復所有 timer；之後的部署照常進行。
  - 不能動：交易狀態與資金政策。掛在交易所的單不撤，恢復後由對帳處理，跟一般發版相同。
  - 驗收：比對 exit 0；完整備份成功；連續 3 次對帳 `conserved`；19 的正式還原演練通過；營運 UI 開得起來；備份檢查 timer 綠燈。
  - **回滾**：放行點之前，停 19、把 `.env` 改回 18 與原 volume、啟動 18；這段期間沒有任何程式寫入，所以不會遺失資料。若已跑過 `stanza-upgrade`，要對 18 再跑一次並重做完整備份。**放行點之後就不能退回**：18 那份沒有新的資金紀錄，只能往前修，或用 19 的備份還原。
  - 停止條件：比對有任何差異、備份失敗，或停機超過演練時間的 2 倍，就在放行點之前退回。
  - 需要人做的事：Will 核准日期與切換。
- [x] **6. 收尾**（被擋於：5）
  - 範圍：CI、測試與 compose 改為只剩 19，移除 `BFX_PG_MAJOR` 的 18 選項（還原 18 時期備份的能力留到舊資料刪除為止）；獨立設計審查；刪除只為這次切換寫的 `upgrade.sh`、`compare_clusters.py` 與其測試（留在 git 歷史）；延後項搬回主清單；寫 ADR。
  - 驗收：步驟 3 的消費端搜尋只剩還原舊備份需要的 18；完成定義逐項附輸出。

## 決定

- **D1 用什麼方法轉換資料**（狀態：已決 A，2026-12-25；依據：步驟 2 實測全程約 4 分 11 秒，比對 0 差異）
  - A：匯出再匯入（`pg_dump --create`／`pg_restore`，角色用 `pg_dumpall --globals-only`）——原本的 18 完全不動，索引全部重建，映像檔不必同時裝兩個版本；停機時間隨資料量增加，3.3 GB 實測約 4 分鐘。（採用）
  - B：`pg_upgrade --copy`——大資料庫的常見做法，較快；要另做一個同時有 18 與 19 執行檔的映像檔，只為用一次。
  - C：邏輯複寫（兩邊同步後切換）——停機最短；序列與 schema 要另外處理，對單機、能停幾分鐘的系統太複雜。
- **D2 什麼時候切換**（狀態：已決 B，Will 2026-12-25 要求現在切換）
  - A：等 19.1 發布滿 7 天再切換，步驟 1–3 先做——避開新大版本第一批錯誤；官方時程的下次小版本是 2027-02-11，滿 7 天是 02-18。
  - B：步驟 4 一過就用 19.0 切換——快約兩個月；目前沒有哪項需求要靠 19 才能做到。（採用；接受 19.0 尚無小版本修正）

## 進度

狀態值：未開始／進行中／程式完成待驗收／完成。

| 步驟 | 狀態 | 已跑的驗收 | 未跑的驗收與原因 | commit |
|---|---|---|---|---|
| 1 pgBackRest 2.60.1 | 併入 3 | 18 上還原 2.59.1 的正式備份成功（200 秒） | | |
| 2 副本實測轉換 | 完成 | 2026-12-25，正式備份還原的副本：轉換 4 分 11 秒，86 張表、schema 6,069 行、差異 0；改一列、刪觸發器、收回 GRANT、CONNECT 還給 `PUBLIC` 各自 exit 1；19 的備份還原後比對差異 0；正式庫最花時間的 400 條語句有 316 條（占 85% 時間）能比計畫，實跑較重的幾類，最慢 1.27 倍（K 線全序列查詢）。比對只把 5 條 CHECK 的純 AND 括號視為相同（還原會攤平） | 其餘 84 條語句參數型別推不出來，沒有比 | |
| 3 工具與 CI 支援兩版 | 完成 | CI 在 18 與 19 都全綠；發版 #503（`5ad0364d`），18 換新映像檔停機 13 秒，`check` 通過；部署 #544 的 18 正式備份還原測試通過 | | PR #502、#503 |
| 4 演練 | 完成 | 2026-12-25，用步驟 3 的映像檔與 compose 在隔離副本照 runbook 跑：停寫前備份到 19 完整備份結束 321 秒（轉換 245 秒、差異 0），`stanza-upgrade` 後退回 18 用 80 秒，`check` 與完整備份成功；沒有 `.env` 時 compose 報錯 | 備份寫本機測試 repo，正式的 R2 上傳時間沒量 | PR #502 |
| 5 正式切換 | 完成 | 2026-12-24 17:45:15–17:53:01 UTC，停機 7 分 46 秒：轉換 4 分 6 秒，86 張表差異 0；19 的 `check` 與第一份完整備份成功；啟動後連續對帳 `conserved`、錯誤與重啟 0；從 R2 還原 19（168 秒）與切換前的 18 備份都通過 | | |
| 6 收尾 | 完成 | CI 只跑 19；一次性工具已刪；ADR `docs/adr/2026-12-25-postgres-19-by-dump-and-restore.md` | 18 的資料 volume 已於 2026-12-25 經 Will 核准提前刪除；映像檔與 Dockerfile 的 18 延後，條件見 `docs/runbooks/postgres-18-retirement.md` | |

# bfx-funding-bot

Bitfinex 自動放貸 SaaS 平台。

## 專案結構

- `backend/` — Python 3.13 後端（FastAPI + SQLAlchemy 2.0 async + httpx + Alembic）— **active**
- `frontend/` — Next.js 16 前端（static export；build 進 backend image，由 webapi 提供）
- Python 後端曾名 `backend_py/`；舊文件與 SDD 裡的 `backend_py` 指的就是現在的 `backend/`
- `backend/ARCHITECTURE.md` — **後端架構 source of truth**（ledger 資金紀錄：insert-once journal＋已接受的 venue 觀測、command gate、observation cycle 與 reconcile 骨幹、UNKNOWN 結案與 quarantine、deployment reconciler、放貸演算法、DB schema、safety、phases/部署、key invariants；含 mermaid 架構/資料流圖）
- 維運 runbook 在 `docs/runbooks/`；決策紀錄（ADR）：`docs/adr/`；研究報告與 roadmap 另行私下保存，不放在本 repo（`.gitignore` 擋住舊路徑）
- 改架構、資料模型或對外契約前，先查 `docs/adr/`；要推翻既有決策就寫新的 ADR 取代，不改舊的。

## 部署架構

應用程式與資料服務自托於 Oracle Cloud VM（單機 Docker）；外部服務包含 Bitfinex venue、GHCR（image registry）、Cloudflare R2 offsite backup 與 Cloudflare Pages（公開 proof 站，每週由 VM 上傳靜態檔，見 `docs/runbooks/operations.md` §8「公開站」）。

- **應用程式**（bot／webapi，與 tailnet 入口 netns／tailscale）：compose project `bfx-app`（`deploy/vm/docker-compose.app.yml`）。CI（`.github/workflows/release.yml`）在綠燈的 `main` commit 建 arm64 backend image（含前端 static export）推到 GHCR；VM 的 `bfx-deploy` timer 只以 digest 部署，VM 不 build image，部署不改變交易狀態。一次部署的步驟（migration 前停 webapi 與 bot、備份與 restore test、ledger、回滾、通知）見 `docs/runbooks/deploy.md`。
- **資料服務**（Postgres）：compose project `bfx`，`docker-compose.bot.yml`（只有 postgres）。
- Runbook：部署 `docs/runbooks/deploy.md`；交易狀態／包絡／停機／告警 `docs/runbooks/operations.md`；新主機的 DB roles／公開入口／首次安裝工具 `docs/runbooks/fresh-host-setup.md`；研究用一次性容器 `docs/runbooks/research-one-shot-jobs.md`；真錢放貸前的放行關卡 `docs/runbooks/launch-checklist.md`；服務目標 `docs/slo.md`；資安事故 `docs/runbooks/security-incident.md`；Postgres 18 的保留、還原與刪除 `docs/runbooks/postgres-18-retirement.md`；換秘密 `docs/runbooks/secret-rotation.md`（bot／webapi 的秘密是 `/opt/bfx/runtime/secrets/` 下的檔案，見 deploy runbook「秘密檔」）。

| 服務 | 平台 |
|------|------|
| 營運 UI 與 webapi | VM `bfx-webapi`：只聽 `127.0.0.1:8000`，在 holder `bfx-netns` 的 network namespace 裡；唯一入口是 tailnet 節點 `bfx-tailscale` 的 Tailscale Serve（`https://bfx-ops.<tailnet>.ts.net`，只有 tailnet 內、policy 授予 operator capability 的人連得到；實際 host 見 `AGENTS.local.md`，入口說明見 `docs/runbooks/deploy.md`「Tailnet 入口」）。webapi 同時提供前端的 static export |
| Bot | VM `bfx-bot` |
| Database | 自托 Postgres 19（`bfx-postgres`，volume `bfx_pgdata_19`，大版本與 volume 名稱由 VM checkout 的 `.env` 指定；roles：owner、`bfx_bot`、`bfx_webapi`、`bfx_operator`、`bfx_research`） |

- 備份與 DR 見 `docs/runbooks/offsite-dr.md`，定期與背景工作（含每週報告）見 `docs/runbooks/operations.md` §8；systemd unit 在 `deploy/vm/systemd/`，實際啟用與健康狀態須查目標環境。
- 在 prod stack 用 `docker compose run bot` 跑長時間的一次性任務時必加 `--label autoheal=false`，否則約 5 分鐘後被 autoheal 砍掉。
- `pg_stat_activity` 裡長期 idle in transaction、持 advisory lock 的連線是 `core/writer_lock.py` 的 writer lock，不是連線洩漏。

## 指令執行目錄

不同工具必須在正確的目錄下執行：

| 工具 | 執行目錄 | 範例 |
|------|----------|------|
| `pytest`（單元，序列） | `backend/` | `cd backend && uv run pytest -m "not integration"` |
| `pytest`（單元，平行） | `backend/` | `cd backend && uv run pytest -m "not integration" -n auto` |
| `pytest`（整合，平行） | `backend/` | `cd backend && uv run pytest -m integration -n 6 --dist loadfile`（CI 用 `-n 4`） |
| `mypy` / `ruff` | `backend/` | `cd backend && uv run mypy src/ && uv run ruff check` |
| `alembic revision --autogenerate` | `backend/` | `cd backend && uv run alembic revision --autogenerate -m "..."` |
| `alembic upgrade head` | `backend/` | `cd backend && uv run alembic upgrade head` |
| `alembic check` | `backend/` | `cd backend && uv run alembic check`（驗證 metadata 與 DB 無 drift） |

測試資料庫：DB 測試只用本機 PostgreSQL（每個 pytest process／xdist worker 各自啟動一台拋棄式 server，不用 Docker）。需要 binaries：macOS `brew install postgresql@19`（自動找 `/opt/homebrew/opt/postgresql@<major>/bin`，新的優先），其他環境用 `BFX_TEST_PG_BIN` 指向 `bin` 目錄（Linux 為 PGDG `/usr/lib/postgresql/<major>/bin`）；major 必須是 `deploy/vm/postgres/Dockerfile` 會建的版本（`FROM postgres:<major>`；18 只為還原舊備份保留，CI 跑 19），否則測試開始即失敗，不會退回 Docker 或別的版本。標 `docker` 的測試（真實容器、`docker exec psql`）無 Docker daemon 時自動 skip；`BFX_REQUIRE_DOCKER=1`（CI 設定）改為失敗。預設序列執行，`addopts` 沒有 `-n`。

備註：`backend/` 必須 cd 進去才會走 uv 管的 Python 3.13；從 repo root 直接跑會撞 pyenv 3.12 的 sqlalchemy。`.env` 是 repo root 的 symlink（worktree 重建後要 `ln -sf ../.env backend/.env`）。

## 開發規範

### 開發工作流

需求未決或架構取捨先設計討論；多步驟工作先整理計畫。明確且低風險的修正直接實作與受影響驗證；放貸／風控／DB 行為變更補回歸測試並 review。依任務需要選用可用的 skills，仍須遵守架構與驗證要求。

規則：
- 每個功能必須包含單元測試，`cd backend && uv run pytest -m "not integration"` 全過才能 commit
- 純文件修改（runbook、ARCHITECTURE.md 等）不需要走完整工作流

### 營運原則：放貸全自動

- 目標是全自動放貸：掛單、續借、halt 後恢復、幣種切換（cutover）與 canary 都由系統完成。設計、計畫與 runbook 不得把手動 Bitfinex 掛單、手動 Kill／TOTP 之類的人工步驟當成正常流程的一環。
- 做不到自動化時，說明卡在哪裡，並提出自動化的替代方案；不要改成請 operator 手動補上。operator kill（cancel-all）只是緊急控制，不屬於正常流程。

### 測試與品質（強制）

- **行為變更補對應的回歸測試**；純文件改動核對指令、路徑與規格即可，不為文件或格式改動新增機械測試
- **每個事故一份紀錄、一條先紅後綠的回歸測試**：紀錄照 `docs/incidents/TEMPLATE.md` 寫在 `docs/incidents/`；修補 PR 帶的回歸測試要在修補前的 commit 上失敗、修補後通過，證據寫進紀錄
- **suppression 與測試數只往好的方向動**：`backend/quality-ratchet.json` 鎖住各類 suppression（`noqa`、`type: ignore`、`biome-ignore`、skip 等）的數量與 CI 實際執行的測試數，由 CI 的 `Quality ratchet` job 檢查（本機：`cd backend && uv run python scripts/quality_ratchet.py`）；import-linter 的 `ignore_imports` 由 `tests/architecture/test_import_contracts.py` 鎖住。依賴方向與無環的 contract 在 `backend/pyproject.toml`（`[tool.importlinter]`，CI 跑 `cd backend && uv run lint-imports`）：`apps` 在最上層、`core` 不 import `external` 與 `modules`、`external` 不 import `modules`，套件最上層、`apps`、`core`、`modules` 以及 `execution`、`ledger`、`market` 的子模組之間不准有環；`tests/architecture/test_contracts_bite.py` 對每條 contract 在圖的副本植入一個違規，確認它真的會報錯（新增 contract 時一起被檢查）。移除 suppression 要把鎖定值調低；要放寬（多一個 suppression、測試數變少）時，PR 裡要有 commit 帶 `Ratchet-Reason:` trailer，測試數變少還要用 `Removed-Test:` trailer 列出每個被刪的測試
- **設計反模式的 lint**：後端 ruff 另開 `C90`、`PLR09`（複雜度、參數過多）、`FBT`（boolean 位置參數）、`BLE`（`except Exception`）、`S`（安全，`S101` 除外）、`DTZ`（沒時區的 datetime）、`TID251`（`os.environ`／`os.getenv` 只能在 `apps/`、`core/settings.py`、`core/secret_files.py` 讀，其他地方由呼叫端傳入）、`PLW0603`（`global`）；tests、scripts、alembic 的放寬寫在 `backend/pyproject.toml` 的 `per-file-ignores`。啟用時既有違規以 `# noqa: <代碼>` 標記，數量由 quality ratchet 鎖住；新程式碼不加新的 noqa，碰到 baseline 的函式時順手拆掉。前端 Biome 另開 `noExcessiveCognitiveComplexity`、`noFloatingPromises`、`noProcessEnv`（`frontend/src/` 內的環境變數只在 `src/lib/env.ts` 讀；e2e 與 `src/` 外的設定檔不在範圍內），CI 跑 `pnpm knip`（死碼；CSS 引入的套件列在 `knip.config.ts` 的 `ignoreDependencies`）。
- **套用 migration 一律使用 `cd backend && uv run alembic upgrade head`，不可用 MCP 直接執行 SQL**
- 後端架構詳見 `backend/ARCHITECTURE.md`（runtime 架構/資料流/放貸演算法）；測試慣例與 SQLAlchemy/Alembic 工作流以各 module 註解與既有測試為準
- 前端測試指令、架構慣例詳見 `frontend/AGENTS.md`

### 供應鏈與依賴（強制）

- **agent 不自己新增或升級依賴**：先列出套件名稱與版本，確認套件確實存在、不是剛註冊的（看發布時間與下載量），等 owner 同意才裝。Dependabot 的 PR 照常 review；例外是進 `dev` 的 patch 群組（`python-patch`、`npm-patch`、`docker-patch`），由 `.github/workflows/dependabot-auto-merge.yml` 開 auto-merge，gate 全過後自動以 merge commit 合併（進 `dev` 不部署）。
- **冷卻期 7 天**：uv `exclude-newer = "7 days"`（`backend/`、`deploy/vm/ops/` 的 `pyproject.toml`）、pnpm `minimumReleaseAge: 10080`（`frontend/pnpm-workspace.yaml`）、Dependabot `cooldown`。工具本身（uv、pnpm、CI 掃描器）也選發布滿 7 天的版本。
- **版本釘選**：GitHub Actions 用完整 commit SHA、行尾註明版本；Docker base image 釘 digest；pnpm 由 `frontend/package.json` 的 `packageManager` 釘版（CI 與 Dockerfile 都讀它）；uv 版本在 CI（`setup-uv` 的 `version`＋`checksum`）、`backend/Dockerfile` 與 VM 的 `/usr/local/bin/uv` 三處一致，升級時一起改。workflow 預設 `permissions: contents: read`、checkout 一律 `persist-credentials: false`。
- **漏洞修補期限**（依 CVSS）：critical 7 天、high 30 天、medium 90 天、low 180 天。尚未修的已知漏洞列在 `osv-scanner.toml`，`ignoreUntil` 等於期限；過期 CI 失敗。修好就刪條目；延期必須在 commit 訊息寫理由。
- **檢查**（`.github/workflows/security.yml`，PR、`main` 與 `dev` push、每週一排程重掃預設分支 `dev`）：gitleaks（全歷史；已審過的誤報以 fingerprint 列在 `.gitleaksignore`）、actionlint、zizmor（設定 `.github/zizmor.yml`）、osv-scanner（漏洞，加上授權允許清單：清單在 `security.yml` 的 `OSV_LICENSE_ALLOWLIST`，各授權的理由與逐套件覆寫在 `osv-scanner.toml`）；image 的 OS 層由 `.github/workflows/image-os-updates.yml` 檢查（`main` push 時由 `ci.yml` 在 `release` 推完 image 後檢查這次的 `sha-<commit>` image；每週排程與手動觸發由 `security.yml` 檢查最新 release 的 `main` tag；不在 PR 上跑）：image 缺 Debian 已發布的安全更新就失敗，暫時裝不了的列在 `image-os-updates.toml`（`ignoreUntil` 同上的修補期限，過期即失敗；修法是換 `backend/Dockerfile` 的 base digest），OSV 對 image 的完整報告只寫進 job summary、不擋。`ci.yml` 的這個 job 不在 `gate (ci)` 的 `needs` 裡：紅燈代表「該換 base image」，不代表這個 commit 有錯，所以不擋 commit。本機：`gitleaks git --redact .`、`actionlint`、`zizmor .`、`osv-scanner scan source -r --config osv-scanner.toml --licenses="<OSV_LICENSE_ALLOWLIST 的值>" .`（在沒有 `node_modules`／`.venv` 的乾淨 checkout 跑，否則會掃到安裝目錄）。
- **分支模型（branch model）**：日常改動開 PR 進 `dev`（不能直接 push；CI 與 Security 會跑，不建 image、不部署）；`main` 只經 `dev`→`main` 的 PR 以 merge commit 合併（不 squash、不 rebase），合併後 `release.yml` 才建 image、VM 才部署。
- **擋下改動的點**：`main` 由 GitHub ruleset 保護（`refs/heads/main`）：必須走 PR、只允許 merge commit，required checks 只有 `gate (ci)`、`gate (security)` 兩個 gate job（其他 job 經由 gate 間接擋下）；`dev` 的 ruleset 禁刪除與 force push，並要求 `gate (ci)`、`gate (security)` 與 `gate (capital-rules)` 通過（所以改動只能經 PR 進 `dev`，紅燈的 PR 合不進去；`gate (capital-rules)` 每個 PR 都回報，沒改到資金規則時 mutation 不跑、直接通過）。

### Commit 訊息格式

使用 [Conventional Commits](https://www.conventionalcommits.org/)：`<type>(<scope>)?: <subject>`

- type：`feat` `fix` `docs` `style` `refactor` `perf` `test` `build` `ci` `chore` `revert`
- subject：小寫開頭、祈使句、結尾不加句號
- 由 `lefthook.yml` 的 `commit-msg` hook 強制檢查

# bfx-funding-bot 後端架構（Python / backend）

> Bitfinex 自動放貸 bot 的現行後端（`backend/`，Python 3.13）。本文件描述一個**長駐 daemon**：資金紀錄是 PostgreSQL 裡的 **ledger**——bot 自己才知道的事實（attempt、transport outcome、resolution、quarantine）寫進 insert-once journal，venue 的事實（餘額、offer、credit）以**已接受的完整觀測**為準；透過 standing-quote 解耦「訊號決策」與「資金部署」，由 DeploymentReconciler 單一寫入者經 command gate 控制 venue 提交，並以週期性觀測對帳作為正確性骨幹。
>
> Go `backend/` 已封存，本文件完全不涵蓋。所有路徑相對於 `backend/src/bfx_funding_bot/`。

---

## 1. Overview

bfx-funding-bot 在 Bitfinex 的 funding（放貸）市場上自動掛單放貸閒置資金。系統不是「來一根 candle 就送一張單」的反應式 bot，而是把整條 pipeline 拆成兩個解耦的時間軸：

- **訊號層（signal layer）**：每小時 candle boundary 觸發一次，由策略產生「該不該放、用什麼 rate、放幾天」的 **意圖（StandingQuote）**，寫進 in-memory store，**不送單**。
- **部署層（deployment layer）**：每 ~90 秒一次，先跑 observation cycle（REST 讀 venue，被接受才繼續），再在 ledger 的 `spendable` 內、依各 cell 的 `max_new_offer` 決定新 offer 金額，套用 safety chain 後才送單。

核心架構原則：

1. **真相按事實擁有者切分**：bot 事實（送單前的 attempt、transport outcome、UNKNOWN 的 resolution、quarantine）寫進 DB trigger 強制 insert-once 的 journal 表；venue 事實（wallet、offer、credit）的權威是被接受的完整觀測，venue offer／credit 鏡像在接受的同一 transaction 直接 upsert。資金是 `f(最新 accepted basis, basis 之後的 attempts, 未解 uncertainty, applied policy)` 的純函式，沒有由 log 投影出來的授權狀態。
2. **訊號 / 部署解耦（standing quote）**：rate 決策在 1h 尺度上穩定，資金分配在 90s 尺度上靈敏；StandingQuote 以 ~65 分鐘 TTL 橋接兩者。
3. **單一寫入者曝險（single-writer exposure）**：`DeploymentReconciler` 是 venue 提交的唯一寫入者；訊號層不送單。
4. **Reconcile 即正確性骨幹（reconcile-as-correctness-backbone）**：venue（透過 REST）是曝險真相的權威來源；90s 週期的觀測 cycle 保證 ledger 收斂。WebSocket 只產生 venue hint（要求提早 reconcile），不寫任何資金狀態。

部署形態：單一長駐 daemon，外層 `asyncio.TaskGroup` 並排兩半：市場資料（`apps/runtime/market_data.py` 的 `MarketDataRuntime`：candle WS 錄製、重連 REST gap-fill、candle writer、WS freshness、book snapshot，各有自己的 TaskGroup，**在 boot-wait 與憑證恢復模式之前就啟動**，所以帳戶不健康時研究資料照錄）與帳戶（帳戶自己的 funding book feed 與 `ws_data` poll 先起、**也在 boot 之前**，旁邊跑 boot → 恢復模式或交易 TaskGroup；boot 前的 feed 失敗算 public data 失敗、fatal，不算 refused boot）；R9d 會把市場資料拆成獨立行程。全 stack 自托於單一 Oracle Cloud VM（下稱 `<vm-host>`；docker compose：`bfx-bot`/`bfx-webapi`/`bfx-netns`/`bfx-tailscale`/`bfx-postgres`(PG 18)）。Koyeb/Neon/Upstash 為歷史平台（2026-05-31 Koyeb cutover、2026-06-23 Neon/Vercel 歸零）。

### Web API identity (9d-5) and Halt 1 identity

webapi 只聽 `127.0.0.1:8000`，在 tailnet 節點的 network namespace 裡，唯一的 client
是 Tailscale Serve。Serve 會覆寫 client 自送的 `Tailscale-*` header，並轉送 tailnet
policy 授予呼叫者的 app capability（`AcceptAppCaps`）。所有 private `/api/v1` route
經 `core/auth.require_operator`：`Tailscale-App-Capabilities` 裡必須有
`github.com/Will413028/bfx-funding-bot/cap/operator`，且其 `user_id` 等於
`BFX_OPERATOR_TAILNET_USER_ID`，否則 401；principal 的鍵就是這個 tailnet user ID
（membership 的 `user_id`）。`IngressSettings`（operator 的 tailnet user ID、
`BFX_WEBAPI_ALLOWED_HOSTS`、`BFX_FE_SENTRY_DSN`）在 lifespan 建一次、缺任一值就拒絕
開機，不看 `BFX_PHASE`。`modules/api/ingress.py` 擋 `Host` 不在 allowlist（400）、
跨站或非同源的寫入（403）、非 JSON 的寫入（415），提供前端 static export（hash 型
CSP）與 `/fe-events` Sentry tunnel；沒有 `/docs`、`/openapi.json`。

Halt 1 後，money-domain 的 aggregate root 是 immutable
`ExchangeAccount.id`（UUID），不是登入 user、credential row 或 process-global
realm。private account routes 必須使用
`/api/v1/exchange-accounts/{exchange_account_id}/...`，dependency 依序驗證
operator identity、UUID path、membership/lifecycle，再進入 handler；不存在的帳號與
沒有 membership 的帳號都回 non-enumerating 404。daemon 只接受
`BFX_EXCHANGE_ACCOUNT_ID`，啟動時載入 active account、credential 與 config
draft；缺少、未知、retired 或 halted account 都 fail closed。

**API 契約（9k）**：後端的 pydantic response model 是 `/api/v1` 回應形狀的唯一來源。每個
JSON route 宣告回應型別（`modules/api/schemas.py` 的 `Envelope[T]` 包成 `{"data": ...}`；
executions 另帶 `pagination`）；多數欄位用 `serialization_alias` 輸出 camelCase，
trading-control 與 funding-status 維持 snake_case。值域封閉的欄位是 `Literal`，有 domain
型別就直接用（`TradingAction`、`RequestState`、`AccountRole`、ledger 的 `OfferState`／
`UncertaintyState`／`UncertaintyKind` 等；`UNCERTAINTY_KINDS` 由 mypy 綁到 `UncertaintyKind`）；只有常數或 DB CHECK constraint 的，由
`tests/modules/api/test_literal_sources.py` 逐欄位綁到來源（每個 response `Literal` 都要登記），
`tests/integration/test_api_literal_checks.py` 再與 migrate 後的 CHECK 比對，來源單邊改動就失敗。
值域外的值讓回應 500（`schemas.install_response_shape_handler`：記 route、model 與欄位路徑，
不記值，回 `response_shape_mismatch`；FastAPI 自己的 `ResponseValidationError` 同樣處理），不送到 console；uncertainties 的讀取照 `_rendered`
回 503。config draft 的 GET 不因存檔與現行 `StrategyConfigBody` 不符而失敗：`config` 為 null、
`configError` 為 `config_unreadable`（只記欄位名），console 仍看得到草稿並可覆寫。`funding-status` 只在 daemon 的 `/admin/trading-status` 與
`/admin/dry-evaluate` 符合 `FundingStatus` 時轉送（console 讀的欄位有型別，其餘照原樣
轉送）；形狀不符時記下欄位路徑（不含值），回 503，和 daemon 連不到的情況一樣。prod 不提供
`/openapi.json`；`scripts/dump_openapi.py` 離線以 `app.openapi()` 寫出 commit 進 repo 的
`backend/openapi.json`，前端用 openapi-typescript 從它產生 `frontend/src/types/api.gen.ts`
（`pnpm gen:api`）。CI 的 Frontend job 重新產生兩者，有差異就失敗；回應形狀由
`tests/modules/api/test_response_contract.py` 對 `golden/responses.json` 逐 route 比對。

`account_id` text 欄位在 Halt 1 contract migration 後只保留為 immutable
legacy/audit provenance；新讀寫的 owner/filter 是 `exchange_account_id`。credentials
的 AEAD AAD 一律是 canonical UUID，絕不使用 user id 或舊 realm。

FastAPI 的 process liveness 與 database readiness 是兩個獨立契約：

- `GET /health`：process 仍能服務 request 時永遠回 `200 {"status":"ok"}`，不做 DB probe。因此 DB 初始化失敗後 lifespan 保留 app serving，liveness 仍可用。
- `GET /ready`：僅在 `app.state.session_factory` 存在、以獨立 read-only session 成功執行 `SELECT 1`，且 `alembic_version` 的 revision set 與 image 內 `alembic.ini` migration graph 的所有 head 完全相等時回 `200 {"status":"ready","checks":{"database":"ok"}}`。factory 缺失、migration table 缺失／空值／stale／多餘 head、SQLAlchemy/timeout/socket error 或 migration graph 無法讀取，均回 `503 {"status":"not_ready","checks":{"database":"failed"}}`，不洩漏 connection string。probe session 一律關閉、不 commit application data；timeout 由 `BFX_READINESS_TIMEOUT_SECONDS` 控制，預設 2.0 秒，最大固定為 10 秒（超過時 clamp）。

---

## 2. Layered Architecture

```mermaid
graph TD
    BFX[Bitfinex REST + WebSocket]

    subgraph signal["訊號 / 策略層 (1h boundary)"]
        SCHED[Scheduler]
        SE[SignalEngine.process_candle]
        REG[StrategyRegistry / build_strategy_at_boundary]
        DIV[DivergenceReporter]
    end

    SQ[(StandingQuoteStore<br/>in-memory, TTL 65min)]

    subgraph deploy["部署層 (90s reconcile)"]
        PR[PeriodicReconcile]
        CYC[LedgerCycleEffects<br/>wraps the ledger observation cycle]
        DR[DeploymentReconciler.deploy]
        SAFE[SafetyGuardChain]
    end

    subgraph exec["執行 middleware (single-writer)"]
        MW[Metrics / Heartbeat middleware]
        GATE[AccountCommandGate<br/>via ReservationEmittingMiddleware]
        LX[venue executor]
    end

    subgraph ledger["Ledger (PostgreSQL)"]
        CAP[CapitalAuthority<br/>basis + tail + policy]
        JNL[(attempt / outcome /<br/>resolution / quarantine journals)]
        OBS[(observations +<br/>accepted_capital_basis)]
        MIR[(venue offer / credit mirror)]
    end

    WS[BitfinexLiveWSDispatcher]
    HINT[LedgerVenueHintSink]
    RS[ResyncChannel]
    BUS[DomainEventBus<br/>notices after commit]
    OPS[Operator request workers]

    SCHED --> SE --> REG
    SE --> DIV
    SE --> SQ

    PR --> CYC
    CYC -->|two REST reads| BFX
    CYC --> OBS
    CYC --> MIR
    CYC --> JNL
    PR --> DR
    DR --> SQ
    DR --> CAP
    DR --> SAFE
    SAFE --> MW --> GATE --> LX --> BFX
    GATE --> JNL
    CAP --> OBS
    CAP --> JNL
    OPS --> JNL

    BFX -.WS frames.-> WS --> HINT
    HINT --> RS
    WS -.reconnect or seq gap.-> RS
    RS --> PR
    GATE --> BUS
    CYC --> BUS
    HINT --> BUS
```

依賴方向重點：訊號層**只寫** StandingQuoteStore；部署層在每個被接受的觀測 cycle 之後**讀** quote 與 capital authority（最新 accepted basis＋其後的 attempts＋policy）才提交；送單唯一經 command gate，attempt 與 outcome 寫進 journal；venue 事實只由觀測 cycle 寫入。WS 與 venue hint 只要求提早 reconcile；bus 只在寫入 commit 之後發通知，永遠不是資金來源。

---

## 3. Data Flow

### 3a. 1h Boundary Path（訊號 → StandingQuote）

```mermaid
sequenceDiagram
    participant SCH as Scheduler
    participant SE as SignalEngine
    participant ST as Strategy (live instance)
    participant DIV as DivergenceReporter
    participant SQ as StandingQuoteStore
    participant DG as DiagnosticsSink

    Note over SCH: now >= next_candle_close_mts + buffer_s
    SCH->>SE: process_candle(cell, candle)
    SE->>ST: ExtractedSignal.extract → observe(candle) + decide(candle)
    ST-->>SE: LendDecision{rate=close, period_days=2} or None
    SE->>DIV: check() → rebuild via build_strategy_at_boundary (LOCF, history[:-1])
    DIV-->>SE: None | divergence_detail (direction flip)
    SE->>DG: emit SIGNAL (+ SIGNAL_DIVERGENCE warn) + DECISION (durable)
    SE->>SQ: update(StandingQuote{cell_id, POST/SKIP, rate, period, scid, created_at_ms})
    Note over SQ: TTL ~65min — 不送單，僅記錄意圖
```

### 3b. 90s Deployment Path（observation cycle → accepted basis → capital read → safety → command gate）

```mermaid
sequenceDiagram
    participant PR as PeriodicReconcile
    participant CY as Ledger observation cycle
    participant BFX as Bitfinex REST
    participant DB as Ledger tables
    participant DR as DeploymentReconciler
    participant CA as CapitalAuthority
    participant SA as SafetyGuardChain
    participant EG as ExecutionEligibility
    participant GT as AccountCommandGate
    participant EX as venue executor

    Note over PR: 每 ~90s 一 tick（resync 有 min interval debounce）
    PR->>CY: run(scope)
    CY->>DB: txn1 scope lock, close dangling attempts as UNKNOWN, begin query
    CY->>BFX: first read (wallets, offers, credits, history, trades)
    CY->>BFX: confirmation read (active state only)
    CY->>DB: txn2 accept if digests equal and fence holds, mirror upsert, basis, resolve UNKNOWNs
    CY-->>PR: CycleResult(decision)
    Note over CY: LedgerCycleEffects after commit: protection, NAV, notices, alerts
    PR->>DR: deploy(managed live offers) only when accepted
    loop each symbol and cell with an active POST quote
        DR->>CA: read(symbol, cell)
        CA-->>DR: CapitalAvailable(basis token) or CapitalBlocked
        DR->>SA: evaluate(decision)
        DR->>EG: prepare(candidate, book, safety)
        EG->>DB: append execution_decisions READY or BLOCKED
        EG->>GT: submit(ReadyToSubmit) READY only
        GT->>DB: txn scope lock, CAS on basis token, fingerprint check, insert attempt
        GT->>EX: one REST submit, no retry
        EX-->>GT: outcome echoing the ReservationRef
        GT->>DB: insert transport outcome, then publish CommandOutcomeNotice
    end
```

### 3c. Venue hints 與 UNKNOWN 結案

```mermaid
sequenceDiagram
    participant BFX as Bitfinex WS
    participant WS as BitfinexLiveWSDispatcher
    participant HS as LedgerVenueHintSink
    participant RS as ResyncChannel
    participant BUS as DomainEventBus
    participant PR as PeriodicReconcile
    participant CY as Ledger observation cycle

    BFX->>WS: foc or fcc frame
    WS->>HS: offer_closed or credit_closed hint
    HS->>RS: request (5 s leading-edge debounce per kind and venue id)
    HS->>BUS: VenueHintNotification (never capital authority)
    RS-->>PR: wake early
    PR->>CY: run(scope)
    Note over CY: an accepted observation updates mirrors and basis and resolves UNKNOWNs by terms and amount fingerprint
```

WS 與 REST 都不再以 delta 改寫任何資金數字：fill、撤單、credit 結束都等下一個被接受的觀測寫進 mirror 與 basis。WS 只讓那個觀測提早發生；WS 完全靜默時，90s cycle 仍讓 ledger 收斂——這就是「reconcile 即正確性骨幹」的含義。

### 3d. Observation cycle 規則（`ledger/wiring.py::_LedgerObservationCycle`、`execution/periodic_reconcile.py`）

- **兩次觀測、fence 與接受**：cycle 先在 scope lock 下開一個 query（`ledger_observation_query`，記下 command clock 的 `start_revision`）；scope 內有無 outcome 的 attempt 時拒絕開始（`query_admission_refused`）。venue I/O 在 transaction 外：主觀測（wallets、offers、credits／loans、offer history、funding trades）之後，再做一次時間上不重疊、只含 active state 的 confirmation（`execution/venue_observation.py`，兩者共用一個 request budget，保留 confirmation 的配額）。兩者 coverage 完整且 digest 相等才進入接受，否則 `incomplete_or_unequal`、不寫列；這是這個 scope 的最新 query 且 command clock 沒有前進才 `accepted`，否則存成未接受的 observation（`fenced`）。fill 落在 offers 與 credits 兩個 request 之間會把同一筆錢算兩次，兩次相同觀測排除這種假象。
- **接受時同一 transaction 寫入**：observation 與其子表、venue offer／credit mirror、`accepted_capital_basis`（含每 symbol 的 conservation verdict），以及自動 UNKNOWN 結案（`ledger/_internal/resolver.py`）。mirror 區分「本次未見」（`present_in_latest_accepted_snapshot=false`）與「確證終結」（只有 offer：history 有 terminal 列才寫 `terminal_evidence_id`）；已確證終結的 offer id 又出現在 active → quarantine。借款沒有終結證據：對帳以成交紀錄解釋借出，不看借款何時結束（ADR 2026-09-28 的 2026-12-24 修訂），結束時間在每小時同步的 `funding_credit_history`。
- **Grace**：`ledger.BOOT_GRACE_MS`=0、`RUNTIME_GRACE_MS`=120 000。無 outcome 的 attempt 早於 grace 就以 `unknown`（reason `unresolved_at_boot`）結束（`journal.close_dangling`）；同一個 grace 也用在無 provenance 的 venue offer 告警。boot 時持有 writer lock、沒有 in-flight 的 submit，所以 grace 0。
- **Boot（`Daemon._run_boot_recovery`）**：`query_admission_refused` 擲 `BootInvariantError`（grace 0 下所有無 outcome 的 attempt 都已關閉，不應發生）；`fenced`／`incomplete_or_unequal` 記 WARNING、`periodic_reconcile.note_boot(decision)` 並繼續（沒有 accepted basis，交易由 `snapshot_query_pending`／`snapshot_unavailable` 擋下）；`accepted` 繼續。
- **Boot 等待不可達的依賴（`Daemon._boot_until_observed`、`apps/runtime/boot_wait.py`）**：boot observation 因 venue 不可達而失敗（`is_transient_dependency_error`，兩步判斷：先沿整條例外鏈——`__cause__` 與 `__context__`，連 `from None` 隱藏的 context 也看——找明確的拒絕，任何一環是拒絕就不重試、拒絕開機：`FatalError`、`ssl.SSLCertVerificationError`、`PermissionError`、venue 的回答（`BitfinexAPIError` 帶 `["error", CODE, …]` body 且 CODE 不是 rate limit 11010／not ready 11000／maintenance 20060——見 `external/bitfinex/errors.TRANSIENT_VENUE_ERROR_CODES`，Bitfinex 以 HTTP 500 回 `apikey: invalid`、`nonce: small`——或 429 以外的 4xx）。所以 TLS 憑證驗證失敗即使被包成 `httpx.ConnectError`、再包成 status 0 的 `BitfinexAPIError`，仍是拒絕。沒有任何拒絕時，`raise ... from` 鏈上有一環是連不上才算 transient：status 0（transport 錯誤或 deadline）、沒有上述 body 的 429／5xx、連線層 `OSError`（`ConnectionError`、`socket.gaierror`、`TimeoutError`、網路 errno 或無 errno 的 plain `OSError`）、`httpx.TransportError`、`TransientError`、asyncpg 的 `CannotConnectNowError`／`ConnectionDoesNotExistError`、`connection_invalidated` 的 `DBAPIError`；其他一律拒絕開機）時，在 process 內以 1、2、4… 秒、上限 60 秒的 backoff 重試，不退出（退出只會重啟進同一個 outage、crash-loop）；每次記 WARNING，每段等待只發一次 `boot_waiting` 告警。等待期間 TaskGroup 尚未啟動，沒有任何會送單的 task；SIGTERM 設 stop event 即結束等待、乾淨退出。每次重試前以 `WriterLockWatch.check()` 確認仍持有 writer lock（斷線則重取，被別人持有則 `WriterLockLostError` 退出），所以 observation 只以 single writer 身分執行。因此資料庫在 boot observation 時不可達，並不會在這裡等：第一次重試前的 check 重取不到鎖 → `WriterLockLostError`（`daemon_fatal` 與 `boot_refused` 告警）→ 退出一次、container 重啟 → 新的 process 在 `wait_for_database` 等資料庫；這是 single-writer fencing，刻意保留。在這一步於 process 內等待的只有 venue 不可達。venue 拒絕帳戶的 key（10100 或 401／403，見下一條）不結束開機，改進憑證恢復模式；其他失敗（nonce 10114 等拒絕、invariant）照舊拒絕開機。
- **憑證恢復模式（`Daemon._run_credential_recovery`，ADR `2026-10-18-venue-credential-rejection-recovery-mode`）**：分類在 `external/bitfinex/errors.py`：`VenueCredentialRejectedError`（`BitfinexAPIError` 的子類）＝body 的 venue code 為 `ERR_AUTH_FAIL` 10100，或 HTTP 401／403；所有簽名讀取經 `_signed_post` 依此選型別，`credential_rejection(exc)` 沿 `__cause__`／`__context__` 找它（同 boot wait 的走法）。`is_transient_dependency_error` 仍判它非 transient。開機觀測遇到它、或 key 不合規（見下面的權限重查）時 `_boot_until_observed` 回 `CREDENTIAL_REJECTED`，`Daemon.run` 不建立任何交易 task，改跑一個只有 `CredentialRotationWorker`（Bitfinex 才有）、`health_check`、`db_keepalive`、healthz 與 writer lock liveness 的 TaskGroup，外加重試迴圈；不跑 trading control（kill 的 cancel-all 會用被拒的 key、被記成 `failed`，所以 kill 留在佇列，下次以可用的 key 開機才套用並撤單）。狀態：`booted=False`、`/healthz` 200（只看已 beat 的 liveness key，部署閘門判成功）、`/readyz` 503（market data 從未 fresh）、CRITICAL `credential_recovery_mode` 告警一則（dedup 欄位 `account`；`reason` 為 `venue_refused_key` 或 `credential_noncompliant:<原因>`）；worker 收到 `note_credential_recovery()`，照常發佈收件公鑰、套用輪替（仍守 `BOT_SETTLE_WINDOW`），但不以被拒的 key 補 user id。重試迴圈以 60、120、240 秒、之後每 300 秒的 backoff（`credential_recovery_retry_delay_s`），每次先 `WriterLockWatch.check()`，再讀 active 憑證的 `api_key`：與開機載入的不同 → 出口；相同才重跑開機觀測：仍被拒或 venue 不可達 → 繼續等，其他例外 → 往外丟、照舊拒絕開機，成功 → 出口。出口（含輪替 applied 的 worker 重啟）一律是 stop event → `clean_stop`、exit 0 → restart policy 開新 process 正常開機；重試的出口先等到 run（`Daemon.bind_run`，取自 `bot_runs.started_at_ms`；沒有紀錄時從進入恢復模式起算）滿 `BOT_SETTLE_WINDOW`，因為部署進恢復模式時 bfx-deploy 照樣 health wait 與 settle。執行中被拒（只認 `venue_coded`，即 body 帶 10100；不帶 body 的 401／403 可能是閘道頁面，照一般抓取失敗累計）：`PeriodicReconcile._tick` 不把它算成抓取失敗，往外丟（包在別的例外裡時以 `VenueCredentialRejectedError` 重丟），`apps.bot._run_daemon` 的 `except* VenueCredentialRejectedError`（排在 `except* Exception` 之前）發 `daemon_fatal`、記 `fatal`、exit 78，重啟後由開機進恢復模式；讀取被拒的偵測延遲最多一個 reconcile 週期。送單被拒（9g）不等下一個週期：送單結果的分類不變（HTTP 500 帶 10100 仍是 UNKNOWN，command gate 照常耐久寫入，因為被拒的 key 不是「沒掛上」的證據），但 `DeploymentReconciler` 記完這筆 UNKNOWN 後以 `submit_outcomes.key_refused_on_submit` 判出 10100，立刻丟出 `VenueCredentialRejectedError`（不帶 venue 原文，可能回顯憑證），這個 tick 不再送下一筆；`PeriodicReconcile._deploy` 與 `_tick` 共用 `_raise_if_key_refused`（只認 `venue_coded`），讓它穿過「deployment 不打掛骨幹」的 catch，走同一個 exit 78。換上可用的 key 重啟後，這筆 UNKNOWN 由被接受的觀測自動結案（`not_accepted`；venue 從未掛上），不寫 HALTED（`tests/integration/test_submit_key_refused.py`）。**Key 權限重查（9g，`execution/credential_compliance.py`）**：`CredentialCompliance.check` 用輪替驗證的同一條規則檢查現行 key：`permission_error`（只准 funding 寫入，withdraw 等其他寫入一律拒），再比對 `info/user` 與 active 憑證列存下的 `bitfinex_user_id`（沒有 id、或 id 不同都拒）；不合規丟 `CredentialNoncompliantError`，只有格式正確、違反規則的回答才算不合規。venue 的回答（10100、沒回答、任一讀取解析不了的 `BitfinexShapeError`）原樣往外丟。執行中的 key 已被輪替換掉（輪替已 commit、它的重啟還沒結束這個 run：`replaced_by_rotation`）丟 `CredentialSupersededError`，不是對 key 的判決（完全沒有 active 列則是判決 `no_active_credential`：輪替在同一個交易裡換列，沒有 active 列代表 key 被人撤下，bot 停止使用它；執行中 exit 78，重啟時 `load_account_credentials` 讀不到憑證、開機被拒而不進恢復模式，fail closed）：輪替的重啟（`CredentialRotationWorker.committed` 或它的 catch-up 設 stop event、exit 0）才是換 key 的路，重查不自己結束 process；恢復模式的重試迴圈遇到它就進下一輪，由下一輪的 active 憑證比對出口。只接 vault 憑證的 venue（Bitfinex），經共用的 `auth_rest`（同一個 nonce gate）。開機：`Daemon._boot_attempt` 先跑它再跑開機觀測，`_boot_until_observed` 與恢復模式的重試迴圈都跑同一個 attempt（`credential_refusal` 把不合規與被拒都歸成恢復模式），所以不合規的 key 進同一個恢復模式、同一則告警，key 改好（重試通過）或換掉（輪替／active 憑證換了）才出口，不另開停單狀態（ADR 2026-10-18 D11）。執行中：`credential_recheck` sub-task 每 6 小時（`CREDENTIAL_RECHECK_INTERVAL_S`）跑一次，不合規或 venue 帶 10100 拒絕 → 往外丟，`_run_daemon` 的 `except* CredentialNoncompliantError`／`except* VenueCredentialRejectedError`（都排在 `except* Exception` 之前）發 `daemon_fatal`、exit 78，重啟後由開機進恢復模式；其他情況（venue 沒回答、回答解析不了、不帶 body 的 401／403、10114 之類不是 key 的拒絕、`CredentialSupersededError`）→ 300 秒後再查，不停單；連續 `CREDENTIAL_RECHECK_ALERT_AFTER`=12 次（第一次失敗後約 55 分鐘）發一則 WARNING `credential_recheck_failing`（dedup 欄位 `account`、`recovered`），之後一次通過發 `recovered=true`（INFO）並歸零，讓永遠過不了的重查不會無聲停擺。IP 白名單 bot 讀不到（permissions 只有 scope 三欄），是人做的控制（Bitfinex key 設白名單），不在程式裡。`build_daemon` 第一次碰資料庫前同樣以 `wait_for_database`（`SELECT 1`）等資料庫可連線；非 transient 錯誤（密碼、資料庫不存在）照舊走 `_refuse_live_boot`。
- **未接受與失敗**：只有 `accepted` 的 cycle 之後才 deploy。連續未接受 → `HealthTarget.RECONCILE=DEGRADED`，連續數達 `max_consecutive_failures=3` 時發 `reconcile_not_accepted` 告警；下一個 accepted 清除。cycle 擲例外連續 3 次 → `HealthTarget.EXECUTOR=DOWN`，由 `AuthHealthGuard` 擋新單；失敗計數與 DOWN 只在下一個 accepted cycle 清除（fenced／incomplete／refused 不清）。reconcile 迴圈絕不讓例外打掛 daemon。
- **Resync 觸發**：`ResyncChannel` 是唯一的提早 reconcile 入口。authenticated WS（`external/bitfinex/auth_ws.py`）在非首次連線（`reconnect`，含 venue 以 20051/20061 要求重連後的那次）與 SEQ_ALL 序號 gap（`seq_gap`）時要求；ledger hint sink 在 WS `foc`／`fcc` 時要求（每個 `(kind, venue id)` 5 秒 leading-edge 窗口）。多次請求合併成一次，並受 `BFX_RESYNC_MIN_INTERVAL_S`（預設 10 s）debounce。首次連線由 boot cycle 涵蓋。

### 3e. Bot 組裝（`apps/bot_ports.py`）

ledger 是唯一的 capital authority（S1-8）。`capital_authority_epoch` 仍記錄它：每個行程（兩個 venue 的 bot、web API、`scripts/amend_capital_policy.py`）以 `core.authority.require_ledger_authority(session)` 在開機時讀一次，最新 epoch 不是 `ledger`（從未切換或還原到切換前）就拒絕。沒有 legacy 歷史（`event_log` 為空）的資料庫在 migration `b1c2d3e4f5a6`（genesis）直接取得 `ledger` epoch；有歷史的只經 S1-7 switch。`build_capital_ports(...)` 組出 bot 行程每個 consumer 綁定的 ledger adapter（web API 對應 `apps/read_models.build_read_models()`，只用 `ledger.read` 的 builder：operator reads、evidence、execution history 與唯讀的 `PolicyReader`；`ledger.read` 不寫入、不取 scope lock，`_internal` 的寫入者單向 import 它，`control-plane-exposure` 禁 web API 碰 `ledger._internal`、`ledger.wiring`、`core.writer_lock`，ADR 2026-10-19 D6）。

- **Epoch 開機規則（`apps/authority_support.require_ledger_epoch`）**：只讀最新 epoch，不讀 scope、seed observation 或凍結的 legacy 表。bot（兩個 venue 都一樣）除了要求 `ledger`，還要求它的寫入者是 S1-7 switch（actor `ledger_seed:<run>-a<n>`；seed 與 epoch 在同一 transaction 寫入，seed 列 append-only，所以 epoch 在就代表 seed 在）或 genesis migration（actor `migration b1c2d3e4f5a6 genesis`，只在 `event_log` 全空時寫，venue 上原有的 offer 對 ledger 是 foreign）；其他寫入者 → 拒絕（`ledger_epoch_writer_unknown`，fail closed）。不逐 scope 檢查 seed：seed 已不能再跑，逐 scope 的檢查只會擋下切換後才加入的帳戶。它是 bot 開機的第一組檢查之一（schema head、realm 之後，account bootstrap 之前），拒絕走 `_refuse_live_boot`。simulated venue（只在測試）沒有豁免：測試要換最新 epoch 就以這兩個寫入者之一寫入；web API 只讀，只要求 `ledger`。這條規則與 venue 無關（`require_ledger_epoch` 不收 venue 參數，`test_a_simulated_boot_on_an_unsupported_epoch_is_refused[unknown_writer]` 釘住）；restore drill 的 boot check 套用同一條規則（`boot_epoch_writer_unknown`）。
- **Legacy archive（S1-8 D4b，migration `c2d3e4f5a6b7`）**：切換前只有 legacy authority 寫的 12 張表（`event_log`、`event_prefix_hashes`、`projection_heads`、`position_state`、`venue_offer_state`、`venue_credit_state`、`reconcile_observation`、`offer_claims`、`submission_attempts`、`execution_uncertainties`、`capital_snapshot_queries`、`capital_snapshots`；與 `e8f9a0b1c2d3` 凍結的同一組，`tests/architecture/test_legacy_freeze_tables.py`）整張搬到 `legacy_archive` schema（列、索引、sequence 與表間 FK 跟著搬；`uncertainty_resolution_requests.resolved_event_seq` 指向 `event_log` 的 FK 先拆掉；這個欄位與 `reconcile_event_seq` 兩個切換前證據欄位分兩個 release 收掉：`e4f5a6b7c8d9` 撤銷寫入權、`observation_id` NOT NULL、ORM 不再對應；`f5a6b7c8d9e0` 刪除兩欄與提到它們的 CHECK 分支及 request guard 欄位清單），非 owner 的權限全部撤銷（`legacy_archive.manifest` 記列數、內容 SHA-256 與撤銷的權限，downgrade 依此授回）。runtime 只剩 web API 的 archived history 讀 `event_log` 的 8 個欄位（`bfx_webapi`，欄位授權）；bot 不讀也不寫。switch scaffolding 經 `bfx_cutover_reader` 的欄位讀取已由 `d3e4f5a6b7c8`（S1-8 PR-D）撤銷。`e8f9a0b1c2d3` 那個依 epoch、放過 owner 的 freeze 換成與 `release_archive` 相同的 `archive_frozen`：12 張表與 manifest 對任何 role（含 owner）的 INSERT／UPDATE／DELETE／TRUNCATE 一律拒絕，是 REVOKE 之外的第二層；要寫只能明確 DISABLE TRIGGER。終局：dump 到 offsite 後 DROP（trigger：Will 放棄切換前的 History）。
- **`GET /executions`**：`ReadModels.execution_history` 讀 ledger journal（attempt → `RESERVATION_INTENT`，outcome → `RESERVATION_CLAIMED`／`RESERVATION_FAILED`／`SUBMIT_OUTCOME_UNKNOWN`，resolution → `UNCERTAINTY_*`），只取切換 epoch 的 `set_at_ms` 之後的列（seed 複製的 attempt 帶 legacy 時間，不重複），之後接 `legacy_archive.event_log`（`execution.archived_execution_history.ArchivedExecutionHistory`，plan Q4；它自帶只含 8 個授權欄位的 table 宣告，不經 legacy ORM）。cursor 與 `eventKey` 都是不透明字串（ADR 2026-10-02 D4）。`cid` 只有 archive 的列才有值，journal 的列一律為 null。fill 與 credit 結束不是 journal 事實，watermark 之後取自 venue 歷史，沿用 archive 的事件名——`ledger_observation_offer_history` 的 `executed` 列為 `ORDER_FILL`（amount＝`amount_original`，FRR 的 rate 為 NULL；只限本 scope 的 transport outcome 或 resolution 提到的 offer，與 archive 只記自己 claim 的 offer 一致，手動／外部／auto-renew 不顯示），時間是 venue 的 `mts_update`；observation 互相重疊且 fenced 的也有存，所以讀該 scope 全部 observation、每個 offer id 只出一次，取最早 observation 的值。`funding_credit_history` 中 `kind='credit'` 的列為 `CREDIT_CLOSED`（loan 不顯示，archive 也只有 fcc credit），時間是最後一次付息 `mts_last_payout`；它每小時同步（設定的幣種加上帳戶借出過的幣種），所以同步正常時最多晚約一小時出現，同步失敗會記 `credit_history_sync_failed`，由 `live_validation/credit_ends.py` 提供、`apps/read_models.py` 注入。watermark 之前的留給 archive。

- **`CapitalPorts`**（`build_capital_ports`，沒有 `live` 或 `authority` 參數，venue 由 `apps/venue.py` 另外決定，兩個 venue 共用同一組 ports）：`capital_authority`、`scope_lock`、`policy_store`、`command_boundary`（journal + effects）、`operator_resolution`、`deployment_input`、`observation`（取得 venue 連線後建出 boot 與 runtime 兩個 sink，時間常數為 `ledger.BOOT_GRACE_MS`=0 / `RUNTIME_GRACE_MS`=120 000，attempt 與 foreign-offer grace 共用）、`uncertainty_reader`、`managed_offers`、`venue_hint_sink`（一個實例；`build_capital_ports` 收到先建好的 `ResyncChannel`，`PeriodicReconcile`、auth WS 與 ledger hint sink 共用它）。auth WS 是否組裝由 venue wiring 的 `VenueCapabilities.auth_ws` 決定，沒有 env flag。
- **唯一紀錄是 ledger 的表**：bot 行程裡沒有別的資金狀態（`apps/bot_ports.py` 模組說明）；bus 只在寫入 transaction commit 之後承載通知（§5）。observation sink 是 `ledger.wiring` 的 cycle 外包 `LedgerCycleEffects`（保護、NAV、告警）。封存表沒有 ORM；存取由 DB 權限與 `archive_frozen` 把關（`test_legacy_archive_schema`）。
- **Policy store（`ledger.PolicyStore`）**：`build_policy_ports(scope)`（bot 與 `scripts/amend_capital_policy.py` 共用；腳本先讀 epoch）給出 store 與 scope lock。唯一實作 `LedgerPolicyStore`（`ledger/_internal/policy_store.py`，繼承 `ledger/read/policy.py` 的唯讀 `LedgerPolicyReader`）也是這兩張表唯一建列的地方（`tests/architecture/test_policy_writer.py`），呼叫端持有 scope lock，store 不代鎖；讀寫 `capital_policy_heads` / `capital_policy_revisions`。`scripts/amend_capital_policy.py` 是文件化的第二個寫入者：正式環境的包絡與金額只能由它以 owner role 改寫（ADR 2026-09-26 D1），和 bot 用同一把 scope lock 序列化。boot 的 policy 預檢與 `CapitalPolicyRequestWorker`（經 `ledger.capital_amendment`）都走它。

---

## 4. 放貸演算法（End-to-End Lending Algorithm）

**Capital-policy live authority（2026-09）**：live 使用已套用且 versioned 的
`CapitalPolicy`、完整且 fresh 的 canonical venue snapshot 與未反映 commitments；
`CapitalBudget`（`modules/trading`）共用 Decimal authority，planner、guard、command
boundary、status 不各自重算 cap。帳戶 spendable 扣除 reserve 與 commitments；
cell_limit 為 `max(0, total_capital - reserve) ×0.70`，cell_headroom 扣除該 cell 的曝險（掛著的受管 offers 的剩餘金額與未反映 commitments）；已借出的 credits 只計入 total_capital，不計入任何 cell（`docs/adr/2026-11-14-cell-limit-bounds-resting-offers-not-lent-stock.md`），單筆上限取
spendable/headroom 的最小值。只有一個 active cell 也不放寬為100%。USD 明確
disabled，但所有 USD wallet/offers/credits 仍納入 full-account reconciliation。
未知/過期 snapshot、pending query、缺少 policy 全部 block，無 env/YAML fallback。

**授權與稽核分離（2026-09-20）**：授權讀取（每筆決策、`capital_policy` guard，預算
`GUARD_EVAL_TIMEOUT_SECONDS=2.0s`）**結構上有界**（`ledger/_internal/capital_reader.py`）：scope 最新
query → 它的 observation → 它的 basis（不以時間挑 basis；最新 query 沒有 accepted basis 就是
`snapshot_query_pending`），command clock，該 symbol 的 basis 列與 cell 列，basis 之後開的 quarantine
（`opened_revision > accept_revision`），basis 的 `attempt_seq_high_water` 之後的 attempt（最多
`MAX_TAIL_ATTEMPTS`=256，多了 fail closed）及其 outcome／resolution，最後是該 symbol 的 policy head。
全部在一個 REPEATABLE READ READ ONLY transaction 內讀。

讀取能只看尾端，是因為歷史判斷在 **acceptance** 就做完並存在 basis：每筆被考慮的 attempt 的分類
（`reflected`／`settled`／`quarantined`／`unresolved`，`accepted_capital_basis_attempt`）、
每 symbol 的 conservation verdict（借款由 funding trades 解釋，見 `ledger/conservation.py`），以及無法歸屬的事實（每 symbol 的 `block`，綁不到 symbol 的進
`scope_block`）。acceptance 遇到這類事實時**記錄 block 而非拒絕觀測**，讀取以同一個原因 fail closed；
拒絕記錄觀測會連帶擋掉「解開該狀態所需的觀測」，會死鎖自己的復原。

**通則**：任何需要走訪歷史的判斷都在 acceptance 做完並存下結論，授權路徑只讀結論。
把這類判斷留在授權路徑上，等於讓工作量隨歷史成長，而 fail-closed timeout 會把它
**無聲地**變成「全部擋掉」——2026-09-20 即如此（`capital_policy` 2.31s vs 2.0s 預算，
每張單被擋，第一個訊號就是全面阻斷）。因此 guard 用掉 `GUARD_EVAL_WARN_FRACTION`
預算即記錄 `guard_slow` 並**仍放行**；timeout 是病態偵測，不是正確性邊界。

逐步流程（一個完整 decision-to-redeploy 週期）：

**訊號（每 1h candle boundary，每 cell 各一）**

1. Scheduler 在 `next_candle_close_mts + buffer_s` 觸發 `SignalEngine.process_candle`。buffer 是為了吸收 Bitfinex candle 落 DB 的延遲（否則讀到 0 列誤判 health degraded）。**buffer 不負責保證 candle 已定稿**——定稿由 `is_final` 認定（`CandleWriter` 見到更晚的 mts 才封存前一根），策略讀取路徑一律 final-only。2026-07-27 前靠 buffer 猜定稿時間（5s→30s），導致策略吃進成形中的值、live EMA 對 replay 漂移 4.1e-2（見 I-CI）。
   tick 讀 candle 前（`apps/runtime/tick_candles.read_tick_candles`）：剛收盤那根若沒有任何列（市場資料停了或慢了），先用 REST 補（`candles.gap_fill.fill_missing_boundary`：視窗止於 boundary、最多回溯 lookback 根，冪等，10 s 上限；失敗照舊交給 LOCF／hard tier），再依時間封存、final-only 讀取。放貸因此不依賴市場資料行程的健康（ADR 2026-10-19 D1）。
2. `ExtractedSignal.extract` 呼叫 `strategy.observe(candle)` 更新狀態，再 `strategy.decide(candle)`：
   - **MeanReversionStrategy**：增量更新 EMA（`alpha = 2/(ema_span+1)`），`decide` 在 `close >= EMA - threshold_sigma * ratio_sigma` 時回 `LendDecision(rate=close, period_days=2)`，否則在下跌段暫停放貸。
   - **RatePercentileStrategy**：`observe` 把 `close` 推進 `deque(maxlen=lookback_hours)`，`decide` 在 window 填滿且 `close >= percentile(window, P)` 時放貸。
3. `DivergenceReporter.check()` 用 `build_strategy_at_boundary`（LOCF 重建，觀察 `history[:-1]`）重算 reference signal，與 live 比對 `signal_score` / `signal_direction` / `strategy_attributes`（含 EMA 等累加器內部 state，累加器欄位走 `_REL_TOL=1e-4` 相對容忍，其餘精確比對）。有差則 emit `SIGNAL_DIVERGENCE` warn。I-CI 之後 live 與 replay 應 byte-match，**觸發率脫離 100% 是這條修復的驗收指標**。
4. 結果寫成 `StandingQuote{cell_id, outcome=POST/SKIP, rate, period_days, signal_correlation_id, created_at_ms}` 進 `StandingQuoteStore`。**訊號層到此為止，零提交。**

**部署（每 ~90s，由 PeriodicReconcile 在 observation cycle 被接受後呼叫；cycle 失敗或未被接受則該 tick 不部署）**

部署的輸入來自 `LedgerDeploymentInput`（`execution/deployment_input.py`）：`venue_offers` 是這次被接受的 snapshot 裡的受管 offer（每筆帶 decision 的 `signal_correlation_id`，撤單時用）；`long_tenor` 是設定了長天期查詢（`LongTenorQuery`：幣別、天期、啟用時間）時的長天期狀態（`LongTenorState`：曝險與掛單中的長天期單），沒設定就是 `None`、不讀 DB。曝險有三個數（`ledger/read/long_tenor.py` 計數，`ledger/read/reads.py` 的 `long_tenor_exposure` 取列）：**累計成交過的掛單數**以送單紀錄為底（decision 的 `duration_days` 等於該天期、`started_at_ms` 不早於啟用時間；venue 拒絕、沒送出、UNKNOWN 解成 `not_accepted` 的不算，沒有 outcome 或 UNKNOWN 未解的算），扣掉 venue 的 terminal 列（`ledger_observation_offer_history`）證明「撤單、沒部分成交、原始與剩餘金額相等」且沒有成交列（`ledger_observation_trade`）的；不讀 `venue_offer_mirror` 的金額（停在最後一個快照，漏掉之後的成交）。**借出中金額**與**已結束的 credit 筆數**讀 `venue_credit_mirror`（同天期、`mts_opening` 不早於啟用時間；`mts_opening` 為 NULL 或 `period_days` 為 NULL 的列算進借出中、不算進已結束筆數：金額上限 fail closed（和掛單中「天期不明也算」一致），樣本要確定是這個天期、落在實驗期間；已結束只數 credit，避免同一筆先 loan 後 credit 數兩次）。`deploy` 用它做天期選擇（`execution/deployment/tenor.py`，計畫 `docs/plans/2026-11-22-seven-day-tenor-measurement.md` 步驟 2）：只在 `BFX_LONG_TENOR_*` 全部設定時建立政策（全都沒設＝關閉；只設一部分、值不合法或幣別不在 cells 裡＝開機失敗）（`bot.py` 同時把幣別、天期、啟用時間組成 `LongTenorQuery`），而且只接受 `book_guarded`（optimizer 的成交模型是 cell 自己天期的）與 `BFX_REPRICE_REFERENCE=book`（quote 模式會拿原天期的 quote 把長天期掛單當成 stale-high 撤掉）。每一筆要送的單在定價前依序檢查：幣別相符且包絡的 `max_period_days` 夠、未過截止日、累計成交過的掛單數加本 tick 已送出的低於總上限（掛單中的已含在累計裡）、沒有掛單中的長天期單且本 tick 還沒送（一次一張）、借出中＋掛單中＋本 tick＋這筆不超過金額上限且已結束 credit 低於樣本上限、長天期與原天期對同一份 book 都定得出價且長天期的價 ≥ max(門檻, 原天期的價)。任一條不成立就照原天期走；第 2 條另擋 `BFX_LONG_TENOR_SINCE` 加 `VENUE_CLOCK_TOLERANCE_MS` 之前（所有計數都從啟用時間起算，之前掛的單永遠不會被數到）；曝險讀不到（`None`）一律不掛長天期。選中長天期後先用 safety chain 的 `dry_evaluate` 試算一次長天期版本（不發 `safety_trigger`、不記 heartbeat：試算被擋不是擋單，包絡底價依天期不同時每個 tick 都會發生），被擋就在同一個 tick 退回原天期，evidence 記第 7 條 `guard`（guard 逾時或拋例外、沒判到條件時記 `guard_error` 並寫一行 error log）；實際送出的那筆單照舊由 `evaluate` 判，被擋才發 `safety_trigger`。掛單中的長天期單在讀曝險的同一個交易裡，從帳本的受管掛單數（`LongTenorState.resting`；沒觀測到利率的也算，天期不明或 provenance 矛盾的也算，fail closed），不用 `venue_offers`（它為了 reprice 丟掉沒利率的列）；本 tick 送出就計入（UNKNOWN、送單例外也算）。判斷結果寫在 execution decision 的 `model_evidence->'optimizer'->'tenor'`（選了幾天、第幾條不成立與原因、兩個天期定出的價）；沒有政策或幣別不符時不寫這個鍵。同一次讀取另給 `LongTenorState.withdrawable`：venue 回報天期**正好等於**長天期的受管掛單（天期不明的可能是原天期的單，provenance 矛盾的沒有可撤的身分，都不在內；不限啟用時間），供步驟 5a 撤單。

`DeploymentReconciler.deploy`（`deployment/reconciler.py`）對每個設定的 symbol 依序：

5. **停止與不確定**：account HALTED 或該幣別 applied policy `enabled=false` → 撤掉本 bot 在該 symbol 的受管 offer，不送單（`_pull_if_stopped`）。有 open UNKNOWN（`SafetyGuardChain.evaluate_before_sizing`，或沒有該 hook 時讀 uncertainty reader）→ 不送單。
5a. **長天期撤回**（計畫 2026-11-22 步驟 3，`_withdraw_long_offers`）：在逐幣別的迴圈**之前**跑一次（所以先於每個幣別的 E1 用到撤單額度，也先於第 5 步的停止檢查）。政策存在而且這個 tick 讀到 `LongTenorState` 時，對政策幣別 `withdrawable` 裡的掛單由舊到新判斷（`tenor.long_offers_to_withdraw`）：該幣別 applied policy 的包絡 `max_period_days` 已低於長天期（`_capital.read_policy` 另讀一次；沒有包絡＝0）→ 全部撤；否則掛滿 `BFX_LONG_TENOR_OFFER_TIMEOUT_S` 秒加 `VENUE_CLOCK_TOLERANCE_MS` 的撤（`mts_created` 是 venue 的時鐘）。包絡讀不到或 `CapitalBlocked` 時只做逾時撤回。撤單走 `canceller.cancel`（command gate，guard 與 E1 相同），`signal_correlation_id` 取掛單自己的（gate 之後以 ledger provenance 為準），轉不成 UUID 的不撤、記 log。因為在迴圈之前、不在 E1 的條件裡，UNKNOWN、capital 讀取失敗、沒有 active quote、`BFX_REPRICE_ENABLED=false` 都不擋它；曝險讀不到時（`LongTenorState.exposure` 為 `None`，曝險在同一交易的 savepoint 裡讀）只擋新的長天期單，撤單照跑。每 tick 的撤單額度與 E1 共用（`BFX_REPRICE_MAX_CANCELS_PER_TICK`，沒有 reprice policy 時 `reprice.DEFAULT_MAX_CANCELS_PER_TICK`＝3），長天期先用，E1 用剩下的。撤單錯誤只 log，但照樣扣額度（請求可能已到 venue）；auth 錯誤照樣往上丟。
6. **定量**：active cell ＝ 該 symbol 中 `get_active(cell_id)` 有 quote 的 cell（須 POST 且未過 TTL）。讀 funding rule；在同一個 session 為每個 active cell 讀 `CapitalAvailable`（任一 `CapitalBlocked` → 該 symbol 不送單，可對應的 reason 會 trip protection）與使用中的金額 fingerprint；`min_fill = submit_amount(...)`；`allocate_capital(views=..., min_fill=...)`（`deployment/sizing.py`）：
   - 各 view 的 applied policy、basis token 與 `spendable` 必須一致，否則該 symbol 不分配；
   - **emptiest-first**：依各 cell 的 `cell_exposure` 由小到大，先填最空的；
   - 每筆上限是 `budget.max_new_offer`（policy 設了 `max_offer_amount` 時再取較小者），金額向下量化成 venue 金額；總分配 ≤ `spendable`；低於 `min_fill` 的丟棄。
7. 定量後、送單前跑 reprice sweep（見 7b）；沒有 fill 則換下一個 symbol。
7a. 逐 fill：（無 pre-sizing hook 時）重查 uncertainty，有 open UNKNOWN（或讀不到）即 `break`，該 symbol 剩下的 fill 都不送 → 重讀 `get_active(cell_id)`（過期則跳過）→ `choose_fingerprinted_amount` 選出不與使用中 fingerprint 衝突的金額（選不到則跳過）→ 讀取該 symbol 的 book snapshot，以 `PeriodPricer` 對 **exact `period_days`** 定價（`price_offer`，ADR 2026-12-25、2026-12-26、2026-12-26 p75 試探）：基準價為 max(最低賣價減一檔, 最近一小時 2 天期公開成交利率的中位數 p50)；當 2 天期新單非降價補單、且 **book 模式 E1 重掛已啟用**（`reprice.enabled`、`reprice.reference == "book"` 且有 canceller）時，改以最近一小時 2 天期公開成交 **p75**（精確 `Decimal` 線性內插）試探，只有實際掛價嚴格高於基準價的 ack 掛單才在記憶體標記為試探單（`ProbeStepDownTracker`）；若 book 模式 E1 關閉或無法撤單則 fail-closed 退回 p50。每次決策在 `model_evidence->'optimizer'->'traded_rate_mode'` 記 `probe_p75`、`step_down_p50`、`base_p50` 或 `book_only`。有夠深的 bid 願意付這個價時記 taker，但掛的仍是這個價，不是 bid 的利率（book 上可能有沒人吃得到的高價 bid）。由成交分位數決定時記 follow_trades，否則高於訊號利率記 undercut、低於記 raise。p50 與 p75 來自 `TradedRatePoller`（`modules/market/_internal/traded_rates.py`，每 60 秒讀一次公開 REST，只在記憶體）；少於 3 筆成交、超過 5 分鐘沒讀到或剛開機時沒有讀值，這時只看 book：掛最低賣價減一檔，沒有夠深的賣價而有 bid 付得起訊號利率時掛訊號利率。有成交讀值但沒有夠深的賣價時，只吃利率不低於該讀值的 bid，沒有就 block。送出的利率一律無條件捨去到 1e-8（UNKNOWN 以利率完全相等比對 venue 的 offer）。長天期單（5a 的量測）與 `optimizer_live` 仍用舊規則 `price`（只看 book，taker 掛訊號利率）。訊號利率不是下限，book 比它低多少都跟著 book；利率下限只由包絡把關（ADR 2026-11-22）（optimizer policy 另算候選，見 7c-ii）→ `SafetyGuardChain.evaluate`，檢查的是定價後實際要送出的利率（定價被擋時是原本的訊號利率），所以低於包絡下限會在這裡變成一般的 skip→ `ExecutionGate.prepare`（見 7c）→ `executor.submit`。只有 `acknowledged` 結果記為 submitted（`deployment_submitted`）；本 tick 得到 `unknown` 時記錄、emit 後 `continue`，之後的 fill 由 uncertainty guard 擋下（有 hook 時是 `SafetyGuardChain.evaluate` 內的 `uncertainty` guard，否則是上述重查）。降價補單於 `acknowledged` 或 `unknown` 後消耗降價槽（`rejected`/`not_sent` 不消耗）。scalar ticker 僅可作 telemetry，不能為 period-correct pricing 提供證據。

7b. **Reprice sweep（E1）**：只在設定了 reprice policy 且本 tick 帶有 venue offers 時執行；只有通過第 5 步與第 6 步讀取（funding rule、capital read）的 symbol 會跑到，被停止、有 UNKNOWN 或讀取失敗的 symbol 在此之前已 `continue`。在定量後、送單前（即使沒有 fill 也會跑），比對 venue snapshot 的 resting offers 與現行參考價：一般單高於參考價 ×(1+`BFX_REPRICE_TOLERANCE_PCT`) 且齡 ≥ `BFX_REPRICE_MIN_AGE_S`、**試探單（`probe_p75`）滿 `BFX_REPRICE_MIN_AGE_S` 且嚴格高於當下 p50 參考價（容忍度 0%）** → `executor.cancel`（每 tick ≤ `BFX_REPRICE_MAX_CANCELS_PER_TICK` 筆，扣掉 5a 長天期撤回已用掉的；`BFX_REPRICE_ENABLED=false` 時僅 log `reprice_would_cancel`）。每次 book 模式 E1 成功撤回 2 天期掛單時，在記憶體為該幣別記一筆 15 分鐘 TTL 的降價補單槽（`ProbeStepDownTracker`），讓下一筆 2 天期新單改掛 p50、不重複試探迴圈。release 由 WS foc / 下次 reconcile 收斂，釋放資金下一 tick 重掛。無 active quote 的 symbol 不砍（resting 高價單留作 spike option）。**參考價**由 `BFX_REPRICE_REFERENCE` 決定：`quote`（預設）＝該 symbol active quote 最高 rate；`book`＝以送單的基準規則（7a 的 p50 規則，不含 p75 試探）對當下 exact-period book、同期限、該 offer 剩餘金額重定價，多個 quote 取最高，book、對應期限 quote 或成交中位數不可用時不砍——送單價本來就由 book 定，參考價用 signal quote 會在市場沒動時把合法價位砍掉（live 自 2026-09-27 起用 `book`，見 `deploy/vm/live.env`）。

7c. **Execution eligibility（fail-closed）**：snapshot 必須具備交易所交付的**完整 book baseline**（WS subscribe 時的 snapshot，或一次成功的 REST reconcile——兩者都是同一個交易所的整本 book，地位相同）、自該 baseline 以來**未偵測到 sequence gap 或 checksum mismatch**、交易所最後一次確認（update／`cs`／heartbeat）在 `BFX_BOOK_MAX_AGE_SECONDS` 內、symbol 相符、存在 exact period level，且該 side 的絕對 depth 足以覆蓋 amount。任一條件不足，或 model/safety/audit 不可用，皆產生 `BlockedExecution`／`NoRecommendation` 並不送單；book 不可用時 reason 必須指明是 `book_not_initialized`／`book_sequence_invalid`／`book_checksum_invalid`／`book_stale` 中的哪一種，不得塌縮成單一值（塌縮正是 checksum 缺陷被誤讀成過期的原因）。不得重用 signal quote、ticker 值或 linear estimate。`book_guarded` 以 exact-period book 價格送單；`optimizer_live` 僅在 empirical evidence、fee 與其餘依賴全部有效時才可選擇 optimizer rate。

7c-i. **Public funding-book 協定事實**（皆經 live 量測確認，2026-09-21）：

- **checksum token 是 `RATE:AMOUNT`，不含 PERIOD**；數值採 JSON number 的最短往返表示（整數不帶 `.0`）。bids（amount<0）依 rate 降冪、asks（amount>0）依 rate 升冪，各取 25 筆後 bid/ask 交錯，CRC32 取號誌值。任一處偏離都讓每一筆 `cs` 永久不符，book 因此永不可用。
- **`cs` frame 由交易所自行排程**，間隔極不規律（fUST 實測 240 秒內 4 筆：128.9s／30.9s／5.1s）。因此 checksum 是**事後稽核**，不是送單前置條件；把它當前置條件會讓 book 絕大多數時間不可用。
- **SEQ_ALL 的序號屬於整條連線**，跨所有已訂閱 channel 單調遞增（實測 fUSD:snap=1、fUST:snap=2、fUSD:hb=3、fUST:hb=4）。連續性必須在連線層級檢查；若按 symbol 各自檢查 +1，多幣別訂閱會把每隔一筆都讀成 gap。gap 代表整條連線漏訊息，所有 symbol 的 book 同時失效。
- **WS snapshot 只在 subscribe 當下送一次**。失效後要重新取得完整 book，只能靠 REST reconcile 或重新訂閱；要求「再來一次 WS snapshot」等於要求一個交易所不會自己送出的東西。
- **heartbeat 是「內容未變」的明示確認**。安靜的 funding book 可以數分鐘沒有 level 變動；book 年齡因此以「交易所最後一次確認」計，不以「內容最後改變」計。

7c-ii. **Optimizer 評分（`execution/deployment/rate_optimizer.py`，純函式）**：候選為 `signal`（signal rate）與可選的 `maker`／`taker`。maker／taker 帶的 fill evidence 若與 signal evidence scope 不同 → `evidence_scope_mismatch`。合格條件：有 fill evidence、rate 有限且 >0、且 **rate ≥ signal rate**（optimizer 只會往上加價，不會低於訊號）。每個候選只用**以自己價格估出的** evidence 計分：`score = rate × fill_prob × (1 − fee_rate)`（`fee_rate ∈ [0,1]`）。取 score 最大者；平手依序比 `fill_prob` 較高、再比 **rate 較低**（保守）。無合格候選 → `no_eligible_candidate`。`OptimizerNoRecommendation` 刻意與 execution 的 `NoRecommendation` 是不同型別，不可能被誤送單。

7d. **Audit ordering**：每個 allocation candidate 先 append 一筆不可變 `execution_decisions`（`ready`、`blocked` 或 `no_recommendation`）。只有 READY audit commit 成功，才建立 `ReadyToSubmit` 並交給 executor；audit 失敗一律 block。command gate 寫的 attempt（`submission_attempt_journal`）以 `execution_decision_id` 指回它（唯一），但 execution audit 不是 ledger 事實，也不改變 capital state。executor 的 closed outcome vocabulary 為 `acknowledged`、`rejected`、`unknown`、`not_sent`（journal 的 `kind` 為 `ack`／`rejected`／`unknown`／`not_sent`）；只有 `acknowledged` 記為 submitted，`unknown` 讓該 symbol 的 capital read 回 `execution_unknown`，`rejected`/`not_sent` 保持 capital-neutral。

**成交與重部署**

8. 成交與 credit 結束都由下一個被接受的觀測反映（WS `foc`／`fcc` 只讓它提早，見 3c）。credit 到期由 Bitfinex 自動觸發，**不需顯式 redeploy**：下一個 tick 的 capital read 讀到新 basis，被釋放的額度自然回到分配池。

**為什麼這樣設計（WHY）**

- **rate 慢、idle cost 連續**：策略 rate（EMA / percentile window）算起來「慢」且對 1h 尺度才有意義，但閒置資金每秒都在損失機會成本。把 rate 凍結成 ~65min TTL 的 standing quote，讓資金分配能以 90s 高頻運作而不必每次重算訊號。TTL 確保 rate regime 變動後過期的 quote 不會繼續部署。
- **greedy emptiest-first**：固定70% cell limit，不因只有一個 active cell 而放寬。各 cell 共用 account spendable，不能把各自 max_new_offer 加總當成帳戶權限。
- **cell exposure 只算掛單中的金額**：funding credit 不帶 client id，venue 沒有 credit 到 offer 的直接連結，所以 credit 不歸屬到 cell（ADR `docs/adr/2026-11-14-cell-limit-bounds-resting-offers-not-lent-stock.md`）。`CapitalSnapshot.cell_exposure` 取自已接受 basis 的 per-cell 總量（`SymbolCapital.cells`＝該 cell 掛著的受管 offers 的剩餘金額，加總等於 O），再加上該 cell 尚未被 basis 反映的 attempt；已借出的 credit 只計入 C 與 total capital，不吃任何 cell 的 headroom，但會按固定比例放大每個 cell 的 limit 金額（`cell_limit=max(0,T-R)*0.70`），所以 cell limit 的意思是「一個 cell 同一時間最多能掛多少」（`modules/trading/capital.py`、`modules/trading/policy.py` 的 `evaluate_capital`）。各 cell 的 `cell_exposure` 同值時（例如錢全借出、沒有任何掛單），`allocate_capital` 依 cell id 排序分配，名稱在前的 cell 先拿到 `min(spendable, cell_headroom)`（`modules/execution/deployment/sizing.py`；已接受的固定偏向）。

**參數總覽**

| 參數 | 值 | env |
|---|---|---|
| Live capital policy | fUST all_available；fUSD disabled | DB applied revision/digest；無 YAML/env money authority |
| Live reserve | 0（明確 applied policy） | reserve_amount；不接受 legacy buffer fallback |
| Local inferred min offer | USD150 ÷ current public UST→USD FX，門檻取最小8-decimal合法數；實際送單下限為該門檻 ×1.005（`funding_rules.submit_amount`，`RULE.submit_margin=0.005`：venue 會以自己的匯率再換算一次，剛好卡門檻會擲硬幣）；`validate_amount` 仍以精確門檻驗證；offer金額只向下量化 | adapter versioned rule；FX從request start起≤30000ms；非venue接受保證。舊153／env floor+buffer僅歷史simulation |
| Per-cell concentration | max(0, total_capital - reserve) ×0.70；單一 active cell 仍為70% | applied max_cell_fraction；舊100% relaxation已移除 |
| Standing quote TTL | 3,900,000 ms（~65min） | `BFX_QUOTE_TTL_MS` |
| Reconcile interval | ~90s（resync debounce 10s） | `BFX_RECONCILE_INTERVAL_S`, `BFX_RESYNC_MIN_INTERVAL_S` |
| Period | 2 天（兩策略皆 `period_days=2`） | — |
| Reprice sweep（E1） | enabled（canary 2026-07-07 起）；tolerance 10%；min age 30min；≤3 cancels/tick | `BFX_REPRICE_ENABLED`、`BFX_REPRICE_TOLERANCE_PCT`、`BFX_REPRICE_MIN_AGE_S`、`BFX_REPRICE_MAX_CANCELS_PER_TICK` |
| Execution policy | `book_guarded`、`optimizer_live`；必須設定 book freshness/reconcile，optimizer_live 另需 empirical artifact + fee | `BFX_EXECUTION_POLICY`、`BFX_BOOK_*`、`BFX_FILL_MODEL_ARTIFACT`、`BFX_OPTIMIZER_FEE_RATE` |

### 4a. 回測引擎契約（`modules/backtest/engine.py::run_backtest`）

- `strategy.observe()` 對**每一根** candle 都呼叫（含 cooldown 與 record window 外），讓累加器 warmup；`decide()` 只在 cooldown 結束且 `mts ∈ [record_start_mts, record_end_mts]` 時呼叫，只有 window 內的交易計入 n_trades／equity／sortino。
- 策略**看到**的序列與**定價**的序列分開：`market_candles`（依 mts 對齊）或 `market_series_by_agg`（依 lock 天期選 `p{period}`，否則退到 `a30` 聚合，兩者皆無則 KeyError；`resolve_market_series_key`）。兩者互斥。決策 mts 沒有 market print → `BacktestIncomplete("market_series_gap")`，絕不退回用觀測 candle 或假設 100% 成交。
- 市場利率只來自 `candle_close`（`market_rate_source`）；FRR 不是可換算的市場利率代理。
- `fill_model="empirical"` 時，fill model 必須存在、有 artifact、source ∈ {`candle`,`book`}、horizon 與 symbol／period_agg 與被定價序列一致，否則以 `fill_model_missing`／`fill_model_low_confidence`／`fill_model_scope_mismatch` 拒跑（preflight 在任何計算前）；不會靜默退化成 linear。`linear-baseline` 為明示的 baseline。
- `fill_model="tape-replay"`（必須同時傳 `tape`，`tape` 也只接受這個模式）：每個決策變成一張假想掛單（利率、期限、掛出時間、`replay_offer_amount`），交給 `modules/backtest/replay.py` 對 Bitfinex 公開成交紀錄（VM 上的每日 gzip 檔，`TapeDays` 逐日讀、只快取幾天）逐筆判定。可成交的只有掛出之後、等待窗口內、借方主動（金額為負）、公開 PERIOD ≤ 掛單期限的成交；利率高於掛價的依累積量成交（可部分成交），利率等於掛價的保守邊界不計、樂觀邊界全計，呼叫端給同價排隊量時另算排隊估計。掛單時間是決策那根 candle 收盤時（`decide()` 讀的是收盤價，不能吃到同一小時內的成交）。`replay_bound` 選哪個邊界記帳；成交比例乘利率計息，鎖倉從完全成交的時間起算，沒有完全成交就閒置 `replay_max_wait_h`；完整等待會超出 record window 的決策不掛（不記交易，避免把被截短的等待當成市場沒成交），所以每個 window 最後 `replay_max_wait_h` 小時不交易（`replay_no_placement_tail_h` 可以把這段拉長，不能縮短），`replay_refinance_margin` 沒設時每筆鎖倉持有到期，成交紀錄也只需要涵蓋到 window 結束；`BacktestResult.idle_hours` 含等待時間與部分成交時沒成交那一份在 window 內的鎖倉時間。`same_rate_queue_ahead`（選填）提供同價排在前面的量，`queue_fill_rate` 回報排隊估計的平均成交比例，不影響記帳。`replay_offer(crossing_bid_amount=...)`（選填，`run_backtest` 尚未接上）：掛出時已在 book 上、會被這張單穿過的 bid 量（利率 ≥ 掛價、期限 ≤ 掛單期限），三條路徑都在掛出時刻先成交這麼多；目前只有 `scripts/report_replay_validation.py` 從 book 快照提供（2026-07-19 前沒有快照）。replay 模式不接受 fill model 或 market series 參數。缺某天的日檔 → `BacktestIncomplete("tape_day_missing")`。已知限制：FRR 成交無法辨識、沒有排除（偏樂觀）；沒有市場衝擊模型（fUST 15 天以上的期限每日成交量 p10 只有 150–472）；PERIOD 若記的是 bid 期限，這條期限規則偏保守。live money path 不讀成交紀錄。
- 決策空間搜尋（`modules/backtest/decision_search.py`、`scripts/run_decision_space_search.py`，不在每週工作裡）：把只差在掛價偏移（`QuoteOffset`）、期限、沒成交時等多久再決策（`replay_max_wait_h`）的臂，各用保守與樂觀兩個邊界在 calendar WFO 的每個測試月 replay，對 `always_2d` 做逐月配對差。兩個邊界的平均差 CI 同號才下結論（`positive_both_bounds`／`negative_both_bounds`），否則 `wait_for_live`；評到的 window 少於 12 個標 `too_few_windows`（幾個月的 bootstrap CI 只是一個點）；缺成交紀錄的臂標 `not_scored`。只評測試月每一天都有成交紀錄日檔的 window。等待時間不同的臂共用同一個停止掛單的時點（`BacktestConfig.replay_no_placement_tail_h`＝這批臂裡最長的等待），等得短的臂不會在月底多出可放貸的時數。報告帶 `n_trials`（deflated Sharpe 的輸入，累計值在 `run_oos_profitability.DEFAULT_N_TRIALS`）；`--topic grid` 必須明確給 `--n-trials`，低於程式裡的已登記數加這次的格點數就拒絕（這只是下限：先前 grid 的 trials 只記在 registry，數字要從那裡讀）。每個幣別報兩個還款情境：`held_to_maturity`（鎖倉持有到期，對 2 天以上的期限偏樂觀）與 `refinance_on_drop_<margin>`（`BacktestConfig.replay_refinance_margin`＋`run_backtest(refinance_reference=p2 序列)`：鎖倉開始後，2 天期市場的收盤價第一次比鎖定利率低超過 margin 的那個小時就還款，利息算到那時、資金可以再放；規則與預設 0.2 取自 ADR 2026-09-27 D3，和 `period_threshold.py` 的 `refinance_on_drop` 相同）。借方實際行為落在兩者之間；長期限的臂要在還款情境下也成立才算數。`scripts/report_credit_hold_times.py`（`modules/backtest/hold_times.py`，唯讀）用自己已結束的借款（`funding_credit_history` 的開始與實際結束時間）量這個位置：實際持有時間佔期限的比例（以金額×期限加權）、同一批借款套還款規則會得到的比例，以及 `position`＝（實際 − 規則）÷（1 − 規則），0 代表像還款情境、1 代表像持有到期。credit 與 loan 分開報、不相加（同一筆放貸可能兩種都列過；loan 與同金額、同利率、同天期的 credit 開始時間相差一分鐘內、而且 loan 不比 credit 晚結束，就算同一筆放貸的轉換，不算還款）；摘要依（種類、天期）分組，不同天期不混在一組，每組另報「持有時間佔期限比例」的中位數；一次只報一個 exchange account。只對 credit 再報兩個指標：（一）`repaid_after_drop`：借款結束前，2 天期市場的每小時收盤曾低於「鎖定利率 ×（1 − margin）」的那些借款裡，有多少在那次收盤後 24 小時內提前還款（自然到期的算進分母、不算進分子；沒有這種借款時比例是空值；下跌只在借款實際借出的那段時間裡找，覆蓋率也只要求那一段，否則第一天就還款的長天期借款會因為 K 線還沒到期限終點而被整筆漏掉）；（二）`rate_gap`：長天期（預設 7 天，`--long-period-days`）借款的利率，減去它存續期間內同幣別 2 天期固定利率借款以「金額 × 重疊時間」加權的平均利率，各筆再以「金額 × 持有時間」加權。這是利率差，不含 2 天期資金在兩筆借款之間的閒置，對長天期略為不利。已結束的長天期 credit 滿 20 筆才輸出（利率不大於 0 的 FRR 標記借款不算長天期樣本），沒有任何 2 天期借款重疊的那幾筆不列入並計數；區間是以列入的借款為單位重抽 10,000 次、固定 seed 的 bootstrap 95% 區間。資料只有已結束的借款，所以最後一筆長天期借款結束未滿 2 天時不輸出利率差，報告上寫「跑得太早」；還有長天期借款在借出中時跑，該天期那一列只看得到提前還款的，會高估提前還款。一種天期的樣本不能直接推到另一種天期。replay 尚未用自己成交的新樣本正式驗收，這些結論不作為 promote 的依據。
- 研究執行紀錄（`modules/backtest/run_record.py`）：一次研究執行留下的紀錄，欄位是 registry 列、程式版本、完整參數、每個輸入的指紋（檔案樹或 candle 序列的 SHA-256、筆數、涵蓋範圍）與輸出檔的雜湊。`config_sha256` 只看 registry 列與參數：相同代表同一組設定重跑，不算新的 trial；資料變了會反映在輸入指紋。模組不讀時鐘、環境變數或 git，由 runner 傳入：`scripts/research_run_record.py` 取程式版本（image 的 `BFX_SERVICE_VERSION`，否則 checkout 的 HEAD，有未提交改動加 `-dirty`）並把紀錄寫在報告旁的 `<報告>.run.json`。已接上 `scripts/run_decision_space_search.py`（`--registry-entry` 必填；輸入是各幣的成交紀錄資料夾與載入的 candle 序列）與 `scripts/run_oos_profitability.py`（每週工作不帶參數時記成 `deployed-cells-oos-revalidation`）。`--n-trials` 不算設定的一部分；cells 檔以雜湊進參數。

---

## 5. Ledger Model & Source-of-Truth

真相按事實擁有者切分（ADR 2026-09-28）：bot 事實寫 insert-once journal，venue 事實取已接受的完整觀測。表與 trigger 在 `modules/ledger/tables.py` 與 migration `b1e2d3a4c5f6`；journal 與觀測表的 UPDATE／DELETE／TRUNCATE 由 `reject_ledger_mutation` trigger 拒絕，可變的只有 command clock 與兩個 mirror（`guard_ledger_mirror`：不能刪、terminal evidence 一寫定終身、scope 不能改）。ledger 表的 runtime 寫入另受 epoch trigger 約束（最新 `capital_authority_epoch` 不是 `ledger` 時拒絕，migration `f6a7b8c9d0e1`）。每個 scope 的寫入者在 commit 前都持有 scope 的 transaction advisory lock（`ledger/_internal/clock.lock_scope`）。

**Command gate 與 boundary（`execution/command_gate.py`、`execution/command_boundary.py`）**：每筆 venue submit 只走一次這條路，沒有 retry：

1. **Admission（一個 transaction）**：scope lock → basis token 的 CAS（最新 query、command clock、basis 與該 symbol 的 policy head 都等於 capital read 當時；clock 移動時在同一 lock 內重讀一次，再不符回 `capital_snapshot_changed`）→ 鎖內預算 → locked guard（金額指紋在該 symbol 未解的承諾中唯一，再跑 safety chain）→ insert attempt（`submission_attempt_journal`：normalized payload 與其 SHA-256、`cell_id`、授權當下的 policy revision、`basis_id`、`attempt_seq`）並推進 clock（`journal.authorize_command`）。被拒回 `CommandRefused`、什麼都不寫。
2. **Transport（transaction 外）**：commit 之後再驗 trading state、book 有效期與金額規則，失敗就是 `not_sent`；通過才送一次 REST。venue adapter（`external/bitfinex/order_port.py` 的 `VenueOrderPort`）只收 gate 建的 `OfferRequest`、簽章用的憑證與最後一刻的 `pre_send` 判斷（book 是否仍有效），回傳 `SubmitOutcome`；`ReservationRef`（execution decision id＋signal correlation id）由 gate 自己建、ack 時綁上 venue offer id。adapter 只在能證明沒有位元組送出時回 `not_sent`，transport 開始之後一律分類成 ack／rejected／unknown。funding submit 沒有 client id；venue 上唯一能對回 attempt 的是金額指紋。
3. **Outcome（另一個 transaction）**：`transport_outcome_journal` 每個 attempt 只能寫一次（`ack` 帶 venue offer id、`rejected`、`not_sent`、`unknown`）；寫入 commit 後才由 `LedgerCommandEffects` 發 `CommandOutcomeNotice`。outcome 寫不進去 → `SubmitOutcomeLostError`，行程退出；留下的無 outcome attempt 由下一個 cycle 的 `close_dangling` 記成 `unknown`。

撤單（`journal.admit_cancel`）同樣在 scope lock 下驗 provenance（只撤受管 offer）、該 symbol 沒有未解 uncertainty，再推進 clock；撤單不寫 journal 列。commit 之後 gate 重驗一次，發 `CancelRequested`，再呼叫 adapter 的 `cancel`（每次 retry 前 adapter 會再跑同一個重驗）；adapter 回 `success` 或 `already_terminal` 時 gate 發 `CancelAcknowledged`，其他結果不 ack。gate 把 adapter 的結果回給呼叫端（`CancelResult`；受理被拒則 raise）：沒 ack 的撤單是失敗的請求，offer 仍視為在場，reprice 不記成 cancelled、sweep 列進 `failed`。adapter 本身不發任何事件。

**Observation cycle**：見 3d。被接受的觀測是 venue 事實的唯一來源：`ledger_observation` 與其 wallet／offer／credit／offer history／trade 子表存兩次相同讀取的內容，mirror 只在接受時 upsert，basis 在同一 transaction 由 `_internal/basis.py` 分類寫入。

**Provenance 與外來 offer（`ledger/read/provenance.py`）**：venue offer 的 provenance 是點名它的 `ack` outcome 或 `bound_to_venue` resolution → 那個 attempt（cell 取 attempt 的 `cell_id`）。沒有 provenance 是外來 offer；有兩種以上說法是 conflict（block），絕不因此當成外來或擇一。

**UNKNOWN 結案（`ledger/matching.py`、`_internal/resolver.py`）**：subject 是未解的 `unknown` attempt，證據是剛接受的那個觀測存下的列（讀回 DB，不用記憶體物件）。`match_unknown` 是 operator 與系統共用的規則：只在宣告抓過該 symbol history、history 窗口涵蓋 attempt 開始、每列可讀且同 id 的 identity 一致時才判；候選要求 symbol、原始金額（含指紋）、rate、period、offer type、flags 全等，且建立時間落在 attempt 開始（往前容忍 `VENUE_CLOCK_TOLERANCE_MS`）到 history 窗口結束之間。`decide_unknown` 再加系統自己的條件：觀測要在 attempt 開始 `UNKNOWN_SETTLE_MS`（120 s）之後、且在 UNKNOWN 記錄之後才開始；恰好一個候選、未被別的 attempt／quarantine 認領、也不被兩個 UNKNOWN 共用 → `bound_to_venue`；零候選、history 涵蓋到 settle 之後、也沒有同指紋金額的 near miss → `not_accepted`；其他一律留給 operator。結案寫 `execution_resolution_journal`（attempt 一筆，unique），commit 後由 `LedgerCycleEffects` 發 `UnknownResolutionNotice`。

**Quarantine（`_internal/quarantine.py`）**：`quarantine_opening` 與不可變的 `quarantine_member`，開在兩種情況：(a) 已 `ack`（或已綁定）的 attempt 的 offer 由完整證據證明不在 active、history 與 trades 裡（R6，`ack_unreflected`，`basis._can_quarantine`）；(b) mirror 上已確證終結的 offer／credit id 又出現在 active（`terminal_identity_reappeared`，同 symbol 已有未解的 plain quarantine（`source_attempt_id IS NULL`）就加成 member，否則另開；不併入 `ack_unreflected`）。quarantine 讓該 symbol 的 capital read 回 `execution_unknown`，只能由 operator 的 `manual` resolution 結束。

**Operator resolution outbox**：operator CLI（`bfx_operator`）只 INSERT `uncertainty_resolution_requests` 的請求欄位（必須引用該 scope 最新的 accepted observation；webapi 只讀，migration `36e59526f8cf` 收回它的 INSERT）；`prepare` 在排入的 role 以生成欄位做預覽比對（advisory），daemon 的 `UncertaintyResolutionWorker` 在 scope lock 內以 attempt payload（digest 重驗）重跑同一條 `match_unknown` 規則後寫 `execution_resolution_journal`（帶 `operator_request_id`），請求列再記下結果（`_internal/operator_resolution.py`、`execution/uncertainty_resolution_worker.py`、`execution/operator_request_worker.py`）。operator 的 bind 需要點名該 offer 的 exact match、not-accepted 需要 zero match，沒有 settle／near-miss／認領檢查；`manual` 只用於 quarantine。

**Bus 通知（`execution/events.py`、`command_boundary.py`、`ledger/__init__.py`）**：bus 不持久化任何東西，只在對應寫入 commit 之後發：`CommandOutcomeNotice`、`UnknownResolutionNotice`、`PositionReconciled`（每個 accepted cycle、每 symbol，取自該 cycle 自己的 basis，餵 NAV 告警）、`VenueHintNotification`（hint sink，無 DB 寫入），以及 audit 用的 `CancelRequested`／`CancelAcknowledged`。publish 失敗只記 log，不影響已 durable 的事實；任何通知都不是資金來源。

**Venue hints 邊界**：`execution/ws_dispatcher.py` 把 WS `foc`／`fcc` 交給 ledger 的 `VenueHintSink`（`_internal/venue_hints.py`），scope 在建構時綁定；它不讀寫 DB，只同步呼叫 `request_resync(reason)`（每個 `(kind, venue id)` 本機 monotonic clock 的 5 秒 leading-edge 窗口）並逐筆發布 `VenueHintNotification`。offer 通知以 `venue_offer_id` 為 key，credit close 只帶 `credit_id`。

**Account/環境隔離**：一個資料庫只屬於一個 realm（`prod` 或 `ci`；`shadow` 已移除，ADR 2026-11-08-remove-the-shadow-realm）。realm 記在 `database_realm` 的單列 stamp（不可改），bot 開機時以 `assert_database_realm` 比對 stamp 與 `BFX_DEPLOYMENT_ENV`，不符就拒絕；live 表沒有 `deployment_environment` 欄，也沒有逐列的 realm trigger（migration `545b2877e9bd`，ADR 2026-11-08-drop-realm-columns）。scope 就是 `exchange_account_id`：所有 money query 以它過濾，ledger 的 scope trigger（`guard_ledger_scope`）拒絕跨帳號的參照。legacy `account_id` 不選擇 request/daemon scope。`BFX_DEPLOYMENT_ENV` 只有兩個用途（ADR 2026-11-08-drop-realm-columns D7）：bot 開機的 stamp 比對，以及遙測標籤（metrics、Sentry、告警、halt gauge），由組裝處（`apps/bot.py`、`apps/webapi.py`）讀一次後以參數注入（`tests/architecture/test_env_read_once.py`）；webapi、operator CLI 與腳本不需要它，密封請求的 HKDF info、對外 API 與領域型別都不帶 env。封存 schema（`legacy_archive`、`release_archive`）的表保留原欄位；`archived_execution_history.py` 讀 `legacy_archive.event_log` 時不以 env 過濾（migration `545b2877e9bd` 已斷言每列都等於 stamp）。

**Typed outcome unions**：pre-trade 結果是 `ReadyToSubmit | BlockedExecution | NoRecommendation`（`execution/contracts.py`）；venue submit 結果是封閉的 `SubmitOutcome = SubmitAcknowledged | SubmitRejected | SubmitOutcomeUnknown | SubmitNotSent`（`external/bitfinex/submit_outcomes.py::classify_submit_response`）。transport 開始前的例外 → `SubmitNotSent`；transport 開始後的任何例外（timeout、network error、cancel）、5xx、缺 response 或無法辨識的 body 一律 `SubmitOutcomeUnknown`；只有明確 2xx 帶 venue offer id 才是 acknowledged、結構化拒絕才是 rejected。5xx 唯一的例外是 HTTP 500 帶 `["error", CODE, MESSAGE]` 且 `(CODE, MESSAGE)` 整組出現在 `VENUE_SUBMIT_REFUSALS_5XX`（只收從真實 venue 原樣錄到的配對；10001 是 Bitfinex 的通用碼，單看 code 不足以判定）→ rejected。其餘帶結構化錯誤的 UNKNOWN 把 code 與限長 message（憑證遮蔽）寫進 `transport_outcome_journal.evidence`，下一條待收的拒絕訊息從這裡讀。`transport_outcome_journal.kind` 的 CHECK 與此詞彙一一對應。

**Venue wire layout 單一定義**：Bitfinex funding-offer 陣列（REST `auth/r/funding/offers` 與 WS `fos`/`fon`/`fou`/`foc` 共用）只由 `external/bitfinex/funding_offer_row.py::parse_funding_offer_row` 解析；REST（`auth_rest.py`）與 WS（`auth_ws.py`）都必須由它建構 dataclass，不得各自假設 index（2026-05-26 事故根因即兩處 index 不一致）。

**歷史**：切換前的 event-sourced authority 及其表只剩 `legacy_archive`（3e、§7），由 `/executions` 讀取；切換與退場的理由見 `docs/adr/` 的 2026-09-28、2026-10-02 與兩份 2026-10-06 ADR。

---

## 6. Safety Model

**Guard chain（`SafetyGuardChain.evaluate`）**：依建構順序、由便宜到昂貴執行，**第一個 BLOCK 即短路**。每個 guard 套 2s timeout，timeout 或 exception 一律 **fail-closed**（`allowed=False`）並 emit `safety_trigger`（block → `level=warn`；internal error → `level=critical`）。每次 evaluate 在 `finally` 無條件記 `safety_chain` heartbeat。

評估時機：**deployment-time**——`DeploymentReconciler.deploy()` 對每一筆 fill 在 submit 前呼叫 chain。訊號層不評估 safety（它只寫 quote）。

**L1 hard guards（always-on，順序固定）**

1. `ManualKillGuard`（trading-state guard）— 已觸發但 HALTED 尚未寫入的自動保護、或 durable trading state 不是 `ACTIVE` 即擋新單，跑最前；讀不到 trading state、或從未記錄任何決策，一律視為 HALTED（fail-closed）。撤單不經過它（見下方 Trading state）。
2. `AuthHealthGuard` — executor health 為 `DOWN` 時擋（`DEGRADED` 為 soft warn 不擋）。
3. `HeartbeatGuard` — 只 watch dependency freshness：watch `ws_data`（`MARKET_DATA_FRESHNESS`：帳戶自己 funding book feed 實際收到 channel frame 的時間，含 Bitfinex `hb`，`FundingBookWSClient.last_frame_age_ms`，由 `freshness.book_freshness_tick` 每 15 s 判斷；R9c 起不再看市場資料的 candle WS，candle WS 再新鮮也蓋不過沉默的 book），`skip_ws` 的組裝（只用於測試，網路已拔掉）不 watch 任何 key。`ws_data` 是連線層級（任一 book channel 的 frame 都算），不分 symbol；各 symbol 能不能掛單由 book store 的新鮮度與 `unavailable_reason` 決定。book feed 連不上時只會重試（`FundingBookService.run`），由 `ws_data` 過期擋單，不會結束 process。判斷規則與 threshold 只有一份：`core.health.dependency_is_stale`／`DEPENDENCY_THRESHOLDS`（`ws_data` 90 s，整數秒、等於門檻不擋），`/readyz` 用同一個函式；safety config 只剩 `heartbeat.enabled`（舊的 `sub_task_stale_threshold_seconds` 會被拒絕載入）。開機後從未記錄過的 key 視為過期、擋單，直到第一個 beat（fail-closed）。Bitfinex 斷線時由此擋單、不靠重啟。刻意**不** watch `executor`/`safety_chain`（reactive，靜市場時不跳動，誤判會造成 idle restart loop）。
4. `CapitalPolicyGuard` 與 `OfferEnvelopeGuard`：資金上限只來自已套用的 `CapitalPolicy`（沒有 `AllocationCapGuard` / `BuyingPowerGuard`，也沒有 safety config 的 `allocation_cap` / `buying_power` 區段）；鏈尾是 `WriterLockGuard`。

5. `OfferEnvelopeGuard`（`safety/pre_trade.py`，lending envelope ADR 2026-09-25 D1）— 每筆新 offer 對 applied `CapitalPolicy` 的包絡檢查：`max_offer_amount`、天期 [min,max]、同幣別 open 的受管 offer 數（手動單不佔名額）、利率下限 ＝ max(`min_rate_apr`/365, 即時 bid 中位數 × `rate_floor_ratio`)。policy 沒有包絡（schema 1/2）、讀不到、沒有新鮮 book 一律擋。包絡改動走 `scripts/amend_capital_policy.py`（dry run → digest → apply，新 revision）；`enabled` 由 operator 請求切換：啟用只經 CLI，停用經 UI 或 CLI（見下方 Trading state）；撤單不經過它。送單節流 `CommandThrottle` 是平台設定（`pre_trade_limits.command_rate`），不在包絡裡。

**NAV-drop 告警（第 4 級，不擋單）**：`NavDropMonitor` 包住 `ReconcileNavTracker`（per-symbol，NAV＝available＋offered＋lent，原生單位），24h 虧損或 drawdown 超過 `nav_alerts` 門檻時發 `nav_drop` 告警一次。放貸只會少賺、不會讓 NAV 下降；會下降的是提領、轉帳、平台分攤損失，停止放貸補救不了，所以不再有 loss／drawdown guard。

**Trading state（ADR D4）**：`trading_state` 是帳戶層的停機權威，append-only，只有 `ACTIVE`／`HALTED`，cause 為 `operator`｜`auto`；DB trigger 只允許 operator 結束 HALTED，唯一例外是 `HALTED/auto` → `ACTIVE/auto`（見「自動保護」；migration `8e4b2f6a1c37`）；trigger 在 scope lock 之後讀最新列判斷轉移，所以只接受 READ COMMITTED 的寫入者（其他等級 `BX004`：REPEATABLE READ／SERIALIZABLE 的 snapshot 早於鎖，而前一筆是 READ COMMITTED 時 SSI 也偵測不到；migration `2e835b6f4c12`）（2026-09-25 前的列可能是 REDUCING／`material_deploy`，CHECK 為 NOT VALID 保留原樣，遷移時目前是 REDUCING 的 scope 已補一列 operator HALTED）。日常的單幣別停止是 policy 的 `enabled=false`：不掛新單，reconciler 撤掉該幣別的受管 offer（見下方「受管 offer 的收斂」），已成交借款照常到期。`enabled` 由 operator 請求切換（`capital_policy_requests`：enable 只由 CLI 排入，disable 由 CLI 或 webapi 的 TOTP 請求排入；`CapitalPolicyRequestWorker` 經 `capital_amendment` → ledger `PolicyStore.apply_policy` 寫新 revision）；停用只看 operator 驗證，不看 build、trading state 或包絡；沒有包絡也可啟用（guard 照擋）。bfx_bot 對 policy 表只有這一種寫法：DB trigger 只准它寫「目前 head 的下一個 revision、除 `enabled` 外完全相同、typed `operator_request_id` 指向一筆仍在等待、同幣別同方向、且 `public.operator_authorized` 仍通過的請求」並把 head 前進一格（migration `5e820d6dc7da`；誰、為什麼是請求自己的欄位，revision 的 `source` 只記 amendment digest 與 changes，owner script 另記 `--reason`）；偽造的 request id 無法讓 runtime role 自行擴大交易；owner（script）不受限。恢復只經 CLI（`bfx-op resume`）排入的 resume 請求，不帶任何限額期；webapi 只能排入 kill；static token 只有 `/admin/halt`。部署不寫 trading state；change class 已移除（`deployments.change_class` 由 migration `5b9e3d7a2f41` drop，舊列的 class 仍留在 `detail`）。

**受管與外來 offer（D2）**：有 provenance（點名它的 `ack` outcome 或 `bound_to_venue` resolution → attempt，§5）的才是受管。沒有的是外來（手動掛單、Bitfinex auto-renew）：capital classifier 記入 `foreign`、不算受管曝險（金額本來就不在 venue available 內），bot 不撤不重定價，`foreign_exposure` 告警一次。

**UNKNOWN 與金額指紋（D3a）**：funding submit 沒有 client id，planner 把每筆金額末 4 位小數編成同幣別唯一的指紋（`execution/deployment/fingerprinted_amount.py`，command gate 在 account lock 內再驗一次）。UNKNOWN 只隔離該幣別（第 2 級：capital read 對該 symbol 回 `execution_unknown`），不停機；settle 窗口（120s）後由被接受的觀測自動結案（§5「UNKNOWN 結案」）：恰好一筆同指紋、同條件、未被認領的 offer → `bound_to_venue`；history 完整涵蓋且沒有 → `not_accepted`；其他 → 維持隔離等 operator，30 分鐘後 `unknown_quarantine_aged` 告警，之後每 6 小時一次。

**自動保護（`safety/protection.py`，第 3 級）**：只有「bot 對自己的帳認知錯了」才寫 `HALTED/auto`：`unclassifiable_commitment`、`offer_amount_mismatch`、`identity_conflict`（classifier 的 provenance／attempt／evidence 衝突）、`venue_lent_above_ledger`、`command_rate_exceeded`（只數被拒的 submit；被拒的 cancel 等下一個 token，從不累計成停機）。觸發是同步記錄，guard 立即擋新單；受監督的 task 在鎖外寫 HALTED，就這樣，不碰 venue。自動 HALTED 在條件消失後自動解除（ADR 2026-09-26 auto-halt-resumes-when-condition-clears）：停滿 15 分鐘，且停機後連續 3 個被接受、沒有任何 trip 的 snapshot（`_protect` 回報 `observe_clean`；任何 trip 清空計數），同一個 task 寫 `ACTIVE/auto`（actor `auto-resume`，reason 帶 snapshot 序號）。DB trigger 以 DB 時鐘檢查 15 分鐘與「24 小時內最多 2 次」，超過就維持停機並發 `auto_resume_limit_reached`。operator 的 HALTED 一律寫新列蓋過 `HALTED/auto`（`restates()`），永不自動解除。classifier 衝突類在條件持續時每輪都會再觸發、snapshot 不被接受，所以維持停機；`venue_lent_above_ledger`（比相鄰 snapshot 的變化量，觸發後基準重設）與 `command_rate_exceeded`（停機時不送單）停機後無法重新觀測，實質是「未再發生」即恢復，靠 24 小時 2 次上限擋住反覆發生的 bug（ADR D5）。「借出額高於帳本」在 acceptance 以 venue id 對帳（`ledger/conservation.py`、`_internal/conservation_facts.py`）：新 basis 的每個 symbol 對上一個 accepted basis——新增借出 = 各筆借出（依 period＋opening，沒有則依 id；venue 把一筆 loan 換成同額 credits 不算新增）的增加量總和，借款結束／縮小不是異常也不抵銷增加；區間內開了又關的借出（不在上一個也不在這次的 active，但在這次 observation 的 credit history 且開始於上一個 query 之後）也計入新增借出，loan 與 credit 同樣算借出；成交 = 每個 offer id 在區間內成交量（上一個 observation 的剩餘，新 offer 則為原始額，減去這次的剩餘或 terminal history 的結束剩餘），並以這次 observation 的 funding trades 交叉檢查，兩者不一致，一律 fail-closed。offer 消失（P 在簿上、這次不在 active）且 history 沒有紀錄時：adapter 依 id 向 venue 點查（`{"id":[…]}`，每個 cycle 重試；offers 的 windowed history 依 MTS_UPDATE 分頁，兩者是兩份證據）。查得到 terminal 列就照常對帳。沒有 terminal 答案的原因不論是 `not_returned`、`request_failed`、`cap_exhausted`（共用 request budget 用完）或 `unparseable`，都走同一條路：120 秒 grace 內該 symbol 的 offer history 維持 incomplete（整個 observation 不被接受），grace 從本 process 第一次看到該 id 沒有答案起算，重啟重新計時；grace 過後該 id 不再是 incomplete，observation 帶 `unconfirmed_ends`（寫進 observation 的 evidence，basis 從 DB 讀回，同 `history_symbols`；不產生 terminal 列，mirror 不寫 terminal，缺席仍不證明 terminal），並發 `offer_end_unconfirmed` 告警（帶原因）。conservation 只以這次 observation 中該 OFFER_ID 的 funding trades 定它的成交量，且必須精確：trades 涵蓋 P 的起點、P 讀取前後的時鐘容忍帶內沒有 ambiguous trade（possible = certain）、成交量不超過 P 剩餘額；單純撤單沒有 trade，成交為 0。定得出來就照常算（可為 `conserved`），定不出來或不一致仍是 conflict → `unexplained_lending`。判決寫完後再發 `offer_end_judged`（explained／undeterminable、offer id、symbol、成交量與該 symbol 的 verdict），「trades 無法定案」的重評觸發量的就是它。Coverage 有兩種 offer 證據：windowed query（`history_requested_*`、`offer_history_pages`、`history_oldest/newest_mts_created` 只描述它；UNKNOWN matcher 與 R6 只讀這些），以及消失 id 的點查（只對該 id 是 terminal 證據，缺席不是證據，不擴大範圍、不計頁數）；`offer_history_complete` = windowed 抓到底，且每個消失 id 不是查到就是列入 `unconfirmed_ends`。`raw` 由 adapter 產生 JSON-safe 值（精確小數以 `format(v, "f")` 字串保存），ledger 的 `_validate` 拒絕任何非 JSON 值（含 Decimal），不轉換。`unexplained = 新增借出 − 成交`，|unexplained| > 0.01（任一方向）或有不一致即 `unexplained_lending`；否則外來 offer 成交 > 0.01 為 `foreign_lending`（只告警），其餘 `conserved`，首次或沒有前一筆則 `baseline`。判決連同 `lent_unexplained`（有號）、`foreign_executed`、`fill_conflicts` 存在 `accepted_capital_basis_symbol`，不在記憶體跨 snapshot 攜帶；`unexplained_lending` 讓該 symbol 的 capital read 回 `Blocked(venue_lent_above_ledger)`（對應 `VENUE_LENT_ABOVE_LEDGER` trigger），下一個 accepted basis 以它為新基準。writer lock 遺失不是交易決策：`WriterLockWatch` 拋 `WriterLockLostError` 讓 daemon 退出、container 重啟。拒絕開機（schema 不符、policy 讀不到）什麼都不寫、不碰 venue，只發 `venue_offers_may_remain` critical 告警後退出：停機狀態會比原因活得久，修好的下一版不該還要 resume。

**受管 offer 的收斂（`DeploymentReconciler._pull_if_stopped`）**：唯一撤受管 offer 的地方，level-triggered。每個 tick、每個幣別：帳戶 `HALTED`（任何 cause）或 policy `enabled=false` 時，這個幣別不規劃任何新單，並經 command gate 按 venue id 撤掉仍開著的受管 offer（`managed_cancel.ManagedOfferSweep`；受管＝有 provenance，§5）；某次撤單被拒或失敗（含 venue 沒確認），下一個 tick 再撤。停機狀態讀不到時該幣別這一輪不掛也不撤。該停的幣別連續 30 分鐘都有撤不掉的受管 offer（或連受管 offer 都列不出來），或停機狀態連續 30 分鐘讀不到，發 `stopped_offers_standing`（之後每 6 小時；`reconcile_monitors.StoppedOffersMonitor`，只看每一輪的結果、不看撤單為什麼失敗；兩種情況各自計時）。venue 拒絕 key（`ExecutorAuthError`）不算撤單失敗，照其他 venue 寫入一樣讓 daemon 結束。外來 offer 與已成交借款從不碰。

**撤單資格**：`AccountCommandGate.cancel` 走 `SafetyGuardChain.evaluate_cancel`，只跳過 `chain._CANCEL_EXEMPT` 列名的 guard：`capital_policy`、trading-state guard、`offer_envelope` 與 `heartbeat`（market-data freshness：撤受管單不需要市場資料，WS 斷線或開機後尚未見過時，HALTED／policy 停用的 sweep 與 reprice 撤單照樣能做）；受管 provenance、同 scope 的新 UNKNOWN／讀取失敗仍在 admission 與每次 transport 前拒絕撤單。已寫入 attempt 的 submit 在 transport 前走 `evaluate_transport`，仍受 trading state 約束。

**Kill switch（`safety/kill_switch.py`）**：operator 專用（UI kill 請求、`POST /admin/halt`），是唯一的 venue cancel-all。先 commit `HALTED`（寫不進去就不呼叫 venue），再對每個幣別呼叫 `POST /v2/auth/w/funding/offer/cancel/all`，**連手動掛的 offer 一起撤**；幣別＝設定的 symbols，加上有 open uncertainty 或 mirror 上仍有 live offer（受管、外來或 conflict）的 symbols；只需 writer lock，不經 command gate；每次呼叫在 `funding_cancel_all_audit` 留 `requested` 與一筆終態，UI kill 觸發的列帶該請求的 `operator_request_id`（`/admin/halt` 與自動保護為 NULL；重送 kill 不寫新 trading state，這是它與 venue 呼叫的唯一連結）；venue 失敗不回滾 HALTED，再 kill 一次即重試（`/admin/halt` 在未全數完成時回 502）。UI kill 的 cancel-all 在請求 commit 之後才跑，process 在這之間停掉或出錯時，`TradingControlWorker.idle()` 依耐久列補跑：最新一筆 applied kill 寫下（或沿用）的 HALTED 之後沒有 ACTIVE（以 trading_state id 排序，不比時間），且 kill 之後 cancel-all 目前涵蓋的每個幣別都以一筆終態 audit 結尾——缺列或最後是 `requested`（venue 呼叫被切斷）就算沒做完；任何人跑的都算，`/admin/halt` 也算，就以該請求的 `operator_request_id` 補跑一次並發 CRITICAL `kill_cancel_all_caught_up`；每個 process 對同一請求只補一次。不依賴資料庫的 break-glass 是停掉 bot container。

**真錢 guard 不變式（`assert_live_guard_invariant`）**：`BFX_PHASE=live` 啟動時強制 trading-state/auth/heartbeat hard guards 全開，且必須有 `pre_trade_limits.command_rate`；每幣別的包絡在 DB policy，缺包絡的幣別由 `OfferEnvelopeGuard` 擋單。

**Config 不可熱載**：`SafetyConfig` 啟動時讀一次（`BFX_SAFETY_CONFIG`，預設 `configs/safety.live.yaml`），改 threshold 需 redeploy。

**/healthz liveness**：HTTP server（port 8080）是 daemon TaskGroup 裡的一個 task，跑在同一個 event loop 上。Liveness sub-task（own-loop progress，見下方 Heartbeat）staleness 致命 → daemon 自行退出，由 compose 的 `restart: unless-stopped` 重啟；Activity-class 與 dependency freshness 只發觀測事件、不致命。`bfx-deploy` 部署時以 `/healthz` 做 health wait（bot 300 s）。現行 `deploy/vm/docker-compose.app.yml` 沒有 Docker healthcheck，也沒有 autoheal label；沒有 `willfarrell/autoheal` 之類的外部探活 sidecar，因此 restart 只來自 process 退出，不來自外部探活；`/healthz` 對外只用於部署 health wait 與告警。會令 bot 退出（由 restart policy 重啟）的來源只有：liveness sub-task 超過 3 倍 threshold（`FatalError`）、event loop watchdog（`_exit(1)`）、writer lock 遺失（`WriterLockLostError`，含資料庫斷線撐過一次 refresh，見下方 Writer lock）、periodic reconcile 遇到 venue 拒絕 key（`VenueCredentialRejectedError`，exit 78）、`ExecutorAuthError`（exit 78；生產路徑上目前都被呼叫端的 catch-all 吞掉，只有測試 harness 走到）、開機時拿不到 writer lock（exit 75）、其他 TaskGroup 例外，以及拒絕開機（exit 1）。開機時 venue 拒絕 key 不退出，進憑證恢復模式（上方 3d），它的出口是乾淨重啟（exit 0）。venue 或資料庫連不上本身不是退出的理由。

**Event loop watchdog（`core/loop_watchdog.py`）**：event loop 被同步程式碼卡住時，`/healthz` 與 `scan_staleness` 都在同一個 loop 上、都不會執行，所以由 loop 外的計時器處理：`faulthandler.dump_traceback_later(T, exit=True)`（C thread，不需要 loop 也不需要 GIL），由 loop 上的 `LoopWatchdog.run` 每 T/4 重新上膛；loop 停滯超過 T 秒 → 把所有 thread 的 traceback 寫到 stderr 並 `_exit(1)`，由 container restart policy 重啟。`apps.bot._run` 在 `build_daemon` 之前啟動它（涵蓋 build 與 boot observation），它跟隨 daemon 的 stop event：stop 一被設定（SIGTERM／SIGINT、`BFX_RUN_DURATION_HOURS`）就 `cancel_dump_traceback_later`，graceful drain 再久也不會被殺；process 結束時一律取消。T 來自 `BFX_LOOP_WATCHDOG_S`（預設 120；非正數或非數字拒絕開機）。`bfx_event_loop_lag_seconds` 記錄最近一次重新上膛的等待比預期晚醒多少秒。

**Run 紀錄與不乾淨退出告警（`observability/bot_runs.py`，表 `bot_runs`，migration `8ac3b44460fc`）**：watchdog 的 `_exit`、OOM kill、SIGKILL、segfault、主機當機都來不及在 process 內發告警；Docker 沒有 bot 可讀的 socket，所以由下一次開機當觀察者（對應 k8s 的 restart 計數→Alertmanager、systemd `OnFailure=`）。`apps.bot._run_daemon` 在 `build_daemon` 之後（已持有 writer lock，只有 single writer 會寫）呼叫 `BotRunRecord.start`：同一個 transaction 裡把同 scope（帳戶＋環境）所有沒有結束紀錄的 run 標成 `unclean`，再插入自己這一列（run id、`started_at_ms`、`BFX_SOURCE_REVISION`、`BFX_IMAGE_DIGEST`、host、pid）；commit 後每個被標記的 run 發一次 `previous_run_unclean`（CRITICAL）告警。因為已標記，下一次開機不會重發。結束紀錄在 drain 完成之後、釋放 writer lock 之前寫入（`finish`）。退出路徑上碰資料庫的兩步——寫結束紀錄、`writer_lock.release()`——都經 `core/bounded.run_bounded` 各等最多 5 秒：工作在自己的 task 裡跑，逾時就 cancel 並放著不等它收尾（`asyncio.timeout` 只取消一次、還會等 rollback／close，資料庫停止回應但 socket 沒斷時會跟著卡住）；放掉的 writer lock 連線死掉時 server 會釋放 session lock。兩步加上 `alerts.shutdown` 的 5 秒都在 compose `stop_grace_period` 30 秒之內。結束原因：`daemon.run` 正常返回或被取消（SIGTERM／SIGINT、`BFX_RUN_DURATION_HOURS`、開機等待中被停止、憑證恢復模式的出口）→ `clean_stop`；`ExecutorAuthError`、`VenueCredentialRejectedError` 與其他 TaskGroup 例外 → 已開機為 `fatal`、未開機為 `boot_refused`（這些路徑本來就發 `daemon_fatal`／`boot_refused`）。`build_daemon` 內的拒絕開機與 exit 75（拿不到 writer lock）發生在插入之前，不留紀錄。沒寫到結束紀錄的 run（watchdog、OOM、kill，或 `finish` 本身失敗，例如資料庫已斷線的 `WriterLockLostError` 退出）由下一次開機回報；後者是多一次告警，不是漏報。`start`／`finish` 失敗只記 log，不擋開機或退出。Grants：`bfx_bot` 只有 SELECT、INSERT 與兩個結束欄位的 UPDATE，web API 無權限；有 realm guard。每次重啟一列，沒有清理（repo 沒有這類 run 歷史的保留機制，量極小）。Docker restart count 拿不到（沒有 docker.sock），不記。

**`/readyz` trading readiness**：`/healthz` 只回答 process liveness；`/readyz` 回傳 `200 {"trading_ready": true, "reason": null}` 或 `503 {"trading_ready": false, "reason": <stable reason>}`。`TradingReadiness` 有兩個輸入：最近一次 execution decision（book、model 或 audit dependency 不可用 → `set_blocked`；READY → `set_ready`），以及 dependency freshness。這個 process 的依賴（`ws_data`（`skip_ws` 時沒有），以及 `db`）在建構時就是過期（開機後從未見過 = not ready）；`HealthMonitor.scan_staleness` 每 30 s 以 `dependency_is_stale` 標記過期者（`set_dependency_stale`），但從不清除；清除由依賴自己的成功回應立即完成（`freshness.dependency_answered`：book feed 有新鮮 frame 的那次 poll——boot 前就在跑，所以 boot 完成時 `ws_data` 通常已經清掉——以及 keepalive 成功的那次 ping）。keepalive 在開機時先 ping 一次、之後每 5 分鐘一次，所以資料庫恢復後最多晚一個 keepalive 間隔（5 分鐘）才回到 ready，這段延遲來自 keepalive 間隔，刻意保留。任何 dependency 過期時 snapshot 一律 not ready，reason `dependency_stale`、dependency 為過期者中名稱最小的一個，無論最近的 decision 為何。它供 operator status/metrics（`bfx_trading_ready`）告警，不會令 restart 發生；真正擋送單的是 per-submit 的 guard 與 gate。

**Execution observability**：固定 structured event names 為 `funding.execution.eligibility`、`funding.execution.blocked`、`funding.execution.submitted`、`funding.book.snapshot_invalid` 與 `funding.fill_model.unavailable`。每筆帶 decision/reconcile id、policy、outcome、reason 與 bounded evidence；不含 secret 或未界定 exception text。Prometheus 使用 `bfx_execution_decisions_total{outcome,reason,policy}`、`bfx_execution_audit_persist_failures_total`、`bfx_funding_book_snapshots_total{result}`、`bfx_funding_book_snapshot_age_seconds`、`bfx_execution_gate_duration_seconds`、`bfx_trading_ready`。cell、symbol、candidate rate、artifact hash 與完整 book evidence 僅留在 logs/audit，絕不成為 metric label。

**Telemetry 與 diagnostics 分流**：operational telemetry（SIGNAL／HEALTH_CHECK／ORDER_SUBMIT／lifecycle 與上述 execution events）只寫成 log record（`observability/stdout_sink.py`，logger `bfx_funding_bot.events`，訊息本身是事件的 JSON，落在 process log 那一行的 `msg` 字串裡），由容器 log driver 收集，沒有第三方 log 平台 client；metrics 走 Prometheus，OTLP tracing（`observability/tracing.py`）預設關閉且 fail-open。forensic 的 DECISION／SAFETY_TRIGGER／CANCEL_AUDIT 由 `DiagnosticsSink`（`execution/diagnostics/sink.py`）寫 `diagnostics` 表：每筆**自己開一個 transaction**（`session_scope`，絕不搭 command transaction），失敗只記 log、永不往上拋，未列在 `_KIND_BY_EVENT_TYPE` 的事件直接丟棄。

**Process log 與安全事件（9j，`core/log_format.py`、`core/security_log.py`）**：bot（`apps/bot.py:main`）與 web API（`apps/webapi.py` import 時；lifespan 只套 `LOG_LEVEL`）都呼叫 `configure_logging(service)`：root logger 掛一個寫 stderr 的 handler，每筆 record 一行 JSON：`ts`（UTC ISO-8601、毫秒、`Z`）、`level`、`service`（`bot`／`webapi`）、`logger`、`msg`（`record.getMessage()`，原本的訊息文字），traceback 在 `exc`，呼叫端 `extra=` 的欄位原樣成為欄位（與核心欄位同名時改名 `extra_<名>`）。編碼用 `json.dumps(ensure_ascii=True)`：CR、LF、其他控制字元與 U+2028／U+0085 都被跳脫，request 帶進來的值無法另起一行偽造 log（F37）。沒有新依賴。uvicorn 的 logger 交給 root：web API 在 uvicorn 設定完自己的 logger 之後才 import app，所以 `configure_logging` 清掉它們的 handler、改成往上傳；bot 的 healthz 以 `log_config=None` 建 `uvicorn.Config`，不再裝回文字 handler。root 已經有別人的 handler（pytest 的 capture、CLI 的 `basicConfig`）時不接管，與 `basicConfig` 相同。遮罩不在 formatter：alert 文字在送進 log 前已去掉 secret，httpx 的 Telegram URL filter 改寫 record，Sentry 的 `before_send` 照舊處理 breadcrumb（含 extra 欄位）。Grafana 規則（homelab，`{container="bfx-bot"}` 的行數、`|= "deployment_skip"`、`|~ "deployment_submit_rejected|deployment_submit_error"`）比對的是整行原文，事件名仍在 `msg` 裡，所以不受影響。安全事件由 logger `bfx.security` 以 WARNING（開機拒絕為 CRITICAL）寫出，欄位 `event`、`reason`，以及已知時的呼叫者（Serve 轉送的 tailnet login、capability 帶的 node user ID、operator `user_id`），從不記 token、帶 token 的 header 或 request body，request 來的字串截到 200 字：`access_denied`（web API `require_operator` 的兩種 401、帳戶不是成員或 viewer 寫入的 `account_write_required`、bot `/admin/*` 的 401／403 含 peer 位址）、`request_rejected`（ingress 的 `host_not_allowed`／`cross_site_refused`／`json_required`，含失敗的 header 名與值）、`rate_limited`（429，含 bucket 與 `retry_after_s`）、`boot_refused`（web API 的四種拒絕開機；bot 未開機前的拒絕只記例外型別，訊息在已遮罩的 `boot_refused` 告警裡）、`admin_halt`（`actor`、`halt_reason` 是欄位，不進訊息）。uvicorn access log 仍有每個請求的狀態碼，安全事件補上原因與身分。

**Writer lock（`core/writer_lock.py`）**：兩個 venue 的 daemon 開機時對 Postgres 取 session-level advisory lock，key 為 `blake2b("bfx-writer:{exchange_account_id}")` 的 signed int64（不用 process-salted `hash()`；key 只由 namespace 與帳號導出、不含 env，環境隔離靠一庫一 realm，ADR 2026-11-08-drop-realm-columns D6）；被別人持有 → `WriterLockUnacquired` → exit code 75（`EXIT_CODE_WRITER_LOCKED`）。帳戶的 per-transaction scope lock（`pg_advisory_xact_lock`，原語在 `core/xact_lock.py`）用不同 namespace（`bfx-writer-xact`，同樣是 namespace＋帳號），兩者不互等。scope lock 只有一個 owner：只有 `ledger/_internal/clock.lock_scope` 能 import 原語（import-linter `xact-lock-owner`），其他取鎖處（寫入者 operator request worker、trading state 轉移、capital amendment、`scripts/amend_capital_policy.py`）都經 composition root 注入的 ledger `ScopeLock` 取得（bot 由 `apps/bot_ports.build_capital_ports`，scripts 由 `build_policy_ports`；兩者都經 `ledger.wiring.build_scope_lock`）；`CapitalAuthority.read(session=…)` 的加鎖讀取（command gate 的 `CapitalPolicyGuard`、reconciler、trading status 讀有 cell 的 symbol）在 ledger 內部取鎖；`read_policy` 不取鎖。scripts 在 R11 之前由 `tests/architecture/test_import_contracts.py` 擋直接 import 原語與任何模組的 `wiring`（ADR 2026-10-19 D4）。`trading_state` 的 insert trigger 另取一把 DB 端的 advisory lock（`hashtextextended('bfx-trading-state:' || exchange_account_id)`，migration `2e835b6f4c12` 起；`545b2877e9bd` 起 key 不含 env），讓 id 依決策順序遞增、轉移規則由 DB 驗證；`TradingStateRepository.transition` 的順序固定是先 scope lock、後 trigger 的鎖。每筆真錢 submit 前 `WriterLockGuard.verify_held()` fail closed；`_writer_lock_liveness_loop` 每 30 s 以 `WriterLockWatch.check()` refresh（連線斷掉時重取），refresh 後仍未持有 → `WriterLockLostError`，daemon 退出、container 重啟；不寫 trading state。重啟後開機時若鎖仍被別人持有，`acquire` 以 exit 75 退出，由 restart policy 再啟動、再試，開機不會在 process 內等鎖。資料庫斷線撐過一次 refresh 也走這條（refresh 重取失敗）：這是 single-writer fencing（租約失去就立刻停止行動），刻意保留；重啟後由 `wait_for_database` 在 process 內等資料庫回來，不會 crash-loop。boot observation 重試前同樣先 `WriterLockWatch.check()`。

**Heartbeat：liveness vs activity vs dependency（`core/health.py`、`apps/runtime/health_monitor.py`）**：每個 sub-task 只屬於一類（import 時 assert 三類互不重疊）。`LIVENESS_THRESHOLDS` 的 beat 只代表「這個 task 自己的迴圈完成了一輪」，從不代表「外部依賴有回應」：`ws` 90 s（市場資料的 candle WS poller 每 15 s 一輪，`MarketDataRuntime._ws_freshness_tick`）、`candle_writer` 65 min（每個取出的 candle，不論 upsert 成敗，及佇列空著時每 60 s）、`scheduler` 65 min（每一輪，不論 callback 成敗）、`health_check` 6 min、`db_keepalive` 7 min（每次 ping 嘗試，不論成敗）、`periodic_reconcile` 270 s（每個 tick 之後）。超過 3 倍 threshold → `FatalError` → TaskGroup 結束 → process 退出、由 container restart policy 重啟——這只發生在 task 卡在永不返回的 await；loop 本身被卡住由上方 event loop watchdog 處理。`DEPENDENCY_THRESHOLDS`（只在依賴有回應時跳動：`ws_data` 90 s＝帳戶的 book feed 60 s 內實際收到過 frame、`db` 7 min＝keepalive `SELECT 1` 成功；過期判斷一律 `dependency_is_stale`，與 `HeartbeatGuard` 同一份）過期只發 degraded／down 觀測事件（只在 severity 轉換時）並令 `/readyz` not ready，永不致命、永不令 `/healthz` 503：重啟修不好 venue 或資料庫，只會在開機時再撞上同一個 outage。依賴斷線期間擋送單的是 `HeartbeatGuard`（`ws_data`）、book freshness gate（`BFX_BOOK_MAX_AGE_SECONDS`）與 execution gate 的 audit commit（資料庫不通 → `execution_audit_unavailable`）。`ACTIVITY_THRESHOLDS`（reactive，靜市場時合法不跳：`safety_chain`、`executor`、`writer_lock`）同樣只發轉換事件、永不致命——把 reactive task 接到 liveness 就是 2026-05-26 idle-market restart loop 的成因。auth WS 健康同樣只觀測、不驅動 restart。未登記的 sub-task 名稱在 `scan_staleness` 以預設 60 s 計、可致命，`/healthz` 不看。

---

## 7. DB Schema（key tables）

migration 只往前走：新 migration 的 `downgrade()` 預設拒絕，需要升級前狀態的測試在上一版 schema 上 seed 再升級（[ADR 2026-10-08](../docs/adr/2026-10-08-forward-only-migrations.md)）。

```
-- ledger（modules/ledger/tables.py；journal 與觀測表由 trigger 拒絕 UPDATE/DELETE/TRUNCATE）
capital_authority_epoch (insert-only；最新 epoch_seq 決定 authority ∈ {legacy, ledger})
  epoch_seq, authority, set_at_ms, actor, reason, evidence

capital_command_clock  (每 scope 一列，可 UPDATE 的單調計數；attempt、outcome、resolution、cancel 都推進它)
  PK (exchange_account_id), revision

ledger_observation_query (每次 cycle 一列)
  PK query_id; UNIQUE (scope, query_revision); started_at_ms, start_revision

ledger_observation     (兩次相同讀取的結果；accepted 或 fenced)
  PK id; query_id UNIQUE FK; accept_revision, origin{venue|legacy_seed},
  *_complete coverage flags, history/trades requested ranges, first_digest = confirmation_digest,
  accepted, evidence
  + 子表 ledger_observation_wallet / _offer / _credit / _offer_history / _trade

venue_offer_mirror / venue_credit_mirror (可變；只在 accepted observation 的同一 txn upsert)
  PK (scope, venue id); last_accepted_observation_id,
  present_in_latest_accepted_snapshot; venue_offer_mirror 另有 terminal_evidence_id, terminal_kind
  -- 缺席不證明終結：offer 的 terminal 只來自 history 列，且一寫定終身。

submission_attempt_journal (每次 venue submit 一列，送單前寫入)
  PK attempt_id; execution_decision_id UNIQUE FK execution_decisions;
  scope, symbol, cell_id, attempt_seq (UNIQUE per scope), normalized_payload, payload_sha256,
  basis_id, policy_revision_id | seed_provenance (恰好一個), authorization_evidence, started_at_ms;
  generated: intended_amount, match_rate, match_period_days, match_offer_type, match_flags
transport_outcome_journal (每 attempt 至多一列)
  PK attempt_id FK; kind{ack|rejected|not_sent|unknown}, venue_offer_id, reason, completed_at_ms
execution_resolution_journal (UNKNOWN 或 quarantine 的結案)
  PK id; attempt_id | quarantine_id; action{bound_to_venue|not_accepted|manual},
  venue_offer_id, observation_id, actor_kind, actor_id, operator_request_id, resolved_at_ms
  -- operator_request_id 以兩條 MATCH SIMPLE 複合 FK（經 attempt_id、經 quarantine_id）指向請求的
  -- (request_id, scope, uncertainty_id)：結案的對象必須是請求點名的那筆；每個請求至多一列。
quarantine_opening / quarantine_member
  quarantine_id, symbol, intended_amount, opened_revision, source_attempt_id;
  member (source_kind{offer|credit|loan}, venue_object_id, observation_id, amount_at_join)

accepted_capital_basis (每個 accepted observation 一列，同 txn 寫入)
  PK id; observation_id UNIQUE; accept_revision, attempt_seq_high_water, scope_block, digest
  + accepted_capital_basis_symbol（含 block 與 conservation verdict）/ _cell / _credit /
    _credit_cell（歷史表：新 basis 不寫入、授權讀取不讀，只有還原驗證的 digest 涵蓋）/ _attempt（classification）/ _quarantine
  _symbol.unattributed_credits 與 _credit.attribution_basis：已刪除（migration dc9d9290c2c0，D1）

uncertainty_resolution_requests (CLI→daemon 裁決請求；bfx_operator 只 INSERT 請求欄位，webapi 只讀)
  request_id, scope, uncertainty_id, action, observation_id, venue_offer_id, decision,
  reason, requested_by, created_at_ms, state, ...

execution_decisions    (append-only pre-trade audit；不是 ledger 事實)
  decision_id, reconcile_id, exchange_account_id,
  outcome, reason_code, failed_dependency, signal_rate, applied_rate,
  amount_usdt, period_days, market_snapshot_evidence, model_evidence,
  safety_result, execution_policy, service_version, config_hash,
  occurred_at_ms, recorded_at

trading_state          (append-only 交易狀態；帳戶層停機的唯一權威)
  PK id（insert trigger 在 scope lock 下指派，id 序即決策序）
  exchange_account_id (FK RESTRICT),
  state{ACTIVE|HALTED}, cause{operator|auto}, actor, reason, created_at_ms, legacy_halt_id,
  operator_request_id
  -- operator_request_id：寫下這列的 operator 請求（NULL＝自動保護或 /admin/halt；restate 不寫列），
  -- 複合 FK (operator_request_id, scope) → trading_control_requests，partial UNIQUE。
  -- state/cause CHECK 為 NOT VALID：5b1e7c9d2a40 之前的列保留原本的 REDUCING／material_deploy。
  -- trigger 只准 operator 結束 HALTED，並拒絕 UPDATE/DELETE/TRUNCATE；bfx_bot SELECT/INSERT，bfx_webapi 只有 SELECT。
  -- legacy_halt_id 指向 release_archive.trading_halt 的來源列（無 FK）。

legacy_archive.*      (切換前 legacy authority 的 12 張凍結表；migration c2d3e4f5a6b7)
  event_log, event_prefix_hashes, projection_heads, position_state, venue_offer_state,
  venue_credit_state, reconcile_observation, offer_claims, submission_attempts,
  execution_uncertainties, capital_snapshot_queries, capital_snapshots
  -- 整張 SET SCHEMA（列、約束、索引、owned sequence、表間與指向 public 的 FK）；statement trigger
  -- archive_frozen 拒絕任何人（含 owner）的 INSERT/UPDATE/DELETE/TRUNCATE；
  -- 非 owner 權限全部撤銷：bfx_webapi 只有 USAGE＋event_log 8 欄 SELECT（archived history），
  -- bfx_cutover_reader 的欄位讀取由 d3e4f5a6b7c8 撤銷（群組一併 drop），bfx_bot 什麼都沒有。
  -- manifest：每表列數、to_jsonb 排序後的 SHA-256、撤銷的權限（downgrade 依此授回）；拒絕寫入。
  -- 終局：dump 到 offsite 後 DROP（trigger：Will 放棄切換前的 History）。

release_archive.*     (已退役 release ceremony 的真錢紀錄；migration c74d45a54e46)
  trading_halt, canary_command_permits, release_sessions, release_session_audit（c74d45a54e46）;
  deployment_approvals, trading_control_requests_v1, trading_state_probation（5b1e7c9d2a40）
  -- 原表連同欄位、約束、索引與指向 public 的 FK 整張移入（SET SCHEMA），statement-level
  -- trigger 拒絕任何寫入；manifest 記每表列數與依 PK 排序的 to_jsonb 內容 SHA-256，可重算驗證。
  -- 任何 app role 都沒有 schema USAGE；DB owner 直接以 SQL 查詢；downgrade 原樣搬回 public。

trading_control_requests (webapi→daemon 請求；webapi 只 INSERT 請求欄位)
  request_id, action{resume|kill}, reason, requested_by,
  created_at_ms, state{requested|applied|rejected|failed}, processed_at_ms,
  outcome_reason
  -- 每個 scope 至多一筆 pending（kill 另有自己的一格）；runtime role 對請求欄位沒有 UPDATE 權（欄位級 grant），
  -- 每次 UPDATE 都必須是 state 從 requested 轉一次終態（trigger，owner 亦同）。
  -- 結果的效果反向指回請求：trading_state.operator_request_id、funding_cancel_all_audit.operator_request_id
  -- （請求表原本的 trading_state_id 由 41cec7caf291 移除）。

capital_policy_requests (webapi→daemon 幣別啟停請求；migration 7d2a9c4e6b13)
  request_id, exchange_account_id, symbol, action{enable|disable},
  reason, requested_by, created_at_ms, state{requested|applied|rejected|failed},
  processed_at_ms, outcome_reason
  -- 同一幣別同一動作至多一筆 pending；套用寫出的 revision 以 operator_request_id 指回請求，
  -- unchanged 不寫 revision、也沒有效果列（請求表原本的 policy_revision_id 由 41cec7caf291 移除）。
  -- 與 trading_control_requests 分表：kill 不與它共用佇列或 pending 格；kill 套用時把等待中的 enable 標
  -- superseded_by_kill，disable 照常套用。

capital_policy_revisions / capital_policy_heads (append-only 版本化 CapitalPolicy；head 是唯一可變指標)
  -- revisions.operator_request_id：套用的請求（NULL＝owner script），複合 FK
  -- (operator_request_id, scope, symbol) → capital_policy_requests，partial UNIQUE（一個請求至多一個 revision）。
  -- bfx_bot：revisions SELECT/INSERT、heads SELECT + UPDATE(revision_id, revision)，trigger
  -- guard_runtime_policy_revision／guard_runtime_policy_head 把非 owner 的寫入限縮成只切 enabled；
  -- bfx_webapi 只有 SELECT（overview 列出 policy 與包絡）。

funding_cancel_all_audit (append-only；kill switch 每次 venue cancel-all 的紀錄)
  PK id, exchange_account_id, trading_state_id, operator_request_id,
  attempt_id, currency, phase{requested|acknowledged|rejected|failed|skipped},
  venue_status, detail, actor, occurred_at_ms
  -- 每個 attempt 一筆 requested、至多一筆終態（partial unique）。trading_state_id 與 operator_request_id
  -- 都是含 scope 的複合 FK；operator_request_id 為 NULL＝/admin/halt 或自動保護。

diagnostics            (非 SoT forensic, prunable)
  exchange_account_id, kind, payload(JSONB),
  occurred_at(TIMESTAMPTZ), recorded_at

funding_candles        (訊號層輸入)
  PK (symbol, timeframe, period_agg, mts)
  is_final, first_seen_at_ms, finalized_at_ms
  -- is_final=false 的列仍在成形中（venue 會用同一個 mts 反覆推送不同 close）。
  -- 只有 is_final=true 可餵策略；upsert 對已定稿列是 no-op（見 I-CI）。

funding_candle_revisions (定稿後被拒寫入的證據，每個被拒的值一列)
  PK (id)；UNIQUE (symbol, timeframe, period_agg, mts, rejected_close) NULLS NOT DISTINCT
  -- 多個寫入者（WS 重連 gap-fill、worker 的 boundary gap-fill、重跑）會再看到同一個值：
  --   ON CONFLICT DO NOTHING，只留第一次觀察；X→Y→X 的第二個 X 不留列。
  observed_at_ms(knowledge time), rejected_close, final_close
  -- 用來回答「venue 到底會不會修訂已收盤 bar」。長期為空 = bitemporal 層可降級。

config_regime          (非 SoT telemetry, prunable, 每次 daemon boot 一筆)
  PK (exchange_account_id, recorded_at_ms)
  clamp_enabled (legacy telemetry; always false), reprice_enabled,
  git_sha
  用途：flag flip 需重啟（config boot-immutable），boot 即為 regime
  boundary；供 execution-quality（fill latency、realized APR）歸因對應
  的 flag regime，不必等 weekly window 累積。

exchange_accounts      (money-domain aggregate root；accounts/tables.py)
  PK id (UUID, immutable；ORM 拒絕改寫), venue, label,
  lifecycle_status{active|halted|retired}, created_at, retired_at
exchange_account_memberships
  PK (exchange_account_id FK RESTRICT, user_id), role
exchange_account_credentials (AEAD 加密；AAD = canonical account UUID)
  PK id (UUID), exchange_account_id FK RESTRICT, venue, api_key,
  secret_ciphertext/nonce, wrapped_dek/dek_nonce, key_version, lifecycle_status,
  operator_request_id FK credential_rotation_requests（輪替產生的列；其他為 NULL）
  UNIQUE partial (exchange_account_id, venue) WHERE lifecycle_status = 'active'
credential_rotation_recipients (每次 bot run 一把 HPKE X25519 公鑰；runtime 不可改／刪)
  PK recipient_id, exchange_account_id, run_id FK bot_runs,
  public_key (32 bytes), created_at_ms
credential_rotation_requests (operator outbox；sealed_credential 只有該次 run 解得開)
  PK request_id, recipient_id FK, replaces_credential_id FK credentials,
  sealed_credential, label, reason, requested_by, state/processed_at_ms/outcome_reason
  UNIQUE partial (exchange_account_id) WHERE state = 'requested'

funding_stats          (Bitfinex /v2/funding/stats/{symbol}/hist)
  PK (symbol, mts)；symbol 一律帶 `f` 前綴（`fUSD`/`fUST`）
  -- endpoint 實測上限 limit=250（≥500 回 HTTP 500，官方文件的 10000 是
  -- candles 的上限）；client 與 backfill 預設 page 250，回傳 < page 即到底。
fill_rate_stats        (fill-rate 學習結果；lending/tracking/tables.py)
  PK (source, symbol, period_agg, horizon_h, spread_bucket_bps)
  artifact_hash FK fill_rate_model_artifacts（source 不同的列不混用）
perp_funding_rates     (外部訊號；external_signals/tables.py)
  PK (venue, symbol, mts)
liquidations           (外部訊號)
  PK (venue, pos_id, mts, is_match, is_market_sold)

projection_audit.runs / rows / receipts (projection cutover 的不可變 archive；
                        migration f8c2d4e6a901，不在 runtime create_all)
  -- runs 必須以 complete=false 建立，只允許一次「→ complete」更新，且須在同一
  -- transaction 完成（deferred constraint trigger `complete_at_commit`）；rows 只能在
  -- run 未完成時 INSERT，receipts 只能在完成後 INSERT；任何 UPDATE/DELETE/TRUNCATE
  -- 皆由 trigger 拒絕；schema/table/function 對 PUBLIC REVOKE ALL。
  -- `core/schema_head.py` 把它列為跨 migration 契約（ARCHIVE_CONTRACT_BASE）。
```

**Alembic**：遷移在 `backend/alembic/versions/`。Halt 1 先套用 additive
revision `8a1b2c3d4e5f`，完成 identity cutover（一次性工具 `cutover_identity.py`，已用畢並在 S1-8 D4b
刪除）後才套用 contract revision `9b2c3d4e5f6a`。一般部署仍使用
`cd backend && uv run alembic upgrade head`；`alembic/env.py` 在套用前設
`lock_timeout=5s`、`statement_timeout=60s`，並以 `pg_try_advisory_lock` 序列化 migration
（已有另一個 migration 持鎖就立刻失敗，不排隊）；驗證無 drift 使用
`uv run alembic check`。contract revision 會在 DDL 前拒絕 NULL UUID、未映射
realm、孤兒 FK 或非零 legacy scaffold，且為 forward-only（rollback 使用
verified backup/PITR + venue reconcile，不使用 downgrade）。

### Projection audit archive

`projection_audit.runs` / `rows` / `receipts` 是 2026-09 projection cutover（Halt 2）的不可變
archive（ADR 2026-09-10）。產生與驗證它的一次性工具（`cutover_projection`、
`verify_projection_archive`、`projection_cutover/*`）已在 S1-8 D4b 隨 baseline drill 的 legacy
驗證刪除；表、trigger 與 ORM（`projection_cutover/tables.py`，alembic 比對用）保留。

### Offsite DR source of truth

PostgreSQL WAL archive 與 base backup 以 **pgBackRest** 寫入 private Cloudflare
R2 repository；tracked config 不含 endpoint、bucket、credential 或 cipher
passphrase。`status.sh`、`preflight.sh` 與 isolated restore drill 只產生 bounded、
redacted、`measured: true|false` evidence，供營運者與 freshness 告警核對 RPO、RTO 與
ledger 驗證（還原副本對 production 的有界 digest＋唯讀 boot check），而不是用設定存在或檔案存在推定可恢復。
DR 狀態不擋交易或 resume（ADR 2026-09-25 D6）。

Isolated restore 的 staged boundary 固定如下：Compose 只以 `restore-data` 作為
logical volume key，由 runner 注入 generated external volume name；production
正式資料 volume 永不成為 restore target。`restore-db` 先同時加入 generated internal
network 與 temporary R2 egress network，healthcheck 後須以 SQL role `bfx` 在既有
baseline DB 確認 `pg_is_in_recovery()=false`（同一 global deadline），才斷開
R2 egress，核對 membership 恰好只含 generated internal network。
runner 透過 local socket 以 OS user `postgres`、SQL admin role `bfx`
連入 existing restored database，建立 ephemeral verifier role；verifier 不取得
R2 credential、application secret 或 Bitfinex connectivity。所有 container-side
pgBackRest/psql command 都使用 `--user postgres`，production PostgreSQL 則以
`archive_timeout=60s` 確保低寫入量時仍有 bounded WAL archive latency。

Stanza 固定 `pg1-user=bfx`；health/recovery/bootstrap/schema/capture 同用 SQL
`bfx`，不靠 DR `POSTGRES_*` initialization。所有 Compose subprocess 使用 sanitized
env，移除 ambient `DR_*`、`DATABASE_URL`、`POSTGRES_*`、`BFX_*`、`COMPOSE_*`，
保留 PATH／Docker transport。Verifier container 使用 generated name，啟動 attempt
前標記 cleanup eligibility；timeout 後仍須独立清理，先於 networks，整體 cleanup
仍受獨立 30 秒 deadline 約束。

pgBackRest 2.60.1 info 的 `timestamp.start/stop` 是 strict integer epoch；
stanza/repository `status.code` 必須為 integer 0。Smoke raw stdout/stderr 只進
trap-cleaned private temp，輸出固定 markers。Backup refresh 先失效舊 evidence；
atomic persistence 遇 ENOSPC 亦須 remove/truncate 舊綠燈，wrapper 失敗不得 cat 舊報告。

每次 measured restore 都驗 ledger（ADR 2026-10-06-ledger-restore-verification-replaces-prefix-test）：
W 取自還原副本，production 在 W 以內的 append-only ledger 列就是 baseline，不需要 operator
擷取 baseline 檔，也不需要停寫。每月與變更觸發的 `--restore-test` 還原最新 backup 到 archive
尾端；operator 的驗收演練（Halt 2、事故驗收）以 `--backup-label`（可加 `--target-time`）指定
backup 與 PITR target，跑同一套驗證，receipt 為 `restore.json`（`restore_test: false`）。操作見
[offsite DR](../docs/runbooks/offsite-dr.md#7-run-the-isolated-acceptance-drill)。
`--restore-test` 驗證通過後再演練 migration（ADR 2026-10-08-migrations-assert-their-data-and-deploy-rehearses-them）：
候選＝label revision 等於 drill checkout HEAD 的 backend image，在隔離副本上以 owner role（密碼只在副本內設定）
跑 `alembic upgrade head`，再跑候選 image 的 boot check；失敗為 `migration_rehearsal_failed`。
backup/restore evidence 必須有 strict `observed_at_ms`，讀取時不得在未來且不得
超過 900 seconds；missing、stale、ledger mismatch、egress 未斷開或 cleanup
failure 一律是 `measured: false`，舊 green report 不得沿用。只有完成真實 R2
stanza/check/full/diff/info/verify、disposable expire 與 staged isolated restore 的
新鮮量測，才能宣告 DR ready；offline green 不代表 R2、systemd 或 production
acceptance。

Isolated restore 只量測 generated resources 上的 data integrity，不會還原
production volume，也不是 **venue rollback**。任何 restore point 之後可能發生
的 venue mutation 仍須保持 halt、fresh full-account reconcile，再依
[offsite DR operator runbook](../docs/runbooks/offsite-dr.md) 與
[venue-write rollback runbook](../docs/runbooks/rollback-after-venue-write.md)
處理 adopt、manual resolution 與 forward-fix。

---

## 8. Phases & Deployment

**現行部署 phase（`simulated`／`live`）**

| Phase | 性質 | Realm | Venue | 備註 |
|---|---|---|---|---|
| `simulated` | 模擬（只在測試） | `ci` | simulated | 跑在 in-process 模擬 venue 上，只收 `ledger` authority，詳見下節「Venue 軸」；`paper` phase 與 echo executor 已刪除，`BFX_PHASE=paper` 在 `load_config` 直接拒絕並指向 `live` |
| `live` | **真錢能力** | `prod` | Bitfinex | `live.env`／`book_guarded`；資金只由已套用 CapitalPolicy 決定：fUST all_available、reserve0、max_cell_fraction0.70，fUSD disabled；能否掛新單看 trading state（ACTIVE）、該幣別 policy `enabled` 與包絡 guard（§6）；release flow／change class 已移除，部署不影響能否交易 |

**Venue 軸（`core/venue.py`、`apps/venue.py`）**：venue 只由 `VenueSeam` 決定：`build_daemon` 帶 seam → simulated，沒帶 → bitfinex（`build_venue` 只看 seam）。`load_config(simulated_venue=...)` 在讀 DB、送告警之前檢查 `BFX_PHASE` 與它雙向一致（`simulated` 沒有 seam、有 seam 但不是 `simulated` 都以 `ValueError` 拒絕），所以 `Venue = "bitfinex" | "simulated"` 作為 `MarketfeedConfig.phase` 的計算屬性（`live→bitfinex`、`simulated→simulated`）必然與 seam 相符，不儲存也不能單獨設定；部署環境只有 `live`。`BFX_ALLOCATION_CAP_USDT`、`BFX_BALANCE_BUFFER_USDT`、`BFX_CONCENTRATION_PCT`、`BFX_VENUE_FLOOR_USD`、`BFX_MIN_OFFER_BUFFER_PCT`、`BFX_EXECUTOR` 任何 phase 設了都在 `load_config` 拒絕（資金上限是已套用 CapitalPolicy 的，venue 由 phase 決定）。兩個 venue 的開機順序相同：schema head → `database_realm` → ledger epoch（`require_ledger_epoch`：要求 `ledger` 與已知寫入者，與 venue 無關）→ 之後才碰 vault、憑證與任何 client。任何拒絕都 dispose engine 並擲出（不寫、不碰 venue），兩個 venue 都走 `_refuse_live_boot` 告警。

`build_venue(config, ...)`（`apps/venue.py`，唯一 import `simulated_venue.wiring` 的地方，也是唯一決定 venue 差異的地方）對兩個 venue 回傳同形的 `VenueWiring`：憑證（來源也在此：Bitfinex 讀 vault，simulated 每次開機以 `secrets.token_hex` 產生，且 `BFX_VAULT_KEK` 出現在環境中或掛成秘密檔就拒絕開機）、auth REST 與 executor（含 kill switch 的 cancel-all）使用的 `httpx` client、每個 process 一個 `AuthRequestGate`、`VenueCapabilities`（`auth_ws` required／forbidden；`build_executor` 檢查 capabilities，不比對 venue 字串）、venue 的 `aclose`（`Daemon.venue_aclose`）。`load_account_bootstrap` 只讀帳戶列與 config draft，憑證由 wiring 提供。架構測試禁止 `apps/venue.py` 以外的程式比對 venue 名稱。
- **bitfinex**：process 共用的真 client，requires auth WS（由 `VenueCapabilities.auth_ws` 決定，無 env flag）。
- **simulated**：`SqlVenueEventStore.open(engine)` 開在同一個資料庫（log 是 `sim_venue_event`），realm 必須是 `ci`（`SIMULATED_REALM`）且 epoch 為 `ledger`；auth REST／executor 走 `httpx.AsyncClient(transport=<venue>)`，因此不會有任何 authenticated request 離開 process；公開 client 仍是真的（`FundingRules`、蠟燭、book）。沒有 auth WS（`VenueCapabilities.auth_ws="forbidden"`）；漏掉的 fill 靠週期 reconcile 與 resync 補上。simulated venue 只在測試裡組裝：市場 feed（與可選的 `FaultPlan`）只能經 `VenueSeam`（`build_daemon(venue_seam=...)`）傳入，沒有 seam 就不是 simulated（ADR 2026-11-08-retire-the-simulation-soak）。`VenueSeam.initial_wallets`（例如 `{"UST": 1000}`）只在 venue log 為空時以一次 append（`expected_seq=0`）入帳，重啟不重複入帳，賽跑輸家得 `ConcurrentAppendError`；建好的 venue 經 `VenueSeam.on_built` 交給測試（daemon 不持有它）。`BFX_PHASE=simulated` 只有在 `build_daemon` 帶了 seam 時 `load_config` 才接受（`simulated_venue`），帶了 seam 也只接受 `simulated`（舊名 `shadow` 已不接受）；兩個方向都在讀 DB、送告警之前以 `ValueError` 拒絕，是唯一一道關卡。
- **兩者相同**：同一條 safety config（`configs/safety.live.yaml`）、同一條 guard chain（含 `CapitalPolicyGuard`、pre-trade guards、`WriterLockGuard`）、reconciler、`InterestLedgerSync`／`CreditHistorySync`、kill switch（`venue=executor`）；每個 symbol 都必須讀得到已套用的 ledger CapitalPolicy；capital ports 也是同一組（`build_capital_ports`，3e）。兩個 venue 的開機拒絕都走 `_refuse_live_boot` 告警（告警路由是設定，`AlertSink` 已加 realm 前綴）。

模擬 venue 的市場資料是測試注入的 `MarketFeed`（例如 `FixtureMarketFeed`）：venue 在自己的 request lock 內讀 feed，所以 `book()`／`trades()`／`complete_through()` 只讀記憶體 buffer。事件時間 watermark（`MarketFeed.complete_through(symbol)`）：venue 只消費 `(market_through, min(now, watermark)]`，`market_through` 也只推進到那裡（None＝這次不消費、不動）；放單不會把它推過還沒消費的區間，晚到、發生在新 offer 放單之前的 trade 只算給當時就在簿上的 offer（`placed_ms`），而 fill 的時間戳不早於 venue 已經讓外界看過的時間。舊 book 得「no market data」（內部失敗），不會編造資料。

`internal_failures`／`unexpected` 是有上限的記憶體 log（最新 1000 筆），另有 `*_total` 計數；CI 在 teardown 斷言它們為空；兩者都不寫進 `sim_venue_event`（durable log 只放 venue 事件）。事件 schema 版本是每個類型各自的（全部 v1，新類型不動既有 log，舊 reader 遇到未知類型就拒絕）。故障只在行程內的 transport 發生，機率規則以 `(seed, 規則, 目標, 請求 nonce)` 抽籤（nonce 持久且只增不減，重啟不重演）。live bot 的 `bfx_venue_rest_rate_limited_total` 是 HTTP 429 的專用計數（同時仍計入 `http_4xx`）。

時間：`SignalEngine`、command gate／middleware 的 `clock` （含 cancel 事件的時間戳）與 `BitfinexLiveExecutor` 的 `clock`（送單時 funding rule 的判斷時間）都來自組裝時鐘 `now_ms_utc`；telemetry 的 ISO 時間戳仍是牆鐘。

**切換工具（已刪除，S1-8 PR-D）**：S1-7 切換（2026-10-05，run `switch-20261005T182054Z-fe1cc4`）用過的 legacy closure seed（`apps/ledger_seed.py`）、capture-point closure verifier、cutover comparison（`apps/capital_comparison*`、`modules/trading_shadow`、S0 shadow baseline）、comparison rehearsal（`restore_drill.py --rehearsal`）、主機端 `bfx_ledger_switch.py` 與 reader 群組 `bfx_cutover_reader` 都已刪除；seed 寫下的列（`origin='legacy_seed'` 的 observation 與其 basis、`seed_provenance`）照舊是 ledger 資料，開機規則見上方「Epoch 開機規則」。

**歷史相容性**：舊 `canary` phase、fUST cap10000／fUSD cap0、
`BFX_BALANCE_BUFFER_USDT` 與 env-based canary profile 已退役，不是現行資金 authority。
`canary` 已從 `Phase` 移除，`BFX_PHASE=canary` 在 `load_config` 直接拒絕；研究腳本改讀 `cells.live.yaml`。
每個 build 的四步 canary ceremony（release sessions、canary permit、halt epoch 續開、
Halt 2 DR 收據）已由 ADR 2026-09-25 的 release flow 取代並刪除，資料見 `release_archive`。

**Phase ⟷ Realm guard**（`load_config()`）：realm 只有 `prod` 與 `ci`；
production 使用 prod，ci 僅供測試。phase simulated（simulated venue）禁止 prod（模擬不可污染真錢資料）；simulated venue 的 store 開啟時讀 `database_realm`，stamp 不是 `ci` 就拒絕（`simulated_venue/_internal/store_sql.py` 的 `_check_database_realm`）。
違規 `ValueError` fail-fast；webapi 必須明確設定與 daemon 相同的 realm。

**Cells**：`cells.yaml`（多對跨 fUSD/fUST 與 p2/p30/a30）；本輪
`cells.live.yaml` 只有兩個 armed mean_reversion fUST cells（a30/p2），fUSD
保持 dark；RatePercentile 與 p30 不在 live set。研究用的
`cells.experimental-p14.yaml` 鎖定 AdaptivePeriod `p_mid=7`、`p_long=14`、`t1=0.5`、
`t2=1.5`，只給回測讀（`scripts/run_period_structure_backtest.py`、`scripts/run_adaptive_band_sweep.py` 的預設 cells 檔與其測試），沒有任何部署 profile 會載入它。單筆送單金額不在 yaml 設定——由
deployment reconciler 在 ledger 的 `spendable` 內、依各 cell 的 `max_new_offer`（及 policy `max_offer_amount`）動態決定。

**基礎設施**

| 服務 | 平台 |
|---|---|
| Backend daemon | VM 自托（`<vm-host>`，Docker，Python 3.13 + uv；`bfx-bot`/`bfx-webapi`。Koyeb 已於 2026-05-31 cutover 至 VM） |
| Database | VM 自托 Postgres 19（`bfx-postgres`。Neon 已於 2026-06-23 棄用歸零） |
| 營運 UI | 前端 static export build 進 backend image，由 webapi 提供；入口是 tailnet 節點 `bfx-tailscale`（Tailscale Serve，只限 tailnet 內），見上方「Web API identity」 |

**跨 migration 的契約（`core/schema_head.py`）**：serialized projector 的 seeded cursor 與 projection archive 各由一個 migration 建立；之後每個 migration 以模組屬性 `ledger_contract = "preserved" | "changed"` 宣告是否改變它，契約成立的 revision 集合由此推導（從 head 往回到最近一個 changed，或到建立它的那個），不再有人工維護的清單。`tests/test_schema_head.py` 拒絕沒宣告的 migration 與多個 head。

**部署（`deploy/vm/ops/bfx_deploy.py`，ADR 2026-09-25 ci-registry-digest-deploy）**：CI 在綠燈的
`main` commit 建 arm64 image 並推到 GHCR；VM 只以 digest 拉取、從不建置；先備份再 migrate，
recreate 後查健康，失敗就回到前一個 digest，每次結果寫進 append-only `deployments` ledger。
部署閘門：target digest 必須是 `backend:main` 且與 `backend:sha-<rev>` 相同、`<rev>` 在 `origin/main` 上；
有 pending migration、diff 讀不到、或改到 DR 路徑（`DR_TRIGGER_PATTERNS`：`deploy/vm/pgbackrest/**`、
`deploy/vm/postgres/**`、`docker-compose.bot.yml`、`docker-compose.dr.yml`，寫死在執行中的工具裡，commit
無法關掉自己的觸發）時，先跑該版本 DR 腳本的 isolated restore test；有 migration 時先停 webapi、再停 bot，然後備份（全停，ADR 2026-10-15 D6）。
停下之後任何失敗兩者都維持停止，唯一例外是 restore test 的 receipt 為 `migration_rehearsal_failed`
（備份可還原、prod schema 沒動）：依序重新啟動舊 bot 與舊 webapi。webapi 開機時比對 schema head，不符就拒絕啟動（與 bot 相同）。
部署哪些服務、檢查哪些 container 與 env 檔、pull 哪些 image，都由該 release 自己的 compose 檔渲染結果（`docker compose config --no-env-resolution`）決定，`up --remove-orphans` 移除 compose 不再有的服務；Compose 會沿用沒變的第三方容器，只有它掛載的設定檔內容與這次 release 不同、或加入者卡在已死的 namespace 時才 `--force-recreate`（平常的部署不重啟 tailnet 節點）；第三方 image 只允許 allowlist 的 digest、不帶 GHCR 憑證；只有 backend 自己的 digest 與 allowlist 的第三方 image，帶 frontend 服務的 compose 在 precheck 被拒；ledger 的 `frontend_digest` 只是 9d-5 之前的歷史，新列為 NULL。
health wait：bot `/healthz` 300 s、webapi `/ready` 120 s、其他服務（9d 的 `netns` holder 與 `tailscale` sidecar）必須宣告的 compose healthcheck 120 s，再 60 s settle；入口服務只在這次部署新建它時、於 app 通過之後才把關（`ingress_unhealthy:`），且只在回滾做得到時（沒套用 migration、有上一個成功版本、schema 是上一版的）才回滾，做不到就保留健康的新版並記 warning；回滾、`--recreate` 與沒動到的入口不健康或不符（部署後檢查）只記 warning；例外只有 Compose 起不了入口容器、或只因入口而回滾卻在 schema 檢查之後失敗（照一般規則）。加入另一服務 network namespace 的服務（`tailscale`、9d-5 起的 webapi，都加入只持有 namespace 的 `netns`，`docs/adr/2026-10-20-network-namespace-held-by-a-holder-container.md`）與它在同一次 `up`，部署檢查它在活的 namespace 裡；沒有要部署的那一輪若 holder 重啟或重建讓加入者留在死 namespace，只重建卡住的加入者（tailscale、9d-5 起的 webapi；不碰 bot，同一事件最多 3 次）。
已套用 migration 後失敗不回滾（舊碼未必能跑新 schema），停 bot 與 webapi、roll forward；schema 已不是上一個成功 release 的（先前嘗試套用過 migration）也不回滾。
部署工具注入 `BFX_IMAGE_DIGEST`／`BFX_SOURCE_REVISION`／`BFX_DEPLOYMENT_ID`：只用來標示每筆
execution audit 的 `config_hash`／`service_version` 與狀態報告，部署永遠不改變 trading state（§6）。
live daemon 開機時（讀憑證與任何交易之前）比對 image 內 `alembic/` 推導出的唯一 head（`core/schema_head.build_head`；多個 head 也拒絕開機）與資料庫的
`alembic_version`：不一致代表這個 build 不屬於這個 schema（例如回滾到較新的 schema 上）。
讀不到已套用的 CapitalPolicy 也一樣：`safety/boot_stop.py` 只發 critical 告警
`venue_offers_may_remain`，然後拒絕開機、由 supervisor 重啟。什麼都不寫（停機狀態會比原因活得久，
而部署從來不是交易決策，D5），也不碰 venue（拒絕開機的 process 沒有 command gate 能證明哪些 offer
是自己的，D2/D3）；要撤就用 operator kill。

**Application authority**：Overview 的 funding-status adapter 沿用 authenticated
account proxy/MFA，webapi 只需既有 membership/account SELECT grants，向 daemon
讀 canonical status＋dry-evaluate；不讀 auth.user、不推算另一套 budget。
缺 policy、disabled、halt 分別顯示；Decimal 保留字串，draft 不等於 applied。
**Operator requests（請求端 `execution/operator_requests.py`、worker 端 `execution/operator_request_worker.py`，ADR D4'；control plane 只能 import 請求端，`control-plane-exposure` 禁 worker 端）**：所有會改動執行狀態的人為操作——
uncertainty 裁決（bind-to-venue／mark-not-accepted／manual-resolution，`uncertainty_resolution_requests`）、
resume／kill（`trading_control_requests`）與幣別 enable／disable（`capital_policy_requests`）——走同一套 outbox 合約：寫入者（operator CLI；webapi 沒有裁決與換憑證）只以
`insert_request` 寫該表的請求欄位（model 的 `REQUEST_COLUMNS`＝migration 的欄位級 INSERT grant）並回 202，
不取帳戶鎖（單一 pending 由 partial unique index 保證：`INSERT … ON CONFLICT (<該 index>) DO NOTHING`，只有這種衝突回 409，其他違規照常拋出）；daemon 的 `OperatorRequestWorker` 子類
（`UncertaintyResolutionWorker`、`TradingControlWorker`、`CapitalPolicyRequestWorker`，各自一個 task）一次處理最舊的一筆，在帳戶鎖內的 savepoint 以
`operator_authorized`（SQL `public.operator_authorized`：帳戶 `active`／`halted` 且請求者是 owner／operator member；只看 membership，migration `e489261c10b1`；同一個 migration 把 `bfx_bot` 對 membership 與帳戶表收成只讀，runtime role 不能自己生出授權）重驗權限後才 apply，結果（applied／rejected＋原因碼／
failed＋根因）記回請求列，套用產生的效果列（trading state、policy revision、cancel-all audit、journal）帶 `operator_request_id` 指回請求；寫不進去的請求另以獨立交易標 failed，連這都失敗就由本 process 跳過，不擋佇列。
需要在鎖外觀測的資料以 `NeedsPreparation` → `prepare` 取得後再 apply。清單列帶最新一筆請求，前端只在有 pending 時輪詢清單。webapi 對 ledger
表零寫權限，授權與收回都在 migration（`1c435a35dcb4`、`5b1e7c9d2a40`、`7d2a9c4e6b13`、`5e820d6dc7da`）。
裁決與換憑證只由 CLI 排入（ADR 2026-10-15 D4，migration `36e59526f8cf`）；resume 與 enable 由 CLI 或 webapi 排入（ADR 2026-12-27，migration `b8e2c5a1f647`）：裁決表的 INSERT 與憑證表的 INSERT／UPDATE 已自 `bfx_webapi` 收回；
`trading_control_requests` 與 `capital_policy_requests` 兩張請求表各掛一個 `BEFORE INSERT OR UPDATE OF action` trigger（`trading_control_request_operator_only`、
`capital_policy_request_operator_only`，函式 `guard_operator_only_request_action`），`resume`／`enable` 只允許 table owner（migration、owner 腳本）、
`bfx_operator` 與 `bfx_webapi` 寫入，是允許清單：其他持有請求欄位 INSERT 的 role 一律拒絕。
請求的驗證與排入只有一份：`execution/operator_commands.py`，operator CLI（`apps/operator_cli.py`）與 webapi 的 kill／disable handler 都是它的 adapter。
CLI 以 one-off compose service `bfx-operator`（`deploy/vm/ops/docker-compose.operator.yml`）執行，連線用專屬 role `bfx_operator`：
migration `4ab02765a34b`（輪替另由 `1db83367918c` 加上）的精確 allowlist，只有四個 outbox 請求欄位的 INSERT 與驗證所需的讀取，沒有 UPDATE／DELETE（`test_operator_privilege_allowlist.py`）。
誰在操作是 wrapper 以 `tailscale whois` 取得、傳入的 tailnet user ID（`BFX_OPERATOR_TAILNET_IDENTITY`），它就是請求的 `requested_by`（9d-6）；`operator.env` 不設定 operator。格式不是 tailnet user ID 就 exit 77、不連 DB；之後同 webapi 檢查 schema head 與 ledger authority，再確認它是帳戶的 member（不是就 exit 77、不寫入），daemon 套用時照樣以 `operator_authorized` 重驗。node user ID 的 membership 由 owner 腳本 `scripts/grant_operator_membership.py` 寫入（W3，冪等、授權的相異 user 上限 2）。
**憑證輪替（`execution/credential_rotation.py`、`core/sealed_credential.py`，migration `1db83367918c`）**：
CLI 不持有 KEK。bot 每次開機（`bot_runs` 寫入後）產生一把 X25519 收件 key，私鑰只在記憶體，公鑰寫進 `credential_rotation_recipients`；
CLI 的 `rotate-credential` 從 stdin 讀新 key，只封給「scope 最新、尚未結束的 run」的收件 key（HPKE base mode，`info` 綁帳號、環境、收件 key 與 request id），
寫進 `credential_rotation_requests`（同一套 outbox 合約，`bfx_operator` 讀不到 `sealed_credential`）。`CredentialRotationWorker` 在鎖外判定
（最新部署列是 15 分鐘內的 `started` → `deployment_in_progress`；這次 run 開機未滿 10 分鐘 → `bot_recently_started`（被部署 settle 的一定是剛開機的 bot）；收件 key 不是這次開機的 → `recipient_key_stale`；
解不開；key 曾被用過（現行或已 retired）；權限不是只有 funding 可寫；與被取代憑證列存下的 Bitfinex user id（`bitfinex_user_id`，migration `1d34a3306e02`）不同——請求要取代的憑證不是這個帳戶的列時直接拒絕 `active_credential_changed`，不問 Bitfinex；Bitfinex 帶錯誤代碼的 500 是回答，沒回答才算 transient，同 boot wait 的 `errors.venue_did_not_answer`），判定結果帶回鎖內才拒絕（記成 rejected）；
通過時在記結果的同一個交易裡 retire 舊憑證、以 KEK envelope 寫入新的 active 憑證（`operator_request_id` 指回請求）。commit 後設 daemon 的 stop event，
照 SIGTERM 的乾淨停機結束（commit 成功但確認遺失時，閒置的 worker 看到 active 憑證來自本 run 期間 applied 的請求就補做）、由 container restart policy 重啟，開機時 `load_account_credentials` 載入新憑證。重啟後舊密文永遠解不開。只有 vault 憑證的 venue（Bitfinex）接這個 worker。
`bitfinex_user_id` 由 applied 的輪替與 bootstrap 在建立列時寫入。bootstrap（`execution/credential_bootstrap.py`）與輪替同一個形狀：不開交易先檢查帳戶，在交易外用同一個 `credential_rotation.ask_bitfinex` 問權限與 `info/user`（分類同上），再在一個短交易裡鎖帳戶、重新檢查、直接寫入 active 列；不先存 pending 列再 promote。
憑證列只有 `active`（每個帳戶最多一筆，partial unique index）與 `retired`（終態）兩種，`verified_at` 與 `bitfinex_user_id` 都是 NOT NULL，沒有驗證錯誤欄位（migration `c3e7a91d5b20`，套用前斷言沒有其他形狀的列）；所以 worker 不需要也沒有 trust-on-first-use 回填，換憑證 worker 也從不問現行 key。
因此現行 key 已在 Bitfinex 撤銷時仍可輪替，憑證恢復模式因此有出口。
**寫入端點鎖定（F31，`tests/architecture/test_venue_write_endpoints.py`）**：bot 的 `v2/auth/w/` 字面值只有 `live_executor.py` 的 funding offer submit、cancel、cancel/all 三個；`sign_request` 只由 `live_executor.py`（3 處）與 `auth_rest.py`（1 處，`_signed_post`，只簽 `v2/auth/r/`）import 與呼叫；auth WebSocket 只送 auth 與 `conf` 兩種 frame。真正的防線是 key 只開 funding 寫入（`permission_error`），這個測試擋的是程式漂移。
靜態 admin token 不能 resume live。bot `/admin` 有兩把 token（常數時間比對）：`BFX_ADMIN_TOKEN` 可讀狀態也可 halt，只在 bot 與 `bfx-op halt`；`BFX_ADMIN_READ_TOKEN` 只能讀 `trading-status`／`dry-evaluate`，webapi 的 funding status 只持有這把（9d-2）。webapi 環境裡出現 `BFX_ADMIN_TOKEN`（非空）或 `BFX_VAULT_KEK`（不論值）就拒絕開機（`apps/webapi.py` lifespan），部署因此失敗回滾：halt token 與解開憑證 vault 的 KEK 只在 bot（9g，F29）。TOTP 真實 enrollment／production acceptance
仍是人工作業，technical start/health 不等同 activation。

**秘密的來源（9h，`core/secret_files.py`）**：
- 常駐的 bot 與 webapi 以 `BFX_SECRETS_DIR=/run/secrets` 執行。秘密是 compose 的檔案型 secret，掛在 `/run/secrets/<KEY>`。
  - 在這個模式下，`FILE_SECRET_KEYS`（`DATABASE_URL`、`BFX_ADMIN_TOKEN`、`BFX_ADMIN_READ_TOKEN`、`BFX_VAULT_KEK`、
    `TELEGRAM_BOT_TOKEN`）**只**從檔案讀。缺檔或空檔是 `SecretFileError`（ValueError：bot exit 1，webapi 拒絕開機）。
  - env 裡同名的 key 一律忽略，不是 fallback；開機時以 `secret_env_keys_ignored` 列出名稱。
  - 值不寫回 `os.environ`，所以 `docker inspect`、`docker exec env` 與 exec 出來的子行程都看不到秘密。
- 唯一的 reader 是 `read_secret`。consumer 有：`load_config`、`load_settings`（webapi）、`load_kek`、`admin_tokens`、
  `AlertSink.from_environment`、funding status 的 read token。
  - `tests/core/test_secret_files.py` 以 AST 掃描，禁止 `src/` 其他地方直接從 env 讀這些 key。
  - 例外是一次性的 `operator_cli`、`restore_boot_check`。
- 沒有 `BFX_SECRETS_DIR` 的 process 照舊從 env 讀同樣的 key。這是依 process 劃分，不是過渡期：一次性容器（operator
  CLI、每週報告、研究、migration、DR）、測試與本機執行都屬於這一類。
- 遮蔽：`alerts.secret_values` 同時涵蓋 env 與秘密檔的值（含各 DB 密碼），告警與 Sentry 的 scrub 都用它。
- pydantic-settings 會自己從 env 填 `DATABASE_URL`：含秘密欄位的 `BaseSettings`（`Settings`）只在 `core/settings.py`
  的 `load_settings()` 裡建，它把 reader 讀到的值明確傳進去；`tests/core/test_secret_files.py` 的 AST 測試擋住 `src/`
  其他地方的直接建構（`scripts/` 與 `alembic/env.py` 是 one-shot，照舊讀 env）。
- 拒絕條件（`secret_present`，env 的 key 即使是空值、或秘密檔即使是空檔都算）：
  - webapi 拿到 `BFX_VAULT_KEK` 或 `BFX_ADMIN_TOKEN` 就拒絕開機；
  - simulated venue 開機時有 KEK 就拒絕。
- `bfx-op halt` 的 HALT_SCRIPT 在 bot 容器內用同一條規則讀 admin token。它是自帶的程式，不 import image 裡的 reader，
  因為主機工具與 image 的版本可能不同。
- 主機檔案是 `root:4600 0640`。compose 的檔案型 secret 會忽略 uid／mode，所以兩個服務以 `group_add` 加入 4600。
  - compose 檔的形狀由 `compose_policy.py` 鎖住；
  - 檔案在每次部署前由 `bfx_deploy.shared_secret_file` 檢查，連同上面兩層目錄（`secret_directory`：root 擁有、
    group／other 不可寫、不是 symlink）。
- one-shot 與 `SENTRY_DSN`（依設計公開）留在 env。輪替見 `docs/runbooks/secret-rotation.md`。

**關鍵 env vars**：`BFX_PHASE`、`BFX_DEPLOYMENT_ENV`（只有 bot 必填；webapi 只拿來當 Sentry 標籤）、`DATABASE_URL`（bot／webapi 是秘密檔，見上）、
`BFX_EXCHANGE_ACCOUNT_ID`、`BFX_VAULT_KEK`（bot 是秘密檔）、
`BFX_RECONCILE_INTERVAL_S`、`BFX_QUOTE_TTL_MS`、`BFX_SCHEDULER_BUFFER_S`、
`BFX_SAFETY_CONFIG`、`BFX_CELLS_YAML`、`BFX_LOOP_WATCHDOG_S`（event loop watchdog 秒數，預設 120）。已退役、設了就拒絕開機：`BFX_EXECUTOR` 與舊資金 env（`BFX_ALLOCATION_CAP_USDT`、`BFX_BALANCE_BUFFER_USDT`、`BFX_CONCENTRATION_PCT`、`BFX_VENUE_FLOOR_USD`、`BFX_MIN_OFFER_BUFFER_PCT`）。
Bitfinex secret 不再從 `BFX_API_KEY`/`BFX_API_SECRET` 讀取；由 account-owned
credential vault 解密。公開站（I-PUB）不經 webapi：`bfx-public-site` 每週為每週報告量測的帳戶產生靜態檔。

### 量測自動化（E3，2026-07-06）

- **Weekly chain**：VM systemd timer `bfx-weekly-report.timer`（Mon 04:17 UTC，unit 檔在 `deploy/vm/systemd/`）→ `bfx-weekly-report.service` 以主機工具的 `deploy/vm/ops/bfx_weekly_report.py` 跑 compose one-shot `weekly-report`（`deploy/vm/ops/docker-compose.weekly-report.yml`，隨每次部署安裝；image＝ledger 的 backend digest）：`ingest_funding_stats`（AlwaysFRR arm 資料）→ `run_weekly_attribution`（per-cell fee-adjusted APR → `attribution_weekly` 表，全量重算 delete-then-insert；2026-09-27 起來源是 bot 的 `CreditHistorySync` 每小時同步的 `funding_credit_history`／`funding_trades`（venue credit/loan history 的 實際持有時間（每筆自 max(MTS_OPENING, MTS_CREATE) 起算，loan 轉成的 credit 不重複計），以 (symbol, period, MTS_OPENING) 對到 MTS_CREATE 同一時刻的 trade（rate／amount／id 不是 key：credit rate 精度不同，loan 會轉成新 id、拆分金額的 credit），trade 的 OFFER_ID 對回 execution decision 的 cell，對不上歸 `unattributed`；authority 切到 ledger 後新 offer 只存在 ledger journal、open credit 只在 `venue_credit_mirror`，loader 經 `modules/ledger/attribution_reads.py`（公開讀 port，ack outcome 的 attempt → cell；mirror 的 open credit）與切換前 offer 的 cell 取聯集（切換前的 offer → cell 由 migration `a0b1c2d3e4f5` 在 epoch 為 `ledger` 後，從凍結的 `offer_claims`／`venue_offer_state`／`event_log` ORDER_FILL 經 `execution_decisions`／`diagnostics` 解析一次，寫進 attribution 自己的 `attribution_legacy_offer_cells`；同一 offer 解出多個 cell 則全部寫入、當 conflict；loader 不再讀 legacy 表與 diagnostics，`bfx_bot` 只有 SELECT），同一 offer 被 legacy 紀錄及／或 journal 放在多個 cell 則列入報告的 `OFFER CELL CONFLICTS` 並歸 `unattributed`，不擇一；offer 來源是 ledger 的 provenance＝ack outcome ∪ `bound_to_venue` resolution，同一 offer 多個 attempt 同 cell 合併、不同 cell 算 conflict；尚未進 history 的 credit 以 mirror 為準（opening 用 `mts_opening`，所以 loan 轉成的 credit 會落到原始 trade 的週與 cell；已結束但 history 未同步者以 `mts_updated` 為結束），G3 報告與 json 也列出 conflict），不再用 ORDER_FILL×held-to-term 或 CREDIT_CLOSED 的 rate/period/close；同一步輸出每週「credit 推得的 net 利息 vs `funding_interest_payments` 帳本」對帳 `<date>-attribution-reconciliation.md`，帳本窗 = credit 週往後平移一天（每日利息隔日 ~01:30Z 入帳），|diff| > max(5%, 0.01) 標 FLAG；規則見 `modules/live_validation/credit_attribution.py`）→ `report_interest`（帳本週報）→ `run_g3_live_validation`（報告 → VM `~/bfx/reports/<date>-g3-live-validation.{md,json}`；2026-09-27 起 active arm 同樣用 bot cell 的 venue credits × 實際持有時間（按日曆週切分；分到多個 cell 的 credit 依上述 amount 分配的比例計入各 cell），C = 帳本 funding wallet 餘額（`--capital` 可覆寫），信任 gate 由 deployment/NAV anchor 改為上述帳本對帳：只看最近 8 個已結算週，其中 FLAG → UNRELIABLE，除非 operator 以 `--ack-week YYYY-MM-DD=理由` 確認（加進 `deploy/vm/ops/docker-compose.weekly-report.yml` 的 G3 指令，隨部署生效並留在 git，報告回顯），更舊的 FLAG 只列出不擋；MR-alpha 每個 bot cell 對自己 period_agg 的市場利率序列、另有 total 列（缺序列的 cell 標 unavailable、不進 total，total 註明覆蓋的 capital-days 比例）；資料門檻 = 評估窗平均帳本錢包餘額 × 7 天；over-deploy clamp 移除改報 peak；此前的 G3 報告與之後不可比，報告內有 Methodology change 段。程式在 `modules/live_validation/{attribution_loader,g3,g3_report}.py`，scripts 只是 CLI）。報告不進本 repo。
- **研究重驗（Proposal E，2026-09-22）**：同一個 `weekly-report` 在 G3 之後接研究步驟，每步 `timeout` + fail-soft、絕不阻斷營運報告：外部訊號 topup（`ingest_perp_funding`、`ingest_liquidations`）→ `learn_book_fill_rate`（book-replay artifact，`source="book"`）→ `run_period_structure_backtest`（`--fill-model book` 與 linear 各一份）→ `run_oos_profitability` → `diff_research_report`（champion 漂移＝最近 12 窗中位數跌破全歷史 p25；challenger 反超＝配對 CI 下界連續 3 週 >0；只開 registry review，永不 auto-promote）。報告落 VM `~/bfx/reports/<date>-{period-structure-book,period-structure-linear,oos-profitability,weekly-research-*}.md`。systemd `TimeoutStartSec=5400`。
- **DB role**：weekly chain 與研究用一次性容器都以 `bfx_research` 連線（`/opt/bfx/runtime/research.env`，不用 `bot.env`）。migration `3c5e7a9b1d2f` 給它精確 allowlist：寫入只限研究表（`funding_stats`／`perp_funding_rates`／`liquidations` upsert，`attribution_weekly`／`fill_rate_stats` delete＋insert，`fill_rate_model_artifacts` insert），讀取只限上述步驟用到的表；不能寫 ledger、`trading_state` 與 outbox，讀不到憑證表。`tests/integration/test_research_privilege_allowlist.py` 釘住 effective privileges，`test_research_role_behaviour.py` 以這個 role 登入跑實際語句。
- **儀表**：webapi `GET /api/v1/exchange-accounts/{exchange_account_id}/attribution/weekly`（`bfx_webapi` 需 `GRANT SELECT ON attribution_weekly`，非 migration）→ FE `/attribution` 頁三線圖（bot net APR / always-close / AlwaysFRR）。webapi 與 weekly job 必須使用同一個 account UUID；不再依 process-global `BFX_ACCOUNT_ID` 選 scope。
- **歷史政策（per-symbol cap 加碼 gate，非現行 all_available authority）**：舊政策要求調高（已刪除的）`safety.canary.yaml` 的 `allocation_cap.caps[symbol]` 前，最新 weekly G3 verdict = PASS **且** AlwaysFRR benchmark spread 非負（`frr_benchmark` unavailable 時不加碼）。fUST 3000→10000（`aa4842c`）是在 INSUFFICIENT_DATA 上拉的；保留此失敗歷史與 G3 績效證據。現行沒有提高固定 cap 的操作，也不能把 policy conversion 或 canary 成功解讀為績效通過。
- **FRR 單位**：AlwaysFRR arm 的 rate = `funding_stats.frr × 365`（≈ ticker per-day FRR，2026-07-06 實測誤差 <0.5%；`live_attribution.FRR_ANNUALIZATION`），換算後必過 `assert_market_rate_band`。`funding_stats.frr` 原值仍非市場利率（ADR 2026-05-28 不變）。

---

## 9. Key Invariants

- **I-SW 單一寫入者曝險**：`DeploymentReconciler` 是 venue 提交的唯一寫入者；訊號層只寫 StandingQuote。每個 scope 的 ledger 寫入都持有 scope 的 transaction advisory lock；attempt、outcome、resolution、cancel 與 quarantine 的寫入推進同一個 command clock，query 只記下起始 revision、acceptance 只在 clock 未前進時成立（兩者都不推進 clock）；送單授權以 basis token 對 clock 做 CAS，不靠 in-memory 狀態。
- **I-VTA venue 即真相**：venue 事實只來自被接受的觀測：不帶 symbol filter 的 wallets、offers、credits／loans、history 與 trades，加上一次時間上不重疊、digest 相同的 active confirmation，且這期間 scope 的 query 與 command clock 都沒動。WS 只產生 venue hint；90s cycle 保證收斂。
- **I-CAP canonical capital authority**：每 account/symbol 獨立計算。A=venue available，L=尚未證明反映於 snapshot 的 durable commitments，R=applied reserve，T=canonical available+offers+lent（去重），E_cell=該 cell 掛著的受管 offers 的剩餘金額 + unreflected commitments。active credits/loans 只計入該 symbol 的 C 與 T，不歸屬到任何 cell（ADR `docs/adr/2026-11-14-cell-limit-bounds-resting-offers-not-lent-stock.md`）；per-cell 金額在觀測接受時寫進 basis（`accepted_capital_basis_cell`），authorization read 只查表、不問 venue（`ledger/_internal/basis.py`）。`accepted_capital_basis_credit_cell` 是留著的歷史表，新 basis 不寫入；歸屬留下的 symbol 表 `unattributed_credits` 與 credit 表 `attribution_basis` 已由 migration `dc9d9290c2c0` 刪除。外來 offer（D2）不進 T 也不進 E_cell；未知 ownership 不捏造。
- **I-SP spendable**：`spendable=max(0,A-L-R)`；每 tick 多 cells 共用此 pool。planner、command admission、status 共用 evaluator；command gate 在 scope lock 與同一 transaction 內以 CAS 重驗 query、clock、basis 與 policy head、重算預算並跑 guard，才 insert attempt；授權不讀任何 in-memory 狀態。
- **I-CC concentration**：`cell_limit=max(0,T-R)*0.70`，`cell_headroom=max(0,cell_limit-E_cell)`，`new_offer_amount≤min(spendable,cell_headroom)`；單一 active cell 也固定70%。reserve 增加或資金下降不召回貸款，只阻擋超限新單。金額向下量化並通過 adapter minimum/precision；不足 minimum 就 block，不增加金額跨越 headroom。
- **歷史／simulation 說明**：舊 `allocate_gap`（已刪除）、reserved-only tracker rescale、固定 cap 與153 dust threshold 不是 live authority；`0d29fc8` 的單 active cell100% relaxation 已移除。相關歷史及 G3 未通過結果保留，不作新命令授權。
- **I-BOOK original decision validity**：READY 綁定定價所用 immutable book snapshot、symbol、sequence/checksum consistency 與 provider freshness bound。account lock／identity hash／guard 等待完成後以 current clock 重查，adapter 在 request 前再檢查；失效落 durable `not_sent`，保留 attempt，不用另一份新 book 偷換原價格，不自動重送。
- **I-WAI write-ahead attempt**：transaction 1 insert attempt → REST（唯一非事務邊界）→ transaction 2 insert transport outcome；crash 於中間留下無 outcome 的 attempt，下一個 cycle 的 `close_dangling` 記成 `unknown`，絕不重送。transaction 永不跨 REST call。
- **I-IDEM insert-once**：journal 與觀測表由 trigger 拒絕 UPDATE／DELETE；outcome 與 resolution 以 PK／unique 限首次寫入，重複寫入擲 `OutcomeAlreadyRecorded`／`ResolutionAlreadyRecorded` 而不是當成冪等。
- **I-LS ledger 是唯一紀錄**：資金只由 basis、其後的 attempts、未解 uncertainty 與 policy 算出；bus publish 在 commit 之後、best-effort，任何 notice 都不是資金來源。切換前的 event log 只在 `legacy_archive`，runtime 唯一的讀者是 `/executions` 的 archived history。
- **I-UA ambiguous submit**：timeout、connection reset、5xx（`VENUE_SUBMIT_REFUSALS_5XX` 列出的 venue 拒絕除外）、malformed response、reference 對不上或 restart 後無 outcome 的 attempt 一律 `unknown`；不自動 retry，只隔離該幣別（capital read 回 `execution_unknown`）。只由被接受觀測的金額指紋比對（`ledger/matching.py`，D3a）或明確 operator resolution 結案。
- **I-FO foreign offers（lending envelope D2）**：active venue offer 沒有 provenance 時是外來 offer：記在 basis 的 foreign 量（它確實在 venue 上）、不算受管曝險、不合成 reference、不指派 strategy、bot 不撤不重定價，過了 grace 只發 `foreign_exposure` 告警。
- **Rollback after a venue write**：rollback 不得把 DB restore 當作 venue rollback：維持 halt、fresh full-account reconcile、adopt 精確 match 或 manual resolution，然後 forward-fix。DB restore 只在量測證明 no later venue mutation occurred 時才可能安全；UNKNOWN 永不 automatic retry。
- **I-CI candle 不可變**：進入 `strategy.observe()` 的 candle 必須 `is_final=true`，且定稿後其值永不改變——`upsert_candles` 的 UPDATE arm 帶 `where is_final = false`，對已定稿列無論來源（WS 重送、REST 回補）皆為 no-op，差異改寫進 `funding_candle_revisions`。封存有兩條互補路徑：(a) **寫入即判定**——`mts` 早於 `now` 所屬期者落地就是 final（REST backfill 寫的全是已結算歷史，若落地為未定稿，final-only 讀取會看不到，`fetch_and_store` 的寫後讀回也會回空）；(b) **期轉換時補封**——`CandleWriter` 見到同 series 更晚的 mts 就封存前一根，處理「寫入時還開著、之後才過期」的那根。都不是等固定秒數。**兩個讀取函數必須同規則**：`get_up_to` 與 `get_candles_in_range` 皆預設 `final_only=True`——只改前者時，warmup（走後者）會吸進形成中的 candle 而 replay 不會，兩臂差一次 `observe()` 就是 `ema_span=24` 下約 0.7% 的 EMA 位移。理由：決定性重放要求輸入不可變；輸入可變時 live 增量狀態與 replay 重建必然分歧，而 `LendDecision.rate` 直接取 `candle.close`，失真值會成為實際掛單利率（2026-07-27 實測 23/132 slot 被事後改寫、最大 -35.3%，掛單價偏離達 +54.6%）。
- **Submit outcome discipline**：先 durable 寫入 attempt 再發送 request；transport 前的本地驗證失敗是 `not_sent`，明確拒絕才是 `rejected`，timeout／transport ambiguity／malformed response 一律 `unknown` 並 fail closed，不得以 exception 直接推論 venue reject 或自動重試。只有 `ack` 記為 submitted。
- **fail-closed**：任何 guard timeout（2s）或 exception → `allowed=False` + `safety_trigger(critical)`。
- **TaskGroup 監督**：任何 sub-task 例外 → ExceptionGroup 傳播 → daemon 非零退出，無 silent task death兩半任一失敗都取消另一半；市場資料的失敗（`Daemon.market_data_failed`）即使發生在 boot 完成前，也記為 `fatal`，不算 refused boot（`Daemon.refused_boot`）。恢復模式與交易時由 `health_check`（liveness `ws`、`candle_writer`）監督市場資料；boot-wait 期間只有行程層級的 loop watchdog，市場資料卡住但不丟例外時沒人發現，市場資料自己的 healthz 隨 R9d 拆行程補上。
- **I-RP reprice-down only**：sweep 只砍「高於現行 active quote 超過 tolerance 且夠老」的 offer；不砍低於 quote 的、不砍 spike 當小時的（min-age）、無 active quote 不砍。cancel 失敗 fail-safe（offer 留在 book）；`ExecutorAuthError` 從 sweep 往外丟，但 `PeriodicReconcile._deploy` 的 catch-all 會吞掉（`deployment_phase_failed`），不會走到 exit 78；venue 拒絕 key 由 reconcile 的觀測偵測（3d 憑證恢復模式）。sweep 不直接改 ledger。
- **I-PUB public read model（`modules/live_validation/public_site.py`）**：公開站是 Cloudflare Pages 上的靜態檔（ADR `2026-08-31` D6）：`bfx-public-site.service` 每週先以 root 跑一次性容器、用 `bfx_research` 產生（`scripts/build_public_site.py`），再由 systemd `DynamicUser` 只帶 Pages token（`LoadCredential=`）、不碰 DB 地上傳並核對；頁面沒有 script，`_headers` 的 CSP 是 `default-src 'none'`。公開的帳戶就是每週報告量測的帳戶（`research.env` 的 `BFX_EXCHANGE_ACCOUNT_ID`，runner 缺值就拒跑，不 fallback）；attribution 只為這個帳戶計算。只輸出百分比，絕不輸出絕對金額（資金規模、利息金額；capital-days 只當內部權重）。webapi 沒有任何不需 operator 的 `/api` 路由（9b-2 移除 `/api/v1/public/*`；`tests/architecture/test_webapi_route_guard.py` 鎖住）；公開站每天由 `.github/workflows/venue-contract.yml` 從外部檢查。
- **I-EG execution eligibility**：只有已 audit 的 `ReadyToSubmit` 能到 executor。每個 live-capable candidate 都需 fresh、symbol-matched、**sequence/checksum-consistent**（有完整 baseline 且自該 baseline 起未偵測到 gap 或 mismatch，見 7c）的 exact-period book evidence；缺少 period、depth、model、safety 或 audit 時，產生 typed blocked outcome，絕不重用 signal quote、scalar ticker 或 linear estimate。

---

## 10. 安全文件：授權、通訊、資料分級、高成本工作、個資

本節只寫現行設定，每一項附出處（路徑相對於 repo root）。tailnet policy（ACL grants、SSH 規則）存在
Tailscale admin console，**不在 repo**；以下照 runbook 與 ADR 的描述寫，實際內容以 admin console 為準。

### 10a. 授權矩陣

| 主體 | 怎麼證明身分 | DB role 與權限 | bot `/admin` | venue 寫入 | 主機 |
|---|---|---|---|---|---|
| operator，經 tailnet 用 UI | Tailscale Serve 轉送 tailnet policy 給的 app capability（`deploy/vm/tailscale/serve.json`）；`require_operator` 比對 capability 的 `user_id`（`backend/src/bfx_funding_bot/core/auth.py:65-76`），再查該帳戶的 membership，非成員一律 404、viewer 不能寫（`modules/api/account_scope.py:48-77`） | 經 webapi 的 `bfx_webapi`（下一列） | 無 | 間接：kill、resume、停用與啟用幣別（`modules/api/trading_control.py`）寫進 outbox，由 bot 套用；另可改 config draft（`modules/api/config.py:98,116`），draft 不是生效的資金 policy | 無 |
| operator，CLI `sudo bfx-op` | Tailscale SSH（check mode）登入 `ubuntu`；`bfx-op` 取 `SSH_CONNECTION` 的 tailnet peer（`deploy/vm/ops/bfx_op.py:184-190`）、`tailscale whois` 得到 user ID（`:202-215`），CLI 再確認是該帳戶的 member（`apps/operator_cli.py:284`） | `bfx_operator`：四個 operator outbox（交易控制、幣別、UNKNOWN 裁決、換憑證）的 request 欄位 INSERT 與讀取，沒有 UPDATE／DELETE（migration `4ab02765a34b`、`1db83367918c`，`docs/runbooks/fresh-host-setup.md:25`） | `halt` 子命令在 bot 容器內以 `BFX_ADMIN_TOKEN` 呼叫 `/admin/halt`，不要求 tailnet 身分（`bfx_op.py:403-412`） | 間接：resume、kill、啟停幣別、UNKNOWN 裁決、換憑證都寫 outbox，由 bot 以 `operator_authorized` 重驗後套用（ADR 2026-10-15 D4） | `ubuntu` 有 NOPASSWD sudo（`docs/runbooks/operations.md` §10「Operator CLI」的信任邊界） |
| bot（`bfx-bot`） | 容器身分；秘密檔 `/run/secrets/*` | `bfx_bot`：public schema 的 default DML，受治理的表由各 migration 收斂（`fresh-host-setup.md:23,57-64`） | 持有兩把 token：`BFX_ADMIN_TOKEN`（三個 route 都可）與 `BFX_ADMIN_READ_TOKEN`（只能讀），常數時間比對（`modules/admin/router.py:34-46,77,97,125`） | 唯一的 venue 寫入者；已簽章的寫入只有 funding offer 的 submit、cancel、cancel-all（`external/bitfinex/live_executor.py:66-69`，由 `tests/architecture/test_venue_write_endpoints.py:149` 鎖住）；開機與每 6 小時重查 key 權限（`modules/execution/credential_compliance.py:48`） | 無 |
| webapi（`bfx-webapi`） | 容器身分 | `bfx_webapi`：migration 擁有的精確 allowlist，ledger 零寫入（`fresh-host-setup.md:24,80`） | 只有 `BFX_ADMIN_READ_TOKEN`（`modules/api/funding_status.py:120-123`）：`/admin/trading-status`、`/admin/dry-evaluate`；halt 只收 `BFX_ADMIN_TOKEN`（`modules/admin/router.py:125`）。env 或秘密檔出現 `BFX_ADMIN_TOKEN`、`BFX_VAULT_KEK` 就拒絕開機（`apps/webapi.py:44-53`） | 無（不持有 KEK） | 無 |
| 每週報告、研究一次性容器 | root 啟動的一次性容器，讀 `research.env` | `bfx_research`：只寫研究表、只讀用到的表，讀不到憑證表、不能寫 ledger 或 outbox（migration `3c5e7a9b1d2f`，`fresh-host-setup.md:26`） | 無 | 無（週報只打 Bitfinex public；研究的 ingest 另打 Binance public） | 無 |
| `bfx-deploy`（systemd，root） | root | `migrate.env` 的 owner role，只跑 migration 與 owner one-shot（`fresh-host-setup.md:197`） | 不用 token；部署只看 bot 的 `:8080/healthz`（`deploy/vm/ops/bfx_deploy.py:650`）。root 讀得到所有秘密檔 | 無 | root：docker、`/opt/bfx/runtime`、寫 ledger 的 `deployments` 表（`deploy/vm/systemd/bfx-deploy.service:25` 沒有 `User=`） |
| DR：備份與 restore test | `ubuntu`（`deploy/vm/systemd/bfx-restore-test@.service:15`、`bfx-pgbackrest-backup.service:12`） | 在隔離的還原副本上跑唯讀 boot check；不碰 production DB 的寫入（`docs/runbooks/offsite-dr.md:21`） | 無 | 無 | R2 bucket 的讀寫憑證在 `~/bfx/pgbackrest/conf.d`（`offsite-dr.md:107-140`） |
| homelab 觀測 | 不在本 repo | 無 | 無；bot `/metrics`、`/healthz` 不需 token（`apps/runtime/healthz.py:114`） | 無 | alloy 讀 container log（`operations.md:240`）、Grafana 規則讀 bot `/metrics`（`operations.md:227-230`）；Prometheus 與 alloy 的設定不在 repo |

帳戶內的角色與欄位（UI 與 CLI 相同，都經 `resolve_context`）：

- UI 只認一個 operator：`require_operator` 比對設定裡唯一的 `BFX_OPERATOR_TAILNET_USER_ID`（`core/auth.py:71-76`）。
- membership 的角色是 `owner`／`operator`／`viewer`（`modules/accounts/exchange_accounts.py:26`）；`owner` 與 `operator` 能寫，
  `viewer` 只能讀，寫入回 `account_write_required`（`modules/execution/operator_commands.py:129-131,188-191`）。帳戶不存在、
  已 retired 或不是成員，一律 404（`modules/api/account_scope.py:48-68`）。
- 動作的分界：webapi 有讀取、kill、resume、啟停幣別與 config draft（ADR 2026-12-27）；UNKNOWN 裁決、換憑證只走 CLI
  （ADR 2026-10-15 D4），DB 層以收回 `bfx_webapi` 的權限擋住（同 ADR Amendment 2026-10-18 D4a'）。
- 欄位：憑證回應的 `apiSecret` 固定是 `****`，只回 key、標籤與狀態（`modules/api/schemas.py:102-111`）；config draft 只收
  `StrategyConfigBody` 宣告的欄位；`bfx_webapi`、`bfx_operator` 對 outbox 只有 request 欄位的欄位級 INSERT（`fresh-host-setup.md:25,80`），
  結果欄位只有 bot 能寫。

tailnet policy（admin console）：

- **UI 的 grant**：`tagOwners` 有 `tag:bfx-ops`；唯一一條 grant 只讓 operator 連 `tag:bfx-ops` 的 `tcp:443`，並帶
  operator capability（`docs/runbooks/fresh-host-setup.md:206-210`、`docs/runbooks/release-0-operator-containment.md:9`）。
  Serve 只把這個 capability 轉給 webapi（`deploy/vm/tailscale/serve.json` 的 `AcceptAppCaps`）。
- **SSH 規則**：check mode，採 Tailscale 預設的 12 小時重新驗證；只允許非 root 使用者（ADR 2026-10-15 Amendment D4d）。
  主機節點是 tagged node `tag:server`、不設 key 到期（ADR 2026-10-15 D1，2026-10-25 起），規則的 `dst` 是 `tag:server`。
  這是 admin console 的狀態，repo 裡沒有，以 admin console 為準。
- 主機的入口：Tailscale SSH（上一條），break-glass 是 OCI Console Connection（不經 tailnet；Console 下 `bfx-op` 除了 `halt` 都拒絕）。
  公網 sshd 已停用（`ssh.socket`、`ssh.service` masked，2026-10-24 讀 VM），UFW 與 OCI security list 都不開 22
  （`operations.md` §12）。各路徑的驗證強度見 10h。

已接受的殘餘風險：所有容器在同一個 `bfx_default` 網路（下一節），同網路的容器連得到 bot 8080（`/admin` 要 token，
`/metrics`、`/healthz` 不用）；主機上 `ubuntu` 的 sudo 與掛 docker.sock 的監控容器等同 root。不做網路分段、egress
allowlist 或第二個 postgres，理由是單一 VM 的管理成本；最小權限改由每個工作自己的 DB role 承擔（10a）。

### 10b. 通訊矩陣

| 來源 → 目的 | 網路 | port／協定 | 認證 | 加密 |
|---|---|---|---|---|
| operator 瀏覽器 → Tailscale Serve（`bfx-tailscale`，`tag:bfx-ops`） | tailnet（WireGuard） | 443／HTTPS | tailnet 身分＋grant（10a） | WireGuard＋Serve 的 TLS（10e） |
| Serve → webapi | holder `bfx-netns` 的 namespace 內 loopback（`deploy/vm/docker-compose.app.yml:102,127-129`） | 127.0.0.1:8000／HTTP | Serve 轉送的 capability header | 無（同一個 namespace） |
| webapi → bot | `bfx_default`（webapi 經 holder 的介面，`docker-compose.app.yml:160-161`） | `bfx-bot:8080`／HTTP（`modules/api/funding_status.py:123`） | `BFX_ADMIN_READ_TOKEN` | 無 |
| bot、webapi、CLI、週報、研究 → Postgres | `bfx_default`（`docker-compose.bot.yml` 未指定 network，用 project 預設網路） | 5432／PostgreSQL；主機另有 `127.0.0.1:5432`（`docker-compose.bot.yml:44-45`） | 各自的 role 密碼（10a） | 無（`DATABASE_URL` 不帶 sslmode；`core/settings.py:43` 只接受 `disable`／`verify-ca`／`verify-full`） |
| `bfx-op` → bot | `docker exec` 進 bot 容器再連 `127.0.0.1:8080`（`deploy/vm/ops/bfx_op.py:114,411-412`） | HTTP | `BFX_ADMIN_TOKEN` | 無（容器內） |
| homelab → bot | `/metrics` 由 homelab 的 Prometheus 讀；設定不在 repo | 8080／HTTP | 無 | 依 homelab 設定 |
| bot → OTLP tracing | `deploy/vm/live.env:20` 開啟，預設 `http://tempo:4317`（`modules/observability/tracing.py:44`）；collector 不在 repo | 4317／OTLP gRPC | 無 | 無；送不出去時 fail-open |
| operator 裝置 → 主機 tailscaled | tailnet | Tailscale SSH | tailnet 身分＋SSH 規則（check mode） | WireGuard |
| bot → Bitfinex | 對外 | 443／HTTPS `api.bitfinex.com`、`api-pub.bitfinex.com`；WSS `api.bitfinex.com/ws/2`、`api-pub.bitfinex.com/ws/2`（`external/bitfinex/auth_rest.py:425`、`auth_ws.py:368`、`ws.py:25`、`apps/bot.py:198`） | API key＋HMAC-SHA384（只有寫入與帳戶讀取） | TLS，驗證憑證 |
| 週報、研究 → Bitfinex public、Binance | 對外 | 443／HTTPS（`modules/external_signals/client.py:40`、`docs/runbooks/research-one-shot-jobs.md:10-11`） | 無 | TLS |
| bot、`bfx-notify` → Telegram | 對外 | 443／HTTPS `api.telegram.org`（`modules/observability/alerts.py:237`、`deploy/vm/ops/bfx_notify.py:112`） | bot token（在 URL，log 會遮蔽：`alerts.py:222`） | TLS |
| bot、webapi → Sentry；瀏覽器 → webapi `/fe-events` → Sentry | 對外 | 443／HTTPS；`/fe-events` 只收 operator（capability＋自己的限流）、只轉給設定的 DSN（`modules/api/ingress.py:184,213-241`） | DSN（依設計公開） | TLS |
| Postgres 容器（pgBackRest）、restore test → R2 | 對外 | 443／S3 API（`deploy/vm/pgbackrest/pgbackrest.conf`、`docs/runbooks/offsite-dr.md:107-140`） | bucket 範圍的 R2 S3 憑證 | TLS；備份另以 `repo1-cipher-type=aes-256-cbc` 加密（`pgbackrest.conf:8`） |
| `bfx-deploy` → GHCR | 對外 | 443／HTTPS `ghcr.io`，以 digest pull（`deploy/vm/ops/bfx_deploy.py:634`） | 匿名（package 是 public，2026-10-25 起不放 `ghcr.env`；有該檔時用它的 read-only token）（`bfx_deploy.py:2267-2272`；`docs/runbooks/deploy.md:187-188`） | TLS |
| `bfx-deploy` → Docker Hub | 對外 | 443／HTTPS，只 pull allowlist 的 tailscale digest（`docker-compose.app.yml:144,169`） | 無 | TLS |
| `bfx-deploy` → GitHub | 對外 | 443／HTTPS，mirror 匿名 `git fetch`（`docs/runbooks/deploy.md:353`）；CI run 的連結從 GHCR image 的 label 讀，不呼叫 GitHub | 無 | TLS |
| `bfx-deploy` → GitHub attestation（Sigstore） | 對外 | 443／HTTPS；部署前以 `gh attestation verify` 驗 digest 的 build provenance（9i，PR #251；`docs/runbooks/deploy.md:42-49`） | 無（不用 GitHub token） | TLS |
| tailscaled（主機與 `bfx-tailscale`）→ Tailscale control plane、DERP | 對外 | Tailscale 管理 | node key | Tailscale 管理 |

應用程式碼沒有可由使用者指定的對外位址：所有對外目的地都是常數或部署設定（上表）。容器沒有 egress allowlist，
這與 10a 的扁平網路同屬已接受的殘餘風險。

### 10c. 資料分級

| 等級 | 資料 | 存放位置 | 控制 |
|---|---|---|---|
| 秘密：常駐服務 | bot：`DATABASE_URL`、`BFX_ADMIN_TOKEN`、`BFX_ADMIN_READ_TOKEN`、`BFX_VAULT_KEK`、`TELEGRAM_BOT_TOKEN`；webapi：`DATABASE_URL`、`BFX_ADMIN_READ_TOKEN` | `/opt/bfx/runtime/secrets/<service>/<KEY>`，`root:4600 0640`，掛在 `/run/secrets`（`deploy/vm/docker-compose.app.yml:35-47,214-228`） | 只從檔案讀、不看 env（`core/secret_files.py:62`）；部署前檢查擁有者與權限（`docs/runbooks/deploy.md:196-226`）；輪替見 `docs/runbooks/secret-rotation.md` |
| 秘密：一次性工作與主機工具 | `operator.env`（`bfx_operator`）、`research.env`（`bfx_research`）、`migrate.env`（owner）、`notify.env`（Telegram）、`tailscale.env`（第一次登入的 auth key）、`.env.postgres.runtime`（初始化密碼） | `/opt/bfx/runtime/*.env`，root 0600；資料服務的在 compose 檔旁，0600（`docs/runbooks/deploy.md:172-195`、`docs/runbooks/fresh-host-setup.md:10-15`） | 以 env 傳進一次性容器（`docker inspect` 看得到，已接受）；9i 的 provenance 驗證不需要 GitHub token（`gh attestation verify --bundle`，bundle 匿名讀自 GitHub attestation API）；`ghcr.env` 留著是因為 package 是 private，pull 與讀 manifest 都用它，GHCR 改 public 後才能刪 |
| 秘密：備份 | R2 S3 憑證、repo cipher passphrase | `~/bfx/pgbackrest/conf.d/r2.conf`；passphrase 另有離線保管（`docs/runbooks/offsite-dr.md:107-128`） | bucket 範圍的權限；cipher 加密 |
| 交易所憑證 | Bitfinex API key／secret | `exchange_account_credentials`，AES-256-GCM 信封加密，AAD 為帳戶 UUID，KEK 只在 bot（`core/crypto.py:53-85`、`apps/webapi.py:49-53`）；換憑證時以 HPKE 封裝給這次 bot run 的公鑰傳入（`core/sealed_credential.py:100-113`） | withdraw 權限關閉，開機與每 6 小時重查（`modules/execution/credential_compliance.py:48`）；webapi 讀不到 secret；明文不進 log、outbox 或 argv（`docs/runbooks/operations.md:693-697`） |
| 帳務：ledger 與交易狀態 | journal、觀測、basis、policy、outbox、`trading_state` | Postgres `bfx`；離機備份在 R2（加密） | 寫入者限定（10a）；journal 與觀測表 insert-once（§9 I-IDEM）；restore test 每月驗證（`docs/runbooks/operations.md:549-556`） |
| 市場與研究資料 | candles、`funding_stats`、`perp_funding_rates`、`liquidations`、研究結果 | Postgres `bfx`、`/home/ubuntu/bfx/reports` | 公開市場資料；公開站只輸出百分比，不輸出絕對金額（§9 I-PUB） |
| 個人資料 | operator 的 tailnet user ID 與 login、裝置名稱、tailnet IP | membership 的 `user_id`、outbox 的 `requested_by`；安全事件 log（`core/auth.py:56-62`）；`bfx-op` 的 journald 行（`deploy/vm/ops/bfx_op.py:165-167`） | Sentry 不帶預設的 PII（`send_default_pii=False`，`modules/observability/error_tracking.py:106`），但遮蔽只針對 secret：安全事件的 login／user ID 可能以 breadcrumb 進到 Sentry 事件（推論，未實測） |
| log | bot、webapi 的 JSON log（UTC、跳脫控制字元，`core/log_format.py:54,75`）；安全事件 logger `bfx.security`（`core/security_log.py:32`）；`bfx-op` journald；Sentry 事件；Telegram 告警 | 主機的 docker log 與 journald；homelab 的 Loki（保留 30 天，`docs/adr/2026-09-23-venue-refusal-kept-before-classified.md:66`） | 不記 token、帶 token 的 header 或 request body（§6「Process log 與安全事件」）；Sentry 與 Telegram 送出前遮蔽 secret（`error_tracking.py:60`、`alerts.py:196,438`）；沒有防竄改的離機保存 |

### 10d. 高成本工作

| 工作 | 在哪裡跑 | 成本與上限 |
|---|---|---|
| restore test（每月 1 日，及部署前的 change-triggered） | VM，`bfx-restore-test@`（`ubuntu`） | 隔離還原的 RTO 上限 3600 秒，加 migration 演練 1200 秒，unit 上限 7200 秒（`deploy/vm/systemd/bfx-restore-test@.service:22-24`）；從 R2 拉整個備份 |
| 備份 | VM，`bfx-pgbackrest-backup` | unit 上限 7200 秒（`bfx-pgbackrest-backup.service:11`）；上傳 R2 |
| 每週報告 | VM，`bfx-weekly-report`（每週一） | unit 上限 5400 秒（`bfx-weekly-report.service:25`）；研究與 ingest 步驟有自己的 `timeout`（600–1200 秒，`deploy/vm/ops/docker-compose.weekly-report.yml:76-91`），研究步驟失敗不擋報告；公開站是另一個 unit（`bfx-public-site.service:24`，上限 900 秒，build 300 秒） |
| 研究資料回補 | VM 一次性容器 | liquidations 預設每 25 秒一個 request、429 後睡 240 秒，完整回補數小時（`backend/scripts/ingest_liquidations.py:50-53`）；deriv status 客戶端每分鐘 18 個 request（`docs/runbooks/research-one-shot-jobs.md:17-19`） |
| 整合測試全量 | CI（`-n 4`，job 上限 30 分鐘，`.github/workflows/ci.yml:212,249`）；本機 `-n 6` | 每個 worker 一台拋棄式 Postgres（CI 是 19） |
| Bitfinex 已驗證端點 | bot | 每個 key 一個 gate 排序 nonce，背景讀取 10 秒截斷（`external/bitfinex/auth_rest.py:54,460-468`）；每個觀測 cycle 有 request 上限（`modules/execution/venue_observation.py:49,313`）；送單 token bucket（`pre_trade_limits.command_rate`，`modules/execution/safety/pre_trade.py:249-250`）；同一把 key 的其他使用者會撞 nonce（`docs/runbooks/operations.md:625`） |
| public CSV 與 proof summary | Cloudflare Pages 靜態檔（`borrowrate.pages.dev`） | 每週產生一次（CSV 每幣別約 87,600 列，`scripts/build_public_site.py`），網路流量只到 Pages、不到 VM；`_headers` 帶 `Cache-Control: public, max-age=3600` |
| webapi 私有 API | webapi | 每個 operator 每分鐘 120 次讀、30 次寫，超過回 429（`modules/api/ratelimit.py:4-5,61-62`） |

### 10e. TLS（已接受的控制）

營運 UI 唯一的入口是 Tailscale Serve，只在 tailnet 內（Funnel 已關閉，ADR 2026-10-15 D1 與 Amendment D1b）。
TLS 由 Serve 終結，憑證是 Tailscale 為 tailnet 名稱（`*.ts.net`）自動申請與更新的；協定版本與 cipher 由 Tailscale
決定，repo 與 VM 都不能設定。接受的理由：流量在進 Serve 之前已經走 WireGuard，只有 tailnet 內、被 grant 允許的裝置
連得到（10a），TLS 是第二層。我們依賴的是：Tailscale 的憑證自動更新、WireGuard 傳輸，以及 tailnet 開著 MagicDNS 與
HTTPS certificates（`fresh-host-setup.md:204`）。Serve 之後的 hop 是同一個 namespace 的 loopback（10b）。

### 10f. 個人資料：盤點、保存、刪除、外洩通報

**盤點。** 目前唯一的當事人是 operator 本人。個人資料是 10c「個人資料」列（tailnet user ID 與 login、裝置名稱、
tailnet IP），加上 operator 自己 Bitfinex 帳戶的帳務資料（餘額、offer、借出、利息；10c「帳務」列）。沒有其他使用者的
資料，沒有 email、電話或身分證件。

**保存。**

| 資料 | 保存多久 | 出處 |
|---|---|---|
| Postgres（membership、outbox、帳務） | 不刪：journal 與觀測表 insert-once，是帳務的依據 | §9 I-IDEM |
| 離機備份（R2，加密） | pgBackRest 保留 4 份 full、6 份 diff，之前的自動過期 | `deploy/vm/pgbackrest/pgbackrest.conf:9-10` |
| container log（Loki） | 30 天 | 10c「log」列 |
| Sentry 事件 | 依 Sentry SaaS 方案的保留期 | 10c |
| Telegram 告警 | 留在 Telegram 對話，不由本系統管理 | `docs/runbooks/operations.md`「6. 告警」 |

**刪除。** 只有 operator 本人的資料時，刪除就是 operator 自己移除 membership 或整個帳戶。對其他使用者的刪除請求流程
與實作延到 SP6（開放第二個使用者），屆時要處理 insert-once 帳務與備份中的副本。

**外洩通報。** 秘密或交易所憑證外洩時，照 `docs/runbooks/secret-rotation.md` 換掉，在 Bitfinex 撤銷舊 key，並寫一份
事故紀錄（`docs/incidents/TEMPLATE.md`）。目前當事人只有 operator 本人，不需要對外通報；SP6 之後要依個資法第 12 條
在查明後通知當事人。

**法規對照（P4，2026-10-23 查核）。**

- 個資法：第 51 條第 1 項第 1 款，自然人為單純個人或家庭活動之目的蒐集、處理或利用個人資料，不適用本法
  （[全國法規資料庫](https://law.moj.gov.tw/LawClass/LawSingle.aspx?pcode=I0050021&flno=51)）。目前只處理 operator
  自己的資料，屬這一款；開放第二個使用者（SP6）後就是非公務機關蒐集他人資料，告知（第 8 條）、外洩通知（第 12 條）、
  當事人請求（第 3 條）都要做到。
- Bitfinex：官方的 margin lending 頁說明第三方工具可以透過 API key 接入，Bitfinex 不背書，API 權限由客戶自己負責，
  並建議用權限受限的 key；P2P 放貸市場依 Terms of Service 提供（[margin lending](https://www.bitfinex.com/margin-lending/)）。
  本系統的 key 關閉 withdraw 權限並定期重查（10c）。Terms of Service 全文 Bitfinex 擋自動抓取，**尚未逐條核對**；
  代他人操作帳戶（SP6）前必須核對。

---

### 10g. 加密盤點（ASVS V11.1.2）

每一種加密或簽章：用什麼演算法、key 在哪、保護什麼、**保護不了什麼**。輪替程序見 `docs/runbooks/secret-rotation.md`。

| 用途 | 演算法 | key 與位置 | 保護 | 保護不了 |
|---|---|---|---|---|
| 交易所憑證落地（vault） | AES-256-GCM 信封：每筆一把 DEK 加密 secret，KEK 包住 DEK，兩層都帶帳戶 UUID 為 AAD（`core/crypto.py:53-85`） | KEK：bot 的秘密檔 `secrets/bot/BFX_VAULT_KEK`（`root:4600 0640`），webapi 拒絕持有（`apps/webapi.py:49-53`） | DB 或備份外洩時的 API secret；把密文搬到別的帳戶列（AAD 不符就解不開） | 主機 root（讀得到 KEK 檔，D14 接受「主機等同 root」）；bot 程序記憶體 |
| 換憑證時的傳遞 | HPKE base mode：DHKEM(X25519, HKDF-SHA256)／HKDF-SHA256／ChaCha20-Poly1305，`info` 綁帳戶、recipient 與 request（`core/sealed_credential.py` 的 `SealContext.info`） | 私鑰只在這次 bot 程序的記憶體；公鑰在 `credential_rotation_recipients` | 從 operator CLI 到 bot 的路上（outbox、DB、log 都只看到密文）；重啟後舊密文永遠打不開 | operator 自己的終端機輸入；執行中的 bot 程序 |
| Bitfinex 請求簽章 | HMAC-SHA384（`external/bitfinex/auth_ws.py:336-361`，REST 與 WS 認證） | API secret（解密後只在 bot 記憶體） | 請求的完整性與身分 | 機密性（請求內容靠 TLS）；secret 本身外洩 |
| 異地備份 | pgBackRest `repo1-cipher-type=aes-256-cbc`，key 由 `repo1-cipher-pass` 導出（`deploy/vm/pgbackrest/pgbackrest.conf:8`） | passphrase：VM 的 `/home/ubuntu/bfx/pgbackrest/conf.d/r2.conf`，另有離線保管（`docs/runbooks/offsite-dr.md:128-129`）；新設的至少 32 字（`scripts/setup-pgbackrest-r2.sh`） | R2 上的備份內容 | 竄改偵測（CBC 沒有 AEAD；接受，靠 manifest checksum 與每月 restore test，ASVS V11.3.3 裁決）；VM 上的明文資料庫 |
| 傳輸 | TLS：Tailscale Serve（營運入口，§10e）；R2、Bitfinex、Telegram、Sentry、Cloudflare 的 HTTPS | 各服務端的憑證；VM 不持有私鑰（Serve 的憑證由 tailscaled 管理） | 路上的竊聽與竄改 | 端點本身；VM 內部的明文連線（webapi→bot、Postgres，D14 接受） |

### 10h. tailnet 身分的強度與 session（ASVS V6.1.3、V7.1、V7.3）

app 沒有自己的登入與 session（ADR 2026-10-15 D2）；強度與時效都由 GitHub（IdP）、Tailscale 與 OCI 的設定決定。下表的值是 2026-10-24 讀出的，決定與理由在同一 ADR 的 Amendment (2026-10-24)。

| 路徑 | 第一關 | 強度 | 時效 |
|---|---|---|---|
| UI（Serve） | 已登錄的 operator 裝置，加上 grant 給的 capability（10a） | 登錄裝置時：GitHub 密碼＋兩步驟驗證（因子記在 maintainer 私有的威脅模型）；之後只靠持有裝置 | node key 到期：tailnet 設定 180 天（Tailscale 預設，未縮短）；不設 idle 時限，閒置由裝置螢幕鎖承擔 |
| CLI `sudo bfx-op`（Tailscale SSH） | check mode 回 IdP 驗證 | 同上；GitHub 的 web session 還在時不會再問密碼與兩步驟驗證（廠商行為，推論，未實測） | 12 小時重新驗證（ADR D4d） |
| `bfx-op halt`、Console 上的 shell | OCI Console Connection | OCI 帳號的密碼＋MFA | OCI Console 的 session |

- **最低強度假設**：app 收不到 IdP 的 `acr`／`amr`／`auth_time`，一律假設最低強度（持有裝置＋一個可被釣魚的因子），不以 ADR D1 的「IdP 只用硬體金鑰」為前提，所以 UI 只有讀取與降低曝險的寫入（10a「動作的分界」）。
- **各段時效的關係**：GitHub 的 web session 決定 check mode 回 IdP 時要不要重新輸入；node key 決定裝置能不能留在 tailnet（UI 與 SSH 都靠它）；check mode 的 12 小時只管 SSH。最短的一段不會延長其他段：node key 到期後，即使 GitHub session 還在，裝置也要重新登入 tailnet。
- **允許的 operator 裝置**：一台 operator 的筆電（2026-10-24 `tailscale status --json`：除了主機節點 `oci-a1`，tailnet 沒有其他未加 tag 的節點）。新增裝置前先在這裡加列；admin console 的 Machines 出現不在清單上的裝置時，照下面的終止步驟處理，並換 GitHub 的密碼與 2FA。
- **終止 operator 的存取**（裝置遺失、帳號疑似被盜）：
  1. Tailscale admin console → Machines → 該裝置 → Remove：node key 立即失效，UI 與 Tailscale SSH 同時斷。
  2. 帳號疑似被盜：GitHub 改密碼、重設 2FA、在 Settings → Sessions 登出其他 session；再到 admin console 確認沒有新登錄的裝置。
  3. 要撤銷的是整個人（第二個 operator 出現之後才會發生）：拿掉 tailnet policy 的 grant 與 SSH 規則裡的這個人，再由 owner role 刪他的 `exchange_account_memberships` 列；webapi 的 `BFX_OPERATOR_TAILNET_USER_ID` 換成留下的 operator。

## 11. Related

設計決策紀錄（ADR）在 `docs/adr/`；本文件只記錄現行、由程式碼驗證過的規則。ledger 取代 event sourcing 的決策與切換見 `docs/adr/2026-09-28-ledger-journal-and-venue-mirror-replace-event-sourcing.md` 及其後的 ledger ADR。

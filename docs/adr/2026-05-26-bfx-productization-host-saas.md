---
title: 產品化走 host SaaS + 準 non-custodial 信任架構
date: 2026-05-26
status: active
tags: [bfx-funding-bot, decision, productization, security]
---

# 產品化走 host SaaS + 準 non-custodial 信任架構

## Context

bfx-funding-bot 是 Bitfinex 自動放貸 bot。產品化路徑的規劃性決策：方向定案，但執行以策略驗證通過為前提（實盤證明可行才啟動產品化）。

決策前已排除「另做 funding 監控看板」：funding rate 看板已被免費化，是紅海。真正的產品方向是 bot 本身的產品化。

## Options Considered

部署模式（一翻則使用者、變現、監管、信任全跟著翻）：

- **A. host SaaS**：我們跑 bot，使用者連 Bitfinex 限權 key。優點：市場大、對一般用戶門檻低。缺點：要扛 key 託管、信任門檻與可能的監管。
- **B. 使用者自跑**：給部署包，使用者自填 key 自跑。優點：免監管、免信任、免 key 託管。缺點：門檻高（近工程師）、市場小，等同 open-source script。
- **C. 混合（先自跑，後 host）**：降早期風險，但要維護兩套；自跑階段無助於驗證「一般人願意使用」，只吸引工程師。

信任 / key 託管架構（host 模式的命門）：custodial（保管資金）、全 self-host non-custodial（即選項 B）、**準 non-custodial**（保管 key，但 key 限權、提不了款）。

監管路徑（host 模式必答）：

- **A. 倚賴結構免牌照**：non-custodial 設計使銀行法吸金、虛擬資產服務法借貸商定義、AML 的 VASP 登記三條的構成要件天然不成立，主張純軟體工具 / SaaS。優點：單人可行、零牌照成本。缺點：靠結構紀律維持，立法變動有殘餘風險。
- **B. 主動取牌照 / 納管**：法遵確定性高，但成本高，且現行法沒有對應牌照可取。
- **C. 重構避監管（改 self-host）**：即部署模式選項 B，已放棄。

冷啟動對象與管道：先服務現有手動放貸者（痛點是手動續單繁瑣、無切換成本）；競品 bot 用戶屬搶份額，只作機會性副線；閒置資金新手需從零教育，成本最高，先不碰。管道上的選擇是「績效透明內容引擎」對「先低調小範圍、產品成形再公開」。

## Decision

- 部署模式：終局走 **A. host SaaS**。
- 信任架構：**準 non-custodial**。強制並驗證使用者建立「只開 funding、關 withdraw」的限權 key；key 加密儲存（envelope encryption + KMS，密文落 DB、只在 worker 記憶體解密、不入 log、不可導出）；使用者可隨時在 Bitfinex 端撤銷。核心敘事是「保管 key，但 key 提不了款」。
- 感知信任：公開實盤績效、透明 / 開源核心、先從小範圍熟人用戶起步、漸進 onboarding（paper 模式先看再授權）。
- 用量限額是產品分層，**不是安全機制**：Bitfinex key 設不了金額上限，安全只靠 key 關提現，最壞情況也提不走本金。早期以邀請制控量，可降低單戶損失嚴重度，但不降低 key 託管的攻擊面。
- 監管定性：採 **A. 倚賴結構免牌照**，承重論點是 non-custodial 結構避開上述三條，而非「目前沒在管」。配 4 條 binding constraints：
  1. 永不持有可提款的 key。
  2. 行銷不保證收益（認定看實質，不看錢有沒有進我方帳戶）。
  3. 收費採訂閱，不採分潤。
  4. 不代收法幣。

  國際上早期對美國與歐盟設 geofence（受規範的 crypto portfolio management 服務），先打寬鬆管轄。
- Bitfinex ToS：分享 key 須事前同意，屬 consent gate 而非禁令。MVP 倚賴市場上同類服務長期被容忍的現況、關提現的 key，以及使用者授權聲明（用 key 下的指令視為用戶本人行為）；向交易所取得事前同意或 formalize 合作，列為驗證通過之後的工作。
- 冷啟動：主線是現有手動放貸者；管道主軸是績效透明內容引擎，驗證期即開跑（驗證副產品即獲客資產）；不碰付費投放與 cold outreach。

## Rationale

- 選 host 而非自跑：只有 host 有真正的市場與商業空間；自跑等同 open-source script。
- host 的命門（交 key 的信任）之所以可解，是 funding bot 的結構優勢：Bitfinex key 可關提現，最壞情況（被駭）也只是亂放貸、本金提不走，安全代價遠小於 trading bot 的資金 custody。相較自跑，host 多扛 key 加密工程、信任建立與可能的監管，這是換取市場與商業空間的必要代價。
- 不選混合：自跑階段無助於驗證核心假設，且要維護兩套。
- 不選 client-side 零知識加密：always-on bot 必須常駐可解密 key，零知識不可行；務實採「加密存放 + 限權 + 透明」。

## Consequences

- 產品化是 gated 的：策略驗證結案前不啟動。
- key 保管、加密與撤銷流程成為產品的核心安全面，其設計見 [2026-06-07-sp2-bfx-key-vault](2026-06-07-sp2-bfx-key-vault.md)。

### Amendment (2026-09-27)：Phase 5 願景

repo 公開前，原 `ROADMAP.md` 移出 repo；其中仍有效的只剩 Phase 5 願景，其餘已由各 ADR 承接（見 [2026-09-23-go-era-openspec-design-disposition](2026-09-23-go-era-openspec-design-disposition.md)）。

- **Phase 5 = SaaS 多租戶 + scale-up**：解 cap、多 cells、多策略；per-tenant 帳號（vault 載入加密 API key，取代寫死的單一 `account_id`）；用戶 API / dashboard（auth、API key at-rest 加密、用量配額）；scale path 單體、多機、服務拆分。
- 執行模型已改由 [2026-08-31-account-isolated-execution-target-architecture](2026-08-31-account-isolated-execution-target-architecture.md)（shared control plane + account-isolated worker）與 [2026-06-06-frontend-saas-architecture](2026-06-06-frontend-saas-architecture.md)（一租戶一 daemon）定案，舊 ROADMAP 的「多機 pub/sub 到微服務」路徑不再是現行方向。

## Revocation Triggers

- 虛擬資產服務法（草案）的 catch-all 條款，或 AML 的「提供相關管理工具」把 non-custodial bot 納入管制：重評監管定性。

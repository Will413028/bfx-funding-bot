# Postgres 18 的保留、還原與刪除

正式資料庫於 2026-12-24 17:53 UTC 起跑 19（volume `bfx_pgdata_19`）。切換前的 18 還留著：

- volume `bfx_bfx_pgdata`、映像檔 `bfx-postgres:18` 與 `bfx-postgres:local`（切換前的映像檔）
- R2 上 18 的備份，照保留期自動過期
- `deploy/vm/postgres/Dockerfile` 的 `base-18`、`evidence.py` 的 18 digest、`--postgres-image bfx-postgres:18`

**不可再把 18 當正式資料庫啟動**：它的資金紀錄停在切換當下。出問題時往前修，或用 19 的備份還原（`offsite-dr.md`）。

## 還原一份 18 的備份

還原演練預設用正式容器的映像檔（19），18 的備份要指名映像檔。label 用
`docker exec -u postgres bfx-postgres pgbackrest --stanza=bfx info` 裡 `db (prior)` 的那些：

```bash
bash /home/ubuntu/bfx-releases/current/deploy/vm/pgbackrest/restore-drill.sh \
  --backup-label <label> --postgres-image bfx-postgres:18 --output /home/ubuntu/dr-debug/restore-18.json
```

## 刪除

條件：2027-01-07 之後、19 通過一次每月還原演練（`bfx-restore-test.timer`），並經核准。

```bash
docker volume rm bfx_bfx_pgdata
docker image rm bfx-postgres:18 bfx-postgres:local
```

同一個 PR 刪掉上面第三項的程式與測試，還有這份 runbook。

下次換大版本時，2026-12 用過的轉換與比對工具及逐步指令在 git 歷史：
`git show 5ad0364d:deploy/vm/postgres/upgrade.sh`（同一個 commit 的 `compare_clusters.py`、`docs/runbooks/postgres-major-upgrade.md`）。

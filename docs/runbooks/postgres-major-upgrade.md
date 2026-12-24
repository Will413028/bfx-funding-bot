# Postgres 大版本升級（18 → 19）

把正式資料庫從 18 換成 19。計畫與決定見 `docs/plans/2026-12-24-postgres-19-upgrade.md`。
bot 與 webapi 全程用原本的 release：**這段期間不合併、不部署**。

轉換由 `deploy/vm/postgres/upgrade.sh` 做：18 以唯讀、無網路的方式開起來，匯出後匯入一個新的
19 volume，再由 `compare_clusters.py` 比對角色、權限、schema、序列與每張表的內容。有任何差異就
exit 1 並刪掉新 volume；18 的 volume 從頭到尾只被讀取。

## 事前

- 支援兩個版本的 release 已部署，正式資料庫跑的是 `bfx-postgres:18`，VM checkout 的 `.env` 是：

  ```
  BFX_PG_MAJOR=18
  BFX_PG_VOLUME=bfx_bfx_pgdata
  ```

- 建好 19 的映像檔（不影響正式服務）：

  ```bash
  cd /home/ubuntu/bfx-funding-bot
  BFX_PG_MAJOR=19 docker compose -p bfx -f docker-compose.bot.yml build postgres
  ```

## 切換

```bash
cd /home/ubuntu/bfx-funding-bot
DC="docker compose -p bfx -f docker-compose.bot.yml"
TIMERS="bfx-deploy.timer bfx-pgbackrest-backup.timer bfx-pgbackrest-status.timer bfx-backup-check.timer bfx-restore-test.timer bfx-weekly-report.timer bfx-public-site.timer"

# 1. 停機前先跑完整備份，再停掉所有會用到資料庫的東西
bash deploy/vm/pgbackrest/backup.sh --type full
sudo systemctl stop $TIMERS
systemctl is-active bfx-deploy.service bfx-pgbackrest-backup.service 'bfx-restore-test@*' bfx-weekly-report.service   # 都不是 active
docker stop -t 60 bfx-bot bfx-webapi
docker exec bfx-postgres psql -U bfx -d bfx -Atc "SELECT usename, application_name FROM pg_stat_activity WHERE datname = 'bfx' AND pid <> pg_backend_pid()"   # 空的

# 2. 停寫後補一份差異備份（連同上一步的完整備份，就是切換當下的 18），然後停 18
bash deploy/vm/pgbackrest/backup.sh --type diff
docker stop -t 120 bfx-postgres

# 3. 轉換並比對（約 4 分鐘）；成功才改用 19，失敗就停在這裡走「退回」
bash deploy/vm/postgres/upgrade.sh bfx_bfx_pgdata bfx_pgdata_19 \
  && printf 'BFX_PG_MAJOR=19\nBFX_PG_VOLUME=bfx_pgdata_19\n' > .env
cat .env        # 必須是 19 才往下

# 4. 先升級備份的 stanza，再啟動 19
$DC up -d --no-deps --no-build --dry-run postgres        # 只有 bfx-postgres Recreate
$DC run --rm --no-deps -u postgres --entrypoint pgbackrest postgres --stanza=bfx --no-online stanza-upgrade
$DC up -d --wait --no-deps --no-build postgres
docker inspect -f '{{.State.Health.Status}} {{.Config.Image}}' bfx-postgres   # healthy bfx-postgres:19
docker exec -u postgres bfx-postgres pgbackrest --stanza=bfx check
bash deploy/vm/pgbackrest/backup.sh --type full

# 5. 放行點：以上全過才往下。啟動之後就不能退回 18
docker start bfx-webapi bfx-bot

# 6. 對帳 conserved 之後，恢復 timer 並立刻從 R2 還原一次 19
sudo systemctl start $TIMERS
sudo systemctl start bfx-restore-test@current.service
```

## 退回

**第 5 步之前**：沒有程式寫過 19，退回不會遺失資料。

```bash
docker rm -f bfx-postgres
docker volume rm bfx_pgdata_19        # 不刪的話，下次重試可能啟動到這份過期的資料（已轉換失敗時本來就沒有）
printf 'BFX_PG_MAJOR=18\nBFX_PG_VOLUME=bfx_bfx_pgdata\n' > .env
# 只有已經跑過 stanza-upgrade 才需要這行
$DC run --rm --no-deps -u postgres --entrypoint pgbackrest postgres --stanza=bfx --no-online stanza-upgrade
$DC up -d --wait --no-deps --no-build postgres
docker exec -u postgres bfx-postgres pgbackrest --stanza=bfx check
bash deploy/vm/pgbackrest/backup.sh --type full
docker start bfx-webapi bfx-bot && sudo systemctl start $TIMERS
```

**第 5 步之後**：18 那份沒有新的資金紀錄，不可再啟動。往前修，或用 19 的備份還原（`offsite-dr.md`）。

## 切換之後

18 的 volume、`bfx-postgres:18` 與 Dockerfile 裡的 18 保留到切換滿 14 天，而且 19 通過一次每月還原演練，
再經核准刪除。還原演練預設用正式容器當下的映像檔；要還原 18 時期的備份，指名那份備份與 18 的映像檔：

```bash
bash /home/ubuntu/bfx-releases/current/deploy/vm/pgbackrest/restore-drill.sh \
  --backup-label <18 的備份 label> --postgres-image bfx-postgres:18
```

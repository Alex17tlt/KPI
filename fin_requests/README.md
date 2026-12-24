# Financial Requests Bot Service (`fin_requests`)

Standalone Telegram + Slack + Google Sheets service for digitized financial department requests, built according to `7CFO - ТЗ на разработку FIN-бота _ v1.0.txt`.

It runs **independently** of the KPI tracker today (`data/fin_requests.db`, separate bot tokens) and is structured for a clean merge into `app/` later:
- All database tables are prefixed with `fin_`.
- Domain logic (`fin_requests/service.py`) has zero Telegram/Slack/Sheets SDK dependencies.
- Configuration is isolated behind `FIN_*` environment variables.

## 1. Setup

1. Install dependencies into the shared `.venv`:
   ```powershell
   .\.venv\Scripts\python.exe -m pip install -r fin_requests\requirements.txt
   ```
2. Copy `fin_requests\.env.example` into `fin_requests\.env` (or add the `FIN_*` variables to the root `.env`) and fill in:
   - `FIN_TG_BOT_TOKEN` — **separate** Telegram bot token from `@BotFather`.
   - `FIN_ADMIN_TG_IDS` — your Telegram numeric user ID (comma-separated if multiple).
   - `FIN_CFO_TG_IDS` — optional CFO Telegram user IDs (same full permissions as admin).
   - `FIN_WORKER_TG_IDS` / `FIN_WORKER_SLACK_IDS` — finance department worker IDs (comma-separated). These roles cannot be added from the bot.
   - `FIN_SLACK_BOT_TOKEN` & `FIN_SLACK_APP_TOKEN` — **separate** Slack app with Socket Mode enabled, slash command `/fin`, Interactivity enabled, and DM message events (`message.im`).
   - `FIN_SLACK_TEAM_ID` — Slack workspace ID guard (`T09T15BDACQ`).
   - `FIN_SPREADSHEET_CREDS_FILE` — path to `spreadsheet_creds.json` (reused from KPI app).
   - `FIN_SHEET_URL` or `FIN_SHEET_ID` — the target FIN Google Spreadsheet (must be shared with the service account email from `spreadsheet_creds.json`).
3. Start the service (Windows):
   ```powershell
   .\start_fin_requests.ps1
   ```

## 1b. Running on Ubuntu VPS (as `root`)

Assuming the repo is cloned at `/root/KPI` (replace with your actual path if different):

1. Install dependencies into the venv (create one if it doesn't exist yet):
   ```bash
   cd /root/KPI
   python3 -m venv .venv   # skip if .venv already exists
   .venv/bin/pip install -r fin_requests/requirements.txt
   ```
   *(Make sure `spreadsheet_creds.json` and `.env` / `fin_requests/.env` are in place on the VPS.)*

2. Quick foreground test (check logs, confirm TG + Slack connect cleanly, then `Ctrl+C`):
   ```bash
   .venv/bin/python -m fin_requests.main
   ```

3. Run continuously as a `systemd` service (auto-start on boot + auto-restart on crash):
   ```bash
   cat >/etc/systemd/system/fin-requests.service <<'EOF'
   [Unit]
   Description=Financial Requests Bot Service (Telegram + Slack + Google Sheets)
   After=network-online.target
   Wants=network-online.target

   [Service]
   Type=simple
   User=root
   WorkingDirectory=/root/KPI
   ExecStart=/root/KPI/.venv/bin/python -m fin_requests.main
   Restart=always
   RestartSec=5
   Environment=PYTHONUNBUFFERED=1

   [Install]
   WantedBy=multi-user.target
   EOF

   systemctl daemon-reload
   systemctl enable --now fin-requests
   ```

4. Useful commands:
   ```bash
   systemctl status fin-requests        # check status
   journalctl -u fin-requests -f        # live logs
   systemctl restart fin-requests       # restart after .env changes
   git pull && systemctl restart fin-requests   # deploy updates
   systemctl stop fin-requests          # stop service
   ```

5. SQLite backup on Linux:
   ```bash
   .venv/bin/python -c "import sqlite3; src=sqlite3.connect('data/fin_requests.db'); dst=sqlite3.connect('data/fin_requests_backup.db'); src.backup(dst); dst.close(); src.close()"
   ```

## 2. Admin Guide (Telegram Admin Panel)

Only users with role `admin` or `cfo` (identical permissions) see `⚙️ Админ-панель` in the Telegram bot. All edits are recorded in `fin_audit_log`.

Editable sections:
- **Отделы (`fin_departments`)** — add, rename, activate/deactivate (separate from KPI's `departments` table until merge).
- **Категории расхода (`fin_expense_categories`)** — add, rename, activate/deactivate.
- **Методы оплаты (`fin_payment_methods`)** — add, rename, toggle **`requires_hash`** (whether `HASH` is mandatory on closing), activate/deactivate.
- **Валюты (`fin_currencies`)** — add currency code + decimal places (0–8), edit decimals, activate/deactivate.
- **Срочности (`fin_urgencies`)** — add name + numeric priority (higher = earlier in queue) + urgent flag, edit, activate/deactivate.
- **Пользователи (`fin_users` allowlist)** — add/edit requesters with `ФИО`, `Метка баера`, `Telegram user_id`, `Slack user_id`, and `Отдел`. The bot can add only `requester` users. `fin_worker`, `cfo`, and `admin` are seeded from `FIN_WORKER_TG_IDS` / `FIN_WORKER_SLACK_IDS`, `FIN_CFO_TG_IDS`, and `FIN_ADMIN_TG_IDS`. On startup, any leftover `fin_worker` whose IDs are not in those env lists is demoted to `requester`. Roles and privileged TG/Slack IDs cannot be changed in the bot. Block/unblock still works immediately across both TG and Slack.

Deactivating a dictionary item hides it from new forms while preserving all historical requests and sheet rows.

## 3. Google Sheets Contract

Required tabs (must already exist with headers in row 1):
- `В очереди`
- `В работе`
- `Отложенные`
- `Выполненные`
- `Отмененные`

Optional tab (TZ section 6.1):
- `Все заявки` — all confirmed requests, 1 row per `id задачи`. Synced automatically if the tab exists; skipped cleanly with a warning if only the 5 status tabs exist.

Supported exact column headers (order and casing preserved; columns are **never** added/renamed/reordered):
`id задачи`, `Дата`, `ФИ`, `Метка баера`, `Отдел`, `Категория расхода`, `Метод`, `Сумма`, `Валюта`, `Converted $`, `Реквизиты`, `Комментарий заявителя`, `Ответственный`, `Срочность`

Optional columns (filled **only** if already present on a tab):
`Статус`, `fact_summ`, `actual_currency`, `HASH`, `Комментарий выполненной задачи`, `Причина отмены`, `отбивка старой заявки` (always left blank).

Guarantees:
- Written with `value_input_option="RAW"` so ID/HASH/requisites stay text and formulas are never evaluated.
- Empty values are written as `""` (never `0`). `Converted $` stays blank until CFO approves FX policy.
- Sync reads the **current** DB row on every retry, so out-of-order retries cannot revert a row to a stale status.

## 4. Roles & Security Rules

- **Privileged roles come from `.env` only:** `fin_worker`, `cfo`, and `admin` are seeded from `FIN_WORKER_TG_IDS` / `FIN_WORKER_SLACK_IDS`, `FIN_CFO_TG_IDS`, and `FIN_ADMIN_TG_IDS`. The bot can add only `requester` users, and roles cannot be changed in the bot UI. Restart the service after changing these IDs. Finance actions also check the env lists at runtime, so a leftover DB `fin_worker` without a matching env ID cannot handle requests.
- **Telegram only for finance/admin:** `service.require_fin_handler` and `service.require_admin` explicitly reject `platform == "slack"` server-side.
- **Private chats only:** Payment requisites and confirmations are never sent to group chats or public Slack channels.
- **Log redaction:** Requisites and transaction hashes are redacted via `validation.redact_sensitive`.
- **Idempotency & concurrency:** `fin_idempotency_keys` prevents duplicate request creation; optimistic locking (`version`) + atomic SQL `UPDATE ... WHERE status = 'QUEUED'` prevents two fin workers from claiming the same request.

## 5. Backup & Restore (SQLite)

Because SQLite runs in WAL mode, take consistent backups using SQLite's backup API (do not just copy a live `.db` file without `-wal`/`-shm`):
```powershell
.\.venv\Scripts\python.exe -c "import sqlite3; src=sqlite3.connect('data/fin_requests.db'); dst=sqlite3.connect('data/fin_requests_backup.db'); src.backup(dst); dst.close(); src.close()"
```
To restore:
1. Stop `start_fin_requests.ps1`.
2. Replace `data/fin_requests.db` (and remove stale `-wal`/`-shm` files if present).
3. Start `start_fin_requests.ps1` again — pending `fin_outbox` rows resume automatically.

## 6. Future Merge into KPI App (`app/`)

1. Move `fin_requests/models.py` classes into `app/models.py` (inheriting from `app.db.Base`). Zero table name conflicts thanks to `fin_*` prefix.
2. Switch `fin_requests/service.py` to use `app.db.SessionLocal` and point `DATABASE_URL` to `kpi.db`.
3. Optionally map `fin_users` to `users` and link `fin_departments` to `departments`.
4. Start the Telegram bot, Slack Socket Mode handler, and `BackgroundWorker` from `app/main.py` lifespan.
5. Add KPI web views/routers directly over `fin_requests` (timestamps `created_at`, `accepted_at`, `paid_at`, `completed_at` are ready for resolution-time KPI metrics).

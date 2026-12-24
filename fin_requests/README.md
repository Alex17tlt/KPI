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
   - `FIN_SLACK_BOT_TOKEN` & `FIN_SLACK_APP_TOKEN` — **separate** Slack app with Socket Mode enabled, slash command `/fin`, Interactivity enabled, DM message events (`message.im`), App Home tab enabled (`app_home_opened`), and bot scope **`users:read`** (for auto-enrolling active non-guest workspace members on first use).
   - `FIN_SLACK_TEAM_ID` — Slack workspace ID guard (`T09T15BDACQ`, required for Slack auto-enrollment; events with missing/mismatched `team_id` are rejected).
   - `FIN_SPREADSHEET_CREDS_FILE` — path to `spreadsheet_creds.json` (reused from KPI app).
   - `FIN_SHEET_URL` or `FIN_SHEET_ID` — the target FIN Google Spreadsheet (must be shared with the service account email from `spreadsheet_creds.json`).
   - Edit `fin_requests/privileged_users.py` to add your hard-coded **`admin`**, **`cfo`**, and **`fin_worker`** users (`name`, `tg_id`, `slack_id`). They are NOT configured in `.env`.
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
- **Отделы (`fin_departments`)** — add, rename, activate/deactivate, permanently delete (separate from KPI's `departments` table until merge). Deletion asks for confirmation, unassigns users from that department, and keeps the department name snapshot on historical requests.
- **Категории расхода (`fin_expense_categories`)** — add, rename, activate/deactivate.
- **Методы оплаты (`fin_payment_methods`)** — add, rename, toggle **`requires_hash`** (whether `HASH` is mandatory on closing), activate/deactivate.
- **Валюты (`fin_currencies`)** — add currency code + decimal places (0–8), edit decimals, activate/deactivate.
- **Срочности (`fin_urgencies`)** — add name + numeric priority (higher = earlier in queue) + urgent flag, edit, activate/deactivate.
- **Пользователи (`fin_users` allowlist)** — add/edit/block/permanently delete **requesters only** (`ФИО`, `Метка баера`, `Telegram user_id`, `Slack user_id`, `Отдел`). Permanent deletion asks for confirmation and works for requesters with no historical requests; requesters with existing requests must be blocked instead to preserve history. Requesters cannot be assigned to the Finance department. Hard-coded `admin`, `cfo`, and `fin_worker` accounts come from `fin_requests/privileged_users.py` and are shown read-only (cannot be added, edited, blocked, or removed from the bot UI).
- **📨 Кто получает заявки (`fin_worker_routing`)** — instant `✅` / `⬜` checklist for `admin`, `cfo`, and `fin_worker` accounts. Unchecking a `fin_worker` removes them from the requests loop: they stop receiving new request notifications (whether submitted in TG or Slack), cannot claim new requests, cannot be chosen as a reassignment target, and postpone reminders reroute to enabled handlers. Unchecking an `admin` or `cfo` disables request notifications and reassignment for them while keeping their supervisor queue access and system alerts.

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

- **Privileged roles come from `fin_requests/privileged_users.py` only:** `admin`, `cfo`, and `fin_worker` entries (`name`, `tg_id`, `slack_id`) are synced on startup and checked at runtime. They cannot be added, edited, blocked, or removed in the bot UI. The bot UI can add only `requester` users and cannot assign them to the Finance department. Restart the service after editing `fin_requests/privileged_users.py`. On startup, any leftover DB privileged user missing from `privileged_users.py` is demoted to `requester`.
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

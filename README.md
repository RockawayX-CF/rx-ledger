# RockawayX liquid book ledger

A live, shared ledger of the liquid book: positions, loans, looped yields, scenarios, re-investment plans,
a cash calendar, charts, loop calculators, the NAV sheet, benchmark statistics and a notes strip.
One Python file serves one HTML page; edits are saved in SQLite and pushed live to every open tab.

**No fund data is kept in this repository.** Positions, loans, NAV history and notes live only in the
server's database. `seed.json` and `perf-history.json` are git-ignored on purpose.

## How it runs

```
browser ──GET /──────────────► server.py ──► index.html  (re-read on every request)
        ──GET /api/data──────►           ──► data/ledger.db  (SQLite, every record; or Postgres, see below)
        ──PUT/DELETE /api/doc►           ──► writes one record, then tells every open tab
        ◄─GET /api/events (SSE)─          (live updates)
```

- `server.py` runs on Python 3.8 or newer and listens on one address and port.
  It uses the UnderQuant Loguru setup. Installed services supply settings through the environment.
- All calculations happen in the browser; the server only stores and returns records.
- Collections: `positions`, `loans`, `plans`, `settings`. `settings` also holds the NAV/benchmark months
  (`perf-YYYY-MM`) and notes (`note-<id>`).
- The server answers only requests addressed to its own host name/IP (`RX_HOST`, `RX_ALLOWED_HOSTS`),
  which blocks DNS-rebinding pages. There is no login: keep it on a VPN-only address.
- Daily snapshots to `data/backups/`, taken in the first hour the server runs each day (server local time):
  `ledger-YYYY-MM-DD.db` on SQLite. On Postgres, a row in the `snapshots` table (id, time, document count,
  every document as `jsonb`) plus `ledger-YYYY-MM-DD.json` on the ledger server as a second copy.
  Every snapshot is kept; nothing is deleted automatically. `RX_SNAPSHOT_EVERY=week` switches back to
  one per ISO week (`YYYY-Www`). Snapshots taken before the switch to daily keep their week ids.
- On-demand snapshots: the **Snapshot** button in the page header (or `POST /api/snapshot` with
  `{"label": "..."}`) saves the whole ledger right away, in the same places as the daily one.
  Its id is `<day>.<HHMMSS>` (e.g. `2026-11-25.143005`), so it sits next to that day's snapshot and
  never replaces it. `GET /api/snapshots` lists what is stored.

## Layout

| Path | What |
|---|---|
| `server.py` | The server |
| `index.html` | Built page that the server serves (commit it after `build.py`) |
| `page/ledger.html` | Page source (same page as the claude.ai version) |
| `page/shim.js` | Small adapter that points the page at `server.py` |
| `build.py` | `page/` → `index.html` (also strips the wallet-address field) |
| `requirements.txt` | Logging, local `.env` and Postgres driver dependencies |
| `install-user.sh` | Install without sudo: systemd user service, or cron keep-alive |
| `install.sh` | Install as root with a systemd service |
| `tools/ledger-at.py` | Ledger at any past moment, or the change history of a record (Postgres) |
| `tools/load-postgres.py` | Copy `ledger.db` or a JSON snapshot into Postgres (move or restore) |
| `tools/import-history.py` | One-off load of NAV + benchmark history into the database |

## Run in screen

Set up the virtual environment once from the clone.

```sh
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install -r requirements.txt
```

If `install-user.sh` already set up the ledger under this account, copy its configuration
to `.env` to keep the same VPN address and database.

```sh
[ -f .env ] || cp ~/.local/share/rx-ledger/env .env
```

For a fresh setup, copy `.env.example` to `.env` and edit it. Set `RX_HOST` to the
server's VPN IP for remote access. To reuse a database from another installation,
set `RX_DATA_DIR` to the directory containing `ledger.db`. The server loads `.env`
from the script's directory. Existing environment variables take precedence.
Set `SCRIPT_OWNER` and the screen logging settings below before launch.

Stop any previous instance and its supervisor before starting the ledger in the attached screen.

```sh
. .venv/bin/activate
python3 server.py
```

Press **Ctrl+A, then D** to detach.

## Logging

This uses the UnderQuant logger from `underquant_agent/agent_controller/logger_utils.py`.
The repository and service are `rx-ledger`, and the runtime is `server`.
Set `SCRIPT_OWNER` to the lower-case person or team responsible for the deployment.
Local runs use the UnderQuant human-readable console by default.

For the `honza` screen deployment on `traderplayground`, set these in `.env`:

```dotenv
LOG_MODE=jsonl
LOG_INSTANCE=playground
LOG_CONSOLE=true
```

Use a distinct `LOG_INSTANCE` for each concurrent ledger and a screen name such as
`rx_ledger_playground`. Alloy matches
`/var/log/trading/honza/rx-ledger/server/playground/<run_id>.<segment>.jsonl`.
The installers persist `SCRIPT_OWNER` from the shell, use the journal under systemd
with identifier `rx-ledger.server.<instance>`, and use JSONL for the cron fallback.

Events include the PID, run ID, and screen name when available. The backup worker
emits a backup success or heartbeat about once an hour. Routine HTTP requests stay
quiet. The `docs` table in `ledger.db` is the source of truth for ledger records.

## Install (company server, no sudo)

```bash
git clone git@github.com:<you>/rx-ledger.git ~/rx-ledger && cd ~/rx-ledger
SCRIPT_OWNER=your-owner RX_HOST=10.137.203.5 RX_ALLOWED_HOSTS=traderplayground ./install-user.sh
```

Then open `http://10.137.203.5:8787`. App files and data live in `~/.local/share/rx-ledger/`.
An empty database starts empty; to start from an export put it next to the installer as `seed.json`
first (it only ever loads into an empty database).

NAV and benchmark history (once per database; safe to repeat, values typed in the page win):

```bash
python3 tools/import-history.py ~/perf-history.json
```

## Postgres storage

By default the ledger keeps its records in `data/ledger.db`. Set `RX_DATABASE_URL` to keep them in
Postgres instead; the page, API and live updates work the same. The server creates its one table
(`docs`: collection, id, `jsonb` data, last update) on first start.

1. Create the database and a login for it (run as a Postgres admin):

   ```sql
   CREATE ROLE rx_ledger LOGIN PASSWORD '<choose one>';
   CREATE DATABASE rx_ledger OWNER rx_ledger;
   ```

2. On the ledger server, store the password in `~/.pgpass` (not in `.env` or the URL):

   ```sh
   echo '10.137.203.1:5432:rx_ledger:rx_ledger:<password>' >> ~/.pgpass && chmod 600 ~/.pgpass
   ```

3. Stop the ledger, then copy the existing records across:

   ```sh
   RX_DATABASE_URL=postgresql://rx_ledger@10.137.203.1:5432/rx_ledger \
     .venv/bin/python tools/load-postgres.py ~/.local/share/rx-ledger/data/ledger.db
   ```

4. Rerun the installer with the URL, which also installs the Postgres driver and restarts the ledger:
   `RX_DATABASE_URL=postgresql://rx_ledger@10.137.203.1:5432/rx_ledger SCRIPT_OWNER=<owner> ./install-user.sh`
   (later reinstalls keep the URL). For `install.sh` the password file is `/var/lib/rx-ledger/.pgpass`,
   owned by `rxledger`. For a screen launch, add the URL to `.env` and restart. The start-up log
   line `Ledger storage: postgres` confirms it. `ledger.db` is left untouched as a fallback:
   removing `RX_DATABASE_URL` switches back to it (edits made in Postgres meanwhile are not in it).

### Change history and point-in-time

**In the page:** pick a date under **View as of** in the header to see the whole ledger (positions,
loans, charts, NAV) as it was at the end of that day (your browser's time zone; today shows the state now). The view is read only and pauses live updates; **Back to live**
returns. Day counts such as "matures in 7d" are still measured from today.


On Postgres, a database trigger appends every insert, update and delete on `docs` to `docs_history`
(time, operation, record, the record after the change, and `source`: `rx-ledger` for the page,
`rx-ledger-load` for loads and restores). Re-saving a record without changes is not recorded.
History is never edited or deleted, so mistakes and their fixes are both kept. The first start adds one
`baseline` row per existing record, so history is complete from that moment on.

```sql
SELECT * FROM ledger_at('2026-11-30 18:00+01');          -- every record as it was then

SELECT d::date AS day, sum((data->>'value')::numeric) AS positions_value   -- end-of-day series
FROM generate_series('2026-11-13'::date, current_date, '1 day') d,
     LATERAL ledger_at(d + interval '1 day') WHERE coll = 'positions' GROUP BY 1 ORDER BY 1;
```

```sh
.venv/bin/python tools/ledger-at.py "2026-11-30 18:00"                  # summary at that moment
.venv/bin/python tools/ledger-at.py "2026-11-30 18:00" --out at.json    # restore: load-postgres.py at.json --replace
.venv/bin/python tools/ledger-at.py --changes positions/p01-bitfinex    # each version, with the fields that changed
.venv/bin/python tools/ledger-at.py --since "2026-11-25"                # every change since then
```

To restore a snapshot: stop the ledger, then `tools/load-postgres.py --snapshot YYYY-MM-DD --replace`
(`--list-snapshots` shows what is stored), or from the file copy:
`tools/load-postgres.py data/backups/ledger-YYYY-MM-DD.json --replace`.

## Update

```bash
cd ~/rx-ledger && git pull
cp index.html ~/.local/share/rx-ledger/index.html  # page only, takes effect on reload
```

For an installed copy, rerun the same installer with its existing configuration
when Python files or dependencies change. For a screen launch from the clone,
update the virtual environment from `requirements.txt` and restart the server.

## Change the page

Edit `page/ledger.html`, run `python3 build.py`, commit both `page/` and `index.html`.
To try it locally against a throwaway database:

```bash
SCRIPT_OWNER=your-owner RX_HOST=127.0.0.1 RX_DATA_DIR=/tmp/rx python3 server.py
```

## Day to day

| Task | Command |
|---|---|
| Is it running? | `pgrep -af '[s]erver.py'` |
| Logs | Read the journal for a service or the instance’s JSONL files for screen and cron |
| Restart | `pkill -f '.local/share/rx-ledger/[s]erver.py'` (cron starts it within a minute) |
| Copy of the database | `cp ~/.local/share/rx-ledger/data/ledger.db ~/ledger-$(date +%F).db` |
| Restore a backup | stop it as above, then `cp data/backups/ledger-YYYY-MM-DD.db data/ledger.db && rm -f data/ledger.db-wal data/ledger.db-shm` (in `~/.local/share/rx-ledger`); cron restarts it |

Kept per browser only (not on the server): scenarios, loop calculators, whether the time series is open.

## API

`GET /api/data` · `PUT|PATCH|DELETE /api/doc/<positions|loans|plans|settings>/<id>` · `GET /api/events` (SSE) ·
`POST /api/snapshot` · `GET /api/snapshots` · `GET /api/data?at=<ISO time>` (ledger at that moment, Postgres) · `GET /api/history`

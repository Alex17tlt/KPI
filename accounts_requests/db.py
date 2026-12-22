import sqlite3
from pathlib import Path

DB_PATH = Path("accounts_requests/accounts_requests.db")

def get_conn() -> sqlite3.Connection:

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # access columns by name: row["text"]
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn

def init_db() -> None:
    with get_conn() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS requests (
              channel_id     TEXT NOT NULL,
              ts             TEXT NOT NULL,
              requester_id   TEXT NOT NULL,
              handler_id     TEXT,
              text           TEXT,
              created_at     REAL NOT NULL,
              resolved_at    REAL,
              PRIMARY KEY (channel_id, ts)
            );
            
            CREATE INDEX IF NOT EXISTS idx_requests_channel_time
              ON requests (channel_id, created_at);
            CREATE INDEX IF NOT EXISTS idx_requests_handler_time
              ON requests (handler_id, created_at);
        """)


def save_request(channel_id: str, ts: str, requester_id: str, text: str) -> bool:
    """Returns True if inserted, False if it already existed."""
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO requests (channel_id, ts, requester_id, text, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (channel_id, ts, requester_id, text, float(ts)),
        )
        return cur.rowcount == 1


def get_request(channel_id: str, ts: str) -> dict | None:
    """Return the saved request for this channel message, or None."""
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT channel_id, ts, requester_id, handler_id, text, created_at, resolved_at
            FROM requests
            WHERE channel_id = ? AND ts = ?
            """,
            (channel_id, ts),
        ).fetchone()
        return dict(row) if row else None
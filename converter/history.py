import sqlite3
from datetime import datetime
from pathlib import Path

def init_db(output_dir: Path) -> sqlite3.Connection:
    db_path = output_dir / "conversion_history.db"
    conn = sqlite3.connect(db_path, check_same_thread=False)
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS conversion_history (
            filepath TEXT PRIMARY KEY,
            file_hash TEXT,
            last_modified REAL,
            status TEXT,
            last_attempt TEXT,
            error_msg TEXT
        )
    ''')
    conn.commit()
    return conn

def get_history_record(conn: sqlite3.Connection, filepath: Path) -> dict:
    if not conn:
        return None
    cursor = conn.cursor()
    cursor.execute('SELECT file_hash, last_modified, status FROM conversion_history WHERE filepath = ?', (str(filepath.resolve()),))
    row = cursor.fetchone()
    if row:
        return {'file_hash': row[0], 'last_modified': row[1], 'status': row[2]}
    return None

def upsert_history_record(conn: sqlite3.Connection, filepath: Path, file_hash: str, last_modified: float, status: str, error_msg: str):
    if not conn:
        return
    cursor = conn.cursor()
    now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    cursor.execute('''
        INSERT INTO conversion_history (filepath, file_hash, last_modified, status, last_attempt, error_msg)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(filepath) DO UPDATE SET
            file_hash=excluded.file_hash,
            last_modified=excluded.last_modified,
            status=excluded.status,
            last_attempt=excluded.last_attempt,
            error_msg=excluded.error_msg
    ''', (str(filepath.resolve()), file_hash, last_modified, status, now_str, error_msg))
    conn.commit()

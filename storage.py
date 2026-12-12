import os
import sqlite3
from contextlib import contextmanager


@contextmanager
def local_lock(directory):
    """Один процесс на каталог состояния. ОС освобождает блокировку при выходе."""
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "bot.lock").open("a+b") as lock:
        if lock.seek(0, 2) == 0:
            lock.write(b"0")
            lock.flush()
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("Эта папка уже используется другим экземпляром") from exc
        yield


def open_db(directory):
    db = sqlite3.connect(directory / "chikins.db")
    db.row_factory = sqlite3.Row
    db.executescript("""
        PRAGMA journal_mode=WAL;
        PRAGMA synchronous=FULL;
        CREATE TABLE IF NOT EXISTS checkpoints (
            height INTEGER PRIMARY KEY, hash TEXT NOT NULL, exits INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS exits (
            ordinal INTEGER PRIMARY KEY, token INTEGER NOT NULL, owner TEXT NOT NULL,
            beneficiary TEXT NOT NULL, ts INTEGER NOT NULL, height INTEGER NOT NULL,
            tx TEXT NOT NULL, guid TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS exits_by_time ON exits(ts);
        CREATE TABLE IF NOT EXISTS attempts (
            hash TEXT PRIMARY KEY, wallet TEXT NOT NULL, cause_guid TEXT NOT NULL,
            token INTEGER NOT NULL, nonce INTEGER NOT NULL, raw BLOB NOT NULL,
            beneficiary TEXT NOT NULL, max_cost TEXT NOT NULL,
            state TEXT NOT NULL, last_send REAL NOT NULL DEFAULT 0,
            included_block INTEGER, included_hash TEXT, UNIQUE(wallet, cause_guid));
    """)
    return db


def checkpoint(db):
    return db.execute("SELECT * FROM checkpoints ORDER BY height DESC LIMIT 1").fetchone()


def leader(db):
    return db.execute("SELECT * FROM exits ORDER BY ordinal DESC LIMIT 1").fetchone()


def rewind(db, height):
    with db:
        db.execute("DELETE FROM checkpoints WHERE height > ?", (height,))
        db.execute("DELETE FROM exits WHERE height > ?", (height,))
        db.execute("""UPDATE attempts SET state='pending', included_block=NULL, included_hash=NULL
                      WHERE included_block > ?""", (height,))


def activity(db, now):
    counts = []
    for minutes in (1, 5, 15):
        txs, eggs = db.execute("SELECT count(distinct tx), count(*) FROM exits WHERE ts > ? AND ts <= ?",
                               (now - minutes * 60, now)).fetchone()
        counts.append(f"{minutes}м: {txs} отправок/{eggs} яиц")
    return " | ".join(counts)

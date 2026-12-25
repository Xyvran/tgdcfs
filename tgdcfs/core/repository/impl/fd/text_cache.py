import logging
import os
import sqlite3
import threading
from typing import Optional

logger = logging.getLogger(__name__)


def cache_file_name(store_key: str) -> str:
    """A file name per primary store that is safe on every filesystem."""
    slug = "".join(c if c.isalnum() or c in "-_." else "-" for c in store_key)
    return f"fd-texts-{slug}.sqlite"


class FDTextCache:
    """The last text read of every file descriptor, kept on disk.

    A descriptor lives as a text message in the primary store; with
    ``github_repo`` metadata its mirror copies are not referenced
    anywhere, so when the primary does not answer (a flood wait right
    after a restart, a banned channel) a file cannot even be located in
    a mirror. The texts seen before are kept here, keyed by store and
    message id, and serve as the fallback that survives a restart.

    A text served from here may be older than the message: the cache is
    only read when the store cannot be asked. Failures of the cache itself
    are logged and otherwise ignored -- it never breaks a read.
    """

    def __init__(self, path: str):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self._path = path
        self._lock = threading.Lock()
        self._db: Optional[sqlite3.Connection] = None
        try:
            self._db = self._open()
        except sqlite3.DatabaseError as ex:
            # A file damaged by a crash is only a cache: start over.
            logger.warning(f"Descriptor cache {path} is unusable ({ex}); recreating it")
            self._remove_files()
            try:
                self._db = self._open()
            except sqlite3.Error as ex2:
                logger.error(f"Descriptor cache {path} disabled: {ex2}")

    def _open(self) -> sqlite3.Connection:
        db = sqlite3.connect(self._path, check_same_thread=False, isolation_level=None)
        try:
            os.chmod(self._path, 0o600)
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=NORMAL")
            db.execute(
                "CREATE TABLE IF NOT EXISTS fd_text ("
                " store TEXT NOT NULL,"
                " message_id INTEGER NOT NULL,"
                " text TEXT NOT NULL,"
                " PRIMARY KEY (store, message_id))"
            )
        except BaseException:
            db.close()
            raise
        return db

    def _remove_files(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(self._path + suffix)
            except FileNotFoundError:
                pass

    def get(self, store: str, message_id: int) -> Optional[str]:
        if self._db is None:
            return None
        try:
            with self._lock:
                row = self._db.execute(
                    "SELECT text FROM fd_text WHERE store = ? AND message_id = ?",
                    (store, message_id),
                ).fetchone()
        except sqlite3.Error as ex:
            logger.warning(f"Reading the descriptor cache failed: {ex}")
            return None
        return row[0] if row else None

    def put(self, store: str, message_id: int, text: str) -> None:
        """Remember ``text``; an unchanged text costs no write."""
        if self._db is None or not text:
            return
        try:
            with self._lock:
                self._db.execute(
                    "INSERT INTO fd_text (store, message_id, text) VALUES (?, ?, ?)"
                    " ON CONFLICT (store, message_id) DO UPDATE"
                    " SET text = excluded.text WHERE text != excluded.text",
                    (store, message_id, text),
                )
        except sqlite3.Error as ex:
            logger.warning(f"Writing the descriptor cache failed: {ex}")

    def close(self) -> None:
        if self._db is not None:
            with self._lock:
                self._db.close()
            self._db = None

"""The numbered frames a distributed agent still owes its server, kept on disk.

Every numbered frame (``pos``) is retained until a ``JOURNAL_ACK`` covers it, and it
must survive a restart of the process: the next process sends the earlier sessions'
unacked frames first, in ``(session created, pos)`` order, after its ``INIT`` (see
rekuest's ``docs/design/journal.md``).

A small SQLite file (stdlib ``sqlite3``) with the same two tables the Rust agent keeps:

- ``journal (agent, session_id, pos, frame)``: the retained frames, as sent;
- ``journal_sync (agent, session_id, created_at, acked_pos)``: per session, when it
  was created and how far the server acknowledged it (only ever raised).

Rows are scoped by ``agent`` (the agent's name), so apps sharing a working directory
never send each other's frames. An acked frame is deleted at once.

A session also records the spec version that wrote it. Frames of another spec major are
not sent (the server would refuse them on every start); :meth:`RetainedFrames.move_aside`
dumps them to a ``.sql`` file beside the journal and drops them.
"""

import logging
import os
import re
import sqlite3
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

#: Where the file is, if set; else :data:`DEFAULT_JOURNAL_PATH` in the working directory.
JOURNAL_PATH_ENV = "REKUEST_JOURNAL_PATH"
DEFAULT_JOURNAL_PATH = os.path.join(".arkitekt", "rekuest_journal.db")


def default_journal_path() -> str:
    """``$REKUEST_JOURNAL_PATH``, else ``.arkitekt/rekuest_journal.db``."""
    return os.environ.get(JOURNAL_PATH_ENV) or DEFAULT_JOURNAL_PATH


def spec_major(version: str | None) -> str | None:
    """``"14.2.0"`` -> ``"14"``; a minor never changes the wire."""
    return None if version is None else re.split(r"[.+]", version, maxsplit=1)[0]


@dataclass(frozen=True)
class StoredFrame:
    """One retained frame, as it was sent."""

    session_id: str
    created_at: float
    pos: int
    frame: str


class RetainedFrames:
    """The retained frames of one agent, in a SQLite file (``None``: in memory only)."""

    def __init__(
        self, path: str | None, agent: str, spec_version: str | None = None
    ) -> None:
        self.path = path
        self.agent = agent
        #: The spec version this process writes; None compares nothing (every session is sent).
        self.spec_version = spec_version
        self._lock = threading.Lock()
        if path is not None and path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path or ":memory:", check_same_thread=False)
        with self._lock, self._db:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=NORMAL")
            self._db.execute(
                """
                CREATE TABLE IF NOT EXISTS journal (
                    agent TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    pos INTEGER NOT NULL,
                    frame TEXT NOT NULL,
                    PRIMARY KEY (agent, session_id, pos)
                )
                """
            )
            self._db.execute(
                """
                CREATE TABLE IF NOT EXISTS journal_sync (
                    agent TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    acked_pos INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (agent, session_id)
                )
                """
            )
            # A file from before sessions said which spec wrote them: its sessions say none.
            columns = {
                row[1] for row in self._db.execute("PRAGMA table_info(journal_sync)")
            }
            if "spec_version" not in columns:
                self._db.execute(
                    "ALTER TABLE journal_sync ADD COLUMN spec_version TEXT"
                )

    def __repr__(self) -> str:
        return f"RetainedFrames(path={self.path!r}, agent={self.agent!r})"

    def open_session(self, session_id: str, created_at: float | None = None) -> float:
        """Know a session (its creation time orders the backlog); returns that time."""
        with self._lock, self._db:
            self._db.execute(
                "INSERT OR IGNORE INTO journal_sync (agent, session_id, created_at, spec_version) VALUES (?, ?, ?, ?)",
                (
                    self.agent,
                    session_id,
                    time.time() if created_at is None else created_at,
                    self.spec_version,
                ),
            )
            row = self._db.execute(
                "SELECT created_at FROM journal_sync WHERE agent = ? AND session_id = ?",
                (self.agent, session_id),
            ).fetchone()
        return float(row[0])

    def add(self, session_id: str, pos: int, frame: str) -> None:
        """Retain a frame (a re-sent one replaces itself)."""
        with self._lock, self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO journal (agent, session_id, pos, frame) VALUES (?, ?, ?, ?)",
                (self.agent, session_id, pos, frame),
            )

    def ack(self, session_id: str, pos: int) -> None:
        """Everything of ``session_id`` up to ``pos`` is acknowledged: drop it."""
        with self._lock, self._db:
            self._db.execute(
                "DELETE FROM journal WHERE agent = ? AND session_id = ? AND pos <= ?",
                (self.agent, session_id, pos),
            )
            self._db.execute(
                "UPDATE journal_sync SET acked_pos = MAX(acked_pos, ?) WHERE agent = ? AND session_id = ?",
                (pos, self.agent, session_id),
            )

    def prune(self, keep: str | None = None) -> None:
        """Forget sessions with nothing left to send (but ``keep``)."""
        with self._lock, self._db:
            self._db.execute(
                """
                DELETE FROM journal_sync
                WHERE agent = ? AND session_id != ? AND NOT EXISTS (
                    SELECT 1 FROM journal
                    WHERE journal.agent = journal_sync.agent
                    AND journal.session_id = journal_sync.session_id
                )
                """,
                (self.agent, keep or ""),
            )

    def _foreign(self) -> dict[str, str | None]:
        """Sessions with frames written by another spec major, and the version that wrote them."""
        if self.spec_version is None:
            return {}
        rows = self._db.execute(
            """
            SELECT DISTINCT j.session_id, s.spec_version FROM journal j
            LEFT JOIN journal_sync s
            ON s.agent = j.agent AND s.session_id = j.session_id
            WHERE j.agent = ?
            """,
            (self.agent,),
        ).fetchall()
        mine = spec_major(self.spec_version)
        return {sid: version for sid, version in rows if spec_major(version) != mine}

    def move_aside(self) -> tuple[int, Path | None]:
        """Dump frames of another spec major to a ``.sql`` file beside the journal, then
        drop them. Returns how many and the file."""
        with self._lock:
            foreign = self._foreign()
            if not foreign:
                return 0, None
            marks = ",".join("?" * len(foreign))
            scope = (self.agent, *foreign)
            sync = self._db.execute(
                f"SELECT quote(agent), quote(session_id), quote(created_at), quote(acked_pos), "
                f"quote(spec_version) FROM journal_sync WHERE agent = ? AND session_id IN ({marks})",
                scope,
            ).fetchall()
            frames = self._db.execute(
                f"SELECT quote(agent), quote(session_id), quote(pos), quote(frame) FROM journal "
                f"WHERE agent = ? AND session_id IN ({marks}) ORDER BY session_id, pos",
                scope,
            ).fetchall()
            target = None
            if self.path is not None and self.path != ":memory:":
                written = ", ".join(sorted({str(v) for v in foreign.values()}))
                folder = Path(self.path).parent / "journal-set-aside"
                folder.mkdir(parents=True, exist_ok=True)
                name = re.sub(r"[^\w.-]", "_", self.agent) or "agent"
                target = folder / f"{name}-{time.strftime('%Y%m%d-%H%M%S')}.sql"
                lines = [
                    (
                        f"-- {len(frames)} unsent frames of agent {self.agent!r}, written by "
                        f"spec {written}; spec {self.spec_version} does not send them. "
                        "Safe to delete."
                    ),
                    f"-- Restore: sqlite3 {self.path} < {target}",
                    *(
                        f"INSERT OR IGNORE INTO journal_sync (agent, session_id, created_at, "
                        f"acked_pos, spec_version) VALUES ({', '.join(row)});"
                        for row in sync
                    ),
                    *(
                        f"INSERT OR IGNORE INTO journal (agent, session_id, pos, frame) "
                        f"VALUES ({', '.join(row)});"
                        for row in frames
                    ),
                ]
                # Written before the delete: a failed write keeps the frames.
                target.write_text("\n".join(lines) + "\n")
            with self._db:
                self._db.execute(
                    f"DELETE FROM journal WHERE agent = ? AND session_id IN ({marks})",
                    scope,
                )
                self._db.execute(
                    f"DELETE FROM journal_sync WHERE agent = ? AND session_id IN ({marks})",
                    scope,
                )
        return len(frames), target

    def load(self) -> Iterator[StoredFrame]:
        """Every retained frame of this process's spec major, in ``(session created, pos)``
        order."""
        with self._lock:
            foreign = self._foreign()
            rows = self._db.execute(
                """
                SELECT j.session_id, COALESCE(s.created_at, 0), j.pos, j.frame
                FROM journal j
                LEFT JOIN journal_sync s
                ON s.agent = j.agent AND s.session_id = j.session_id
                WHERE j.agent = ? AND j.pos > COALESCE(s.acked_pos, 0)
                ORDER BY COALESCE(s.created_at, 0), j.session_id, j.pos
                """,
                (self.agent,),
            ).fetchall()
        for session_id, created_at, pos, frame in rows:
            if session_id not in foreign:
                yield StoredFrame(session_id, float(created_at), int(pos), frame)

    def close(self) -> None:
        with self._lock:
            self._db.close()


__all__ = [
    "DEFAULT_JOURNAL_PATH",
    "JOURNAL_PATH_ENV",
    "RetainedFrames",
    "StoredFrame",
    "default_journal_path",
    "spec_major",
]

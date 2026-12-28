"""SQLite persistence for sessions, messages, actions, screenshots and user memory."""

from __future__ import annotations

import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from PIL import Image

SCREENSHOT_WIDTH = 960
SCREENSHOT_QUALITY = 70
MAX_SCREENSHOT_AGE_DAYS = 7
MAX_SCREENSHOT_TOTAL_BYTES = 1024 * 1024 * 1024  # 1 GB

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'running',
    steps INTEGER NOT NULL DEFAULT 0,
    user_text TEXT NOT NULL DEFAULT '',
    assistant_text TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id);
CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    command TEXT NOT NULL,
    status TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_actions_session ON actions(session_id);
CREATE TABLE IF NOT EXISTS screenshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    path TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_screenshots_session ON screenshots(session_id);
CREATE TABLE IF NOT EXISTS memory (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    text TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'fact',
    source TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);
"""


def now_ms() -> int:
    return int(time.time() * 1000)


def _make_title(text: str) -> str:
    clean = " ".join(str(text or "").split()).strip()
    if not clean:
        return "未命名会话"
    return clean[:60]


class HistoryStore:
    """All persistence for one data directory. Thread-safe via a single connection + RLock."""

    def __init__(self, data_dir: str | Path) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "reskydive.db"
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=10.0)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            try:
                self._db.execute("PRAGMA journal_mode=WAL")
                self._db.execute("PRAGMA synchronous=NORMAL")
            except sqlite3.Error:
                pass
            self._db.executescript(_SCHEMA)
            # Any 'running' session left from a previous process was interrupted.
            self._db.execute("UPDATE sessions SET status='stopped', updated_at=? WHERE status='running'", (now_ms(),))
            self._db.commit()

    def close(self) -> None:
        with self._lock:
            try:
                self._db.close()
            except sqlite3.Error:
                pass

    # -- sessions ----------------------------------------------------------

    def create_session(self, user_text: str, session_id: str | None = None) -> str:
        sid = session_id or f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        ts = now_ms()
        with self._lock:
            self._db.execute(
                "INSERT INTO sessions(id,title,created_at,updated_at,status,steps,user_text,assistant_text) VALUES(?,?,?,?,?,?,?,?)",
                (sid, _make_title(user_text), ts, ts, "running", 0, str(user_text or ""), ""),
            )
            self._db.commit()
        try:
            self.session_dir(sid).mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        return sid

    def session_dir(self, session_id: str) -> Path:
        return self.data_dir / "sessions" / session_id

    def finish_session(self, session_id: str, status: str) -> None:
        if status not in ("done", "stopped", "failed", "running"):
            status = "done"
        with self._lock:
            self._db.execute(
                "UPDATE sessions SET status=?, updated_at=? WHERE id=? AND status='running'",
                (status, now_ms(), session_id),
            )
            self._db.commit()

    def add_message(self, session_id: str, role: str, text: str) -> None:
        ts = now_ms()
        with self._lock:
            self._db.execute(
                "INSERT INTO messages(session_id,role,text,created_at) VALUES(?,?,?,?)",
                (session_id, role, str(text or ""), ts),
            )
            if role == "user":
                self._db.execute(
                    "UPDATE sessions SET user_text=?, updated_at=? WHERE id=?",
                    (str(text or ""), ts, session_id),
                )
            elif role == "assistant":
                self._db.execute(
                    "UPDATE sessions SET assistant_text=?, updated_at=? WHERE id=?",
                    (str(text or ""), ts, session_id),
                )
            else:
                self._db.execute("UPDATE sessions SET updated_at=? WHERE id=?", (ts, session_id))
            self._db.commit()

    def add_action(self, session_id: str, command: str, status: str, detail: str = "") -> None:
        ts = now_ms()
        with self._lock:
            self._db.execute(
                "INSERT INTO actions(session_id,command,status,detail,created_at) VALUES(?,?,?,?,?)",
                (session_id, str(command or ""), str(status or ""), str(detail or ""), ts),
            )
            self._db.execute(
                "UPDATE sessions SET steps=steps+1, updated_at=? WHERE id=?",
                (ts, session_id),
            )
            self._db.commit()

    def add_screenshot(self, session_id: str, seq: int, image: Image.Image, ts: int | None = None) -> str | None:
        """Save one screenshot (960px wide JPEG q70) and record it. Returns relative path."""
        try:
            img = image
            if img.mode != "RGB":
                img = img.convert("RGB")
            if img.width != SCREENSHOT_WIDTH:
                new_h = max(1, int(round(img.height * SCREENSHOT_WIDTH / float(img.width))))
                img = img.resize((SCREENSHOT_WIDTH, new_h), Image.Resampling.BILINEAR)
            day = time.strftime("%Y%m%d")
            rel = f"screenshots/{day}/{session_id}/{int(seq):03d}.jpg"
            abs_path = self.data_dir / rel
            abs_path.parent.mkdir(parents=True, exist_ok=True)
            img.save(abs_path, format="JPEG", quality=SCREENSHOT_QUALITY)
            if ts is None:
                ts = now_ms()
            with self._lock:
                self._db.execute(
                    "INSERT INTO screenshots(session_id,seq,path,created_at) VALUES(?,?,?,?)",
                    (session_id, int(seq), rel, int(ts)),
                )
                self._db.commit()
            return rel
        except Exception:
            return None

    # -- history queries ---------------------------------------------------

    def _session_dict(self, row: sqlite3.Row, full: bool = False) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": row["id"],
            "title": row["title"],
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
            "status": row["status"],
            "steps": row["steps"],
            "userText": row["user_text"],
            "assistantText": row["assistant_text"],
        }
        if full:
            data["createdAt"] = int(row["created_at"])
        return data

    def list_history(self, limit: int = 30) -> list[dict[str, Any]]:
        limit = max(1, min(200, int(limit or 30)))
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM sessions WHERE status!='running' ORDER BY updated_at DESC, created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [self._session_dict(row) for row in rows]

    def get_detail(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM sessions WHERE id=?", (str(session_id),)).fetchone()
            if row is None:
                return None
            messages = self._db.execute(
                "SELECT role,text,created_at FROM messages WHERE session_id=? ORDER BY id ASC",
                (str(session_id),),
            ).fetchall()
            actions = self._db.execute(
                "SELECT command,status,detail,created_at FROM actions WHERE session_id=? ORDER BY id ASC",
                (str(session_id),),
            ).fetchall()
        return {
            "session": self._session_dict(row, full=True),
            "messages": [{"role": m["role"], "text": m["text"], "ts": m["created_at"]} for m in messages],
            "actions": [
                {"command": a["command"], "status": a["status"], "detail": a["detail"], "ts": a["created_at"]}
                for a in actions
            ],
        }

    def clear_history(self) -> None:
        with self._lock:
            self._db.execute("DELETE FROM actions")
            self._db.execute("DELETE FROM messages")
            self._db.execute("DELETE FROM screenshots")
            self._db.execute("DELETE FROM sessions")
            self._db.commit()
        for sub in ("screenshots", "sessions"):
            target = self.data_dir / sub
            if target.is_dir():
                import shutil

                try:
                    shutil.rmtree(target, ignore_errors=True)
                except OSError:
                    pass

    # -- memory ------------------------------------------------------------

    def add_memory(self, text: str, kind: str = "fact", source: str = "auto") -> int | None:
        clean = " ".join(str(text or "").split()).strip()
        if not clean:
            return None
        clean = clean[:500]
        kind = (kind or "fact")[:24]
        with self._lock:
            existing = self._db.execute("SELECT id FROM memory WHERE text=?", (clean,)).fetchone()
            if existing is not None:
                return None
            cur = self._db.execute(
                "INSERT INTO memory(text,kind,source,created_at) VALUES(?,?,?,?)",
                (clean, kind, str(source or "")[:32], now_ms()),
            )
            self._db.commit()
            return int(cur.lastrowid)

    def list_memory(self, limit: int = 100) -> list[dict[str, Any]]:
        limit = max(1, min(500, int(limit or 100)))
        with self._lock:
            rows = self._db.execute(
                "SELECT id,text,kind,source,created_at FROM memory ORDER BY created_at DESC, id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            {"id": r["id"], "text": r["text"], "kind": r["kind"], "createdAt": r["created_at"]}
            for r in rows
        ]

    def clear_memory(self) -> None:
        with self._lock:
            self._db.execute("DELETE FROM memory")
            self._db.commit()

    def delete_memory(self, memory_id: int) -> bool:
        try:
            mid = int(memory_id)
        except (TypeError, ValueError):
            return False
        with self._lock:
            cur = self._db.execute("DELETE FROM memory WHERE id=?", (mid,))
            self._db.commit()
            return cur.rowcount > 0

    def recent_memory(self, limit: int = 12) -> list[str]:
        with self._lock:
            rows = self._db.execute(
                "SELECT text FROM memory ORDER BY created_at DESC, id DESC LIMIT ?",
                (max(1, min(50, int(limit))),),
            ).fetchall()
        return [r["text"] for r in rows]

    def search_memory(self, keyword: str, limit: int = 8) -> list[dict[str, Any]]:
        kw = str(keyword or "").strip()
        limit = max(1, min(50, int(limit or 8)))
        with self._lock:
            if not kw:
                rows = self._db.execute(
                    "SELECT id,text,kind,created_at FROM memory ORDER BY created_at DESC, id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                like = f"%{_escape_like(kw)}%"
                rows = self._db.execute(
                    "SELECT id,text,kind,created_at FROM memory WHERE text LIKE ? ESCAPE '\\' ORDER BY created_at DESC, id DESC LIMIT ?",
                    (like, limit),
                ).fetchall()
        return [{"id": r["id"], "text": r["text"], "kind": r["kind"], "createdAt": r["created_at"]} for r in rows]

    # -- planner tools -----------------------------------------------------

    def recall_history(self, keyword: str = "", limit: int = 8) -> str:
        """Keyword search over past sessions (messages, actions, titles). Returns text summary."""
        kw = str(keyword or "").strip()
        limit = max(1, min(20, int(limit or 8)))
        with self._lock:
            if not kw:
                rows = self._db.execute(
                    "SELECT * FROM sessions WHERE status!='running' ORDER BY updated_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                like = f"%{_escape_like(kw)}%"
                rows = self._db.execute(
                    """
                    SELECT DISTINCT s.* FROM sessions s
                    LEFT JOIN messages m ON m.session_id = s.id
                    LEFT JOIN actions a ON a.session_id = s.id
                    WHERE s.status != 'running' AND (
                        s.title LIKE ? ESCAPE '\\' OR s.user_text LIKE ? ESCAPE '\\' OR
                        s.assistant_text LIKE ? ESCAPE '\\' OR m.text LIKE ? ESCAPE '\\' OR
                        a.command LIKE ? ESCAPE '\\')
                    ORDER BY s.updated_at DESC LIMIT ?
                    """,
                    (like, like, like, like, like, limit),
                ).fetchall()
            if not rows:
                return f"没有找到与“{kw}”相关的历史会话。" if kw else "暂无历史会话。"
            blocks: list[str] = []
            for row in rows:
                sid = row["id"]
                lines = [
                    f"## {_fmt_ts(row['created_at'])} [{row['status']}] {row['title']} (id={sid})",
                    f"user: {_short(row['user_text'], 160)}",
                ]
                if row["assistant_text"]:
                    lines.append(f"assistant: {_short(row['assistant_text'], 160)}")
                acts = self._db.execute(
                    "SELECT command,status FROM actions WHERE session_id=? ORDER BY id ASC LIMIT 12", (sid,)
                ).fetchall()
                if acts:
                    lines.append("actions: " + "; ".join(f"{_short(a['command'], 80)} ({a['status']})" for a in acts))
                if kw:
                    msgs = self._db.execute(
                        "SELECT role,text FROM messages WHERE session_id=? AND text LIKE ? ESCAPE '\\' ORDER BY id ASC LIMIT 3",
                        (sid, f"%{_escape_like(kw)}%"),
                    ).fetchall()
                    for m in msgs:
                        lines.append(f"{m['role']}: {_short(m['text'], 160)}")
                blocks.append("\n".join(lines))
        text = "\n\n".join(blocks)
        return text[:4000]

    # -- screenshots cleanup ----------------------------------------------

    def cleanup_screenshots(
        self,
        max_age_days: int = MAX_SCREENSHOT_AGE_DAYS,
        max_total_bytes: int = MAX_SCREENSHOT_TOTAL_BYTES,
    ) -> dict[str, int]:
        root = self.data_dir / "screenshots"
        if not root.is_dir():
            return {"deleted": 0, "freedBytes": 0}
        now = time.time()
        cutoff = now - max_age_days * 86400
        files: list[tuple[float, int, Path]] = []
        try:
            for path in root.rglob("*.jpg"):
                try:
                    st = path.stat()
                except OSError:
                    continue
                files.append((st.st_mtime, st.st_size, path))
        except OSError:
            return {"deleted": 0, "freedBytes": 0}
        deleted = 0
        freed = 0
        to_delete: list[Path] = []
        remaining: list[tuple[float, int, Path]] = []
        for mtime, size, path in files:
            if mtime < cutoff:
                to_delete.append(path)
                freed += size
                deleted += 1
            else:
                remaining.append((mtime, size, path))
        total = sum(size for _, size, _ in remaining)
        if total > max_total_bytes:
            remaining.sort(key=lambda item: item[0])
            for mtime, size, path in remaining:
                if total <= max_total_bytes:
                    break
                to_delete.append(path)
                freed += size
                deleted += 1
                total -= size
        if to_delete:
            rels: list[str] = []
            for path in to_delete:
                try:
                    path.unlink()
                except OSError:
                    continue
                try:
                    rels.append(str(path.relative_to(self.data_dir)).replace("\\", "/"))
                except ValueError:
                    pass
            # prune empty directories bottom-up
            for directory in sorted({p.parent for p in to_delete}, key=lambda p: len(p.parts), reverse=True):
                cur = directory
                while cur != root and cur.is_dir():
                    try:
                        cur.rmdir()
                    except OSError:
                        break
                    cur = cur.parent
            if rels:
                with self._lock:
                    try:
                        self._db.executemany("DELETE FROM screenshots WHERE path=?", [(r,) for r in rels])
                        self._db.commit()
                    except sqlite3.Error:
                        pass
        return {"deleted": deleted, "freedBytes": freed}


# ---------------------------------------------------------------------------
# small text helpers
# ---------------------------------------------------------------------------


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _short(text: Any, limit: int) -> str:
    clean = " ".join(str(text or "").split())
    return clean if len(clean) <= limit else clean[: limit - 1] + "…"


def _fmt_ts(ts_ms: int) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(int(ts_ms) / 1000.0))
    except (ValueError, OSError):
        return "?"

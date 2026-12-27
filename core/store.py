"""SQLite 状态与听歌历史存储（基于 aiosqlite）。

负责：
- 听歌与分享记录持久化（按 song_key 去重，支持自定义去重天数窗口）
- 每日听歌/分享配额统计与原子更新
- 独立模式订阅会话列表与后台 `next_listen_at` 跨重载持久化
- 幂等记忆写入记账与每日上限核对
"""

from __future__ import annotations

import asyncio
import datetime
import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiosqlite


@dataclass(slots=True)
class SongCandidate:
    """归一化后的歌曲候选实体。"""

    source: str
    sid: str
    name: str
    artist: str
    album: str = ""
    sid2: str = ""
    duration_ms: int = 0
    discovery_channel: str = ""
    page_url: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def song_key(self) -> str:
        return f"{self.source}:{self.sid}"

    def canonical_url(self) -> str:
        if self.page_url:
            return self.page_url
        if self.source == "ncm" and self.sid:
            return f"https://music.163.com/song?id={self.sid}"
        if self.source == "qq" and self.sid:
            return f"https://y.qq.com/n/ryqq/songDetail/{self.sid}"
        if self.source == "kg" and self.sid:
            return f"https://www.kugou.com/song/#hash={self.sid}"
        return ""

    def to_compact_dict(self) -> dict[str, Any]:
        return {
            "song_key": self.song_key,
            "source": self.source,
            "sid": self.sid,
            "name": self.name,
            "artist": self.artist,
            "album": self.album,
            "url": self.canonical_url(),
            "channel": self.discovery_channel,
        }


class MusicCompanionStore:
    """异步 SQLite 持久化层。"""

    def __init__(
        self,
        db_path: Path | str,
        *,
        clock: Callable[[], float] | None = None,
        date_fn: Callable[[], str] | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self._clock = clock or time.time
        self._date_fn = date_fn or (lambda: datetime.date.today().isoformat())
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    async def initialize(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(str(self.db_path))
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA synchronous=NORMAL;")
        await self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS songs (
                song_key TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                sid TEXT NOT NULL,
                name TEXT NOT NULL,
                artist TEXT NOT NULL,
                album TEXT NOT NULL DEFAULT '',
                discovery_channel TEXT NOT NULL DEFAULT '',
                state TEXT NOT NULL DEFAULT 'listened',
                score REAL NOT NULL DEFAULT 0.0,
                taste_reason TEXT NOT NULL DEFAULT '',
                share_count INTEGER NOT NULL DEFAULT 0,
                listened_at REAL NOT NULL,
                shared_at REAL DEFAULT NULL,
                meta_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE INDEX IF NOT EXISTS idx_songs_listened_at ON songs(listened_at);
            CREATE INDEX IF NOT EXISTS idx_songs_shared_at ON songs(shared_at);

            CREATE TABLE IF NOT EXISTS daily_usage (
                day TEXT PRIMARY KEY,
                listens INTEGER NOT NULL DEFAULT 0,
                shares INTEGER NOT NULL DEFAULT 0,
                memory_writes INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS kv_state (
                k TEXT PRIMARY KEY,
                v TEXT NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS standalone_subscribers (
                umo TEXT PRIMARY KEY,
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS memory_writes (
                external_event_id TEXT PRIMARY KEY,
                day TEXT NOT NULL,
                backend TEXT NOT NULL,
                memory_id TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL
            );
            """
        )
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    def _require_conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("MusicCompanionStore 尚未初始化")
        return self._conn

    async def get_daily_usage(self, day: str | None = None) -> dict[str, int]:
        d = day or self._date_fn()
        conn = self._require_conn()
        async with conn.execute(
            "SELECT listens, shares, memory_writes FROM daily_usage WHERE day = ?",
            (d,),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return {"listens": 0, "shares": 0, "memory_writes": 0}
        return {
            "listens": int(row["listens"]),
            "shares": int(row["shares"]),
            "memory_writes": int(row["memory_writes"]),
        }

    async def is_song_recently_seen(
        self, song_key: str, *, dedup_window_days: int
    ) -> bool:
        """检查歌曲是否在去重窗口内已听过或推过。"""
        conn = self._require_conn()
        async with conn.execute(
            "SELECT listened_at, shared_at FROM songs WHERE song_key = ?",
            (song_key,),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return False
        last_ts = max(float(row["listened_at"] or 0.0), float(row["shared_at"] or 0.0))
        if dedup_window_days <= 0:
            # 仅当日去重
            last_day = datetime.date.fromtimestamp(last_ts).isoformat() if last_ts > 0 else ""
            return last_day == self._date_fn()
        cutoff = self._clock() - dedup_window_days * 86400.0
        return last_ts >= cutoff

    async def filter_fresh_candidates(
        self,
        candidates: list[SongCandidate],
        *,
        dedup_window_days: int,
    ) -> list[SongCandidate]:
        """过滤在去重窗口内已经处理过的曲目，并去重同批重复 key。"""
        out: list[SongCandidate] = []
        seen_batch: set[str] = set()
        for c in candidates:
            if not c.sid or c.song_key in seen_batch:
                continue
            seen_batch.add(c.song_key)
            if not await self.is_song_recently_seen(
                c.song_key, dedup_window_days=dedup_window_days
            ):
                out.append(c)
        return out

    async def mark_listened(
        self,
        song: SongCandidate,
        *,
        score: float,
        taste_reason: str = "",
        meta: dict[str, Any] | None = None,
    ) -> None:
        """记录歌曲已听过并增加今日听歌计数。"""
        now = self._clock()
        day = self._date_fn()
        conn = self._require_conn()
        async with self._lock:
            await conn.execute(
                """
                INSERT INTO songs (
                    song_key, source, sid, name, artist, album, discovery_channel,
                    state, score, taste_reason, share_count, listened_at, meta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'listened', ?, ?, 0, ?, ?)
                ON CONFLICT(song_key) DO UPDATE SET
                    name=excluded.name,
                    artist=excluded.artist,
                    album=excluded.album,
                    score=excluded.score,
                    taste_reason=excluded.taste_reason,
                    listened_at=excluded.listened_at,
                    meta_json=excluded.meta_json
                """,
                (
                    song.song_key,
                    song.source,
                    song.sid,
                    song.name,
                    song.artist,
                    song.album,
                    song.discovery_channel,
                    float(score),
                    taste_reason[:300],
                    now,
                    json.dumps(meta or {}, ensure_ascii=False),
                ),
            )
            await conn.execute(
                """
                INSERT INTO daily_usage (day, listens, shares, memory_writes)
                VALUES (?, 1, 0, 0)
                ON CONFLICT(day) DO UPDATE SET listens = listens + 1
                """,
                (day,),
            )
            await conn.commit()

    async def mark_shared(self, song_key: str) -> None:
        """仅在真实投递成功后标记为已分享并扣减今日分享额度。"""
        now = self._clock()
        day = self._date_fn()
        conn = self._require_conn()
        async with self._lock:
            await conn.execute(
                """
                UPDATE songs
                SET state = 'shared',
                    share_count = share_count + 1,
                    shared_at = ?
                WHERE song_key = ?
                """,
                (now, song_key),
            )
            await conn.execute(
                """
                INSERT INTO daily_usage (day, listens, shares, memory_writes)
                VALUES (?, 0, 1, 0)
                ON CONFLICT(day) DO UPDATE SET shares = shares + 1
                """,
                (day,),
            )
            await conn.commit()

    async def get_recent_taste_summary(self, *, limit: int = 12) -> list[dict[str, Any]]:
        """读取近期高分听歌/推歌记录，供选歌模型参考偏好。"""
        conn = self._require_conn()
        async with conn.execute(
            """
            SELECT song_key, name, artist, score, state, taste_reason
            FROM songs
            ORDER BY listened_at DESC
            LIMIT ?
            """,
            (max(1, limit),),
        ) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def has_memory_write(self, external_event_id: str) -> bool:
        conn = self._require_conn()
        async with conn.execute(
            "SELECT 1 FROM memory_writes WHERE external_event_id = ?",
            (external_event_id,),
        ) as cur:
            return (await cur.fetchone()) is not None

    async def record_memory_write(
        self, external_event_id: str, *, backend: str, memory_id: str = ""
    ) -> None:
        now = self._clock()
        day = self._date_fn()
        conn = self._require_conn()
        async with self._lock:
            await conn.execute(
                """
                INSERT OR IGNORE INTO memory_writes (
                    external_event_id, day, backend, memory_id, created_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (external_event_id, day, backend, memory_id, now),
            )
            await conn.execute(
                """
                INSERT INTO daily_usage (day, listens, shares, memory_writes)
                VALUES (?, 0, 0, 1)
                ON CONFLICT(day) DO UPDATE SET memory_writes = memory_writes + 1
                """,
                (day,),
            )
            await conn.commit()

    async def set_kv(self, key: str, value: Any) -> None:
        conn = self._require_conn()
        raw = json.dumps(value, ensure_ascii=False)
        async with self._lock:
            await conn.execute(
                """
                INSERT INTO kv_state (k, v, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(k) DO UPDATE SET v = excluded.v, updated_at = excluded.updated_at
                """,
                (key, raw, self._clock()),
            )
            await conn.commit()

    async def get_kv(self, key: str, default: Any = None) -> Any:
        conn = self._require_conn()
        async with conn.execute("SELECT v FROM kv_state WHERE k = ?", (key,)) as cur:
            row = await cur.fetchone()
        if row is None:
            return default
        try:
            return json.loads(row["v"])
        except Exception:
            return default

    async def add_subscriber(self, umo: str) -> bool:
        umo_clean = umo.strip()
        if not umo_clean:
            return False
        conn = self._require_conn()
        async with self._lock:
            cur = await conn.execute(
                "INSERT OR IGNORE INTO standalone_subscribers (umo, created_at) VALUES (?, ?)",
                (umo_clean, self._clock()),
            )
            await conn.commit()
            return cur.rowcount > 0

    async def remove_subscriber(self, umo: str) -> bool:
        conn = self._require_conn()
        async with self._lock:
            cur = await conn.execute(
                "DELETE FROM standalone_subscribers WHERE umo = ?",
                (umo.strip(),),
            )
            await conn.commit()
            return cur.rowcount > 0

    async def list_subscribers(self) -> list[str]:
        conn = self._require_conn()
        async with conn.execute(
            "SELECT umo FROM standalone_subscribers ORDER BY created_at ASC"
        ) as cur:
            rows = await cur.fetchall()
        return [str(r["umo"]) for r in rows]

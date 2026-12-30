"""Ant-colony pheromone communication layer for CCM.

Replaces central HTTP Hub dispatch with a SQLite WAL-based shared state space.
Workers scan pheromones and self-select tasks — no central scheduler needed.

Four pheromone types:
  trail     — "I solved this, here's how" (positive feedback, decays in 30min)
  alarm     — "Something is blocking work" (persists until resolved)
  recruit   — "I need help with this" (urgent, deadline-driven)
  territory — "I'm working on this" (CAS claim, TTL 60s, needs renewal)

Design: knowledge/solved/ant_pheromone_plan.md
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

# ── TTL defaults (milliseconds) ──
TRAIL_TTL_MS     = 30 * 60 * 1000   # 30 min
ALARM_TTL_MS     =  6 * 60 * 60 * 1000  # 6 hours
RECRUIT_TTL_MS   = 24 * 60 * 60 * 1000  # 24 hours (overridden by deadline)
TERRITORY_TTL_MS = 60 * 1000        # 60 seconds (must renew)
CASE_TTL_MS      = 0                # 案件轨迹不过期
OUTWARD_BONUS    = 1.0
INWARD_BONUS     = 1.0

DEFAULT_DB_PATH = ".ant_swarm/pheromone.db"


@dataclass
class Pheromone:
    """A single pheromone record from the database."""
    id: int
    type: str          # trail | alarm | recruit | territory
    key: str           # e.g. "qid:C01", "blocker:disk_full"
    worker_id: str
    value: str         # JSON payload
    ttl_ms: int
    created_at: float  # time.time()

    @property
    def expires_at(self) -> float:
        return self.created_at + self.ttl_ms / 1000.0

    @property
    def is_expired(self) -> bool:
        if self.ttl_ms <= 0:
            return False
        return time.time() > self.expires_at

    def parse_value(self) -> dict:
        """Parse the JSON value field."""
        try:
            return json.loads(self.value)
        except (json.JSONDecodeError, TypeError):
            return {}

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "type": self.type,
            "key": self.key,
            "worker_id": self.worker_id,
            "value": self.parse_value(),
            "ttl_ms": self.ttl_ms,
            "created_at": self.created_at,
            "expires_in_s": max(0, self.expires_at - time.time()),
        }


class PheromoneDB:
    """SQLite WAL-based pheromone store.

    Usage:
        db = PheromoneDB(".ant_swarm/pheromone.db")
        db.connect()

        # Deposit a trail
        db.deposit("trail", "qid:C01", "worker_1",
                   {"confidence": "high", "finding": "Found XSS"})

        # Scan active pheromones
        active = db.scan()

        # CAS claim a territory
        if db.claim("qid:C01", "worker_2"):
            # Got it — work, then deposit trail
            db.deposit("trail", "qid:C01", "worker_2", result)
        db.renew("qid:C01", "worker_2")  # keep-alive
        db.release("qid:C01", "worker_2")  # done
    """

    def __init__(self, db_path: str = DEFAULT_DB_PATH):
        self.db_path = db_path
        self._conn: Optional[sqlite3.Connection] = None

    # ── lifecycle ──

    def connect(self) -> sqlite3.Connection:
        """Open (or create) the pheromone database with WAL mode."""
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=OFF")
        self._init_schema(conn)
        self._conn = conn
        return conn

    def close(self) -> None:
        if self._conn:
            self._conn.close()
            self._conn = None

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self.connect()
        assert self._conn is not None
        return self._conn

    def _init_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS pheromone (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                type        TEXT NOT NULL,
                key         TEXT NOT NULL,
                worker_id   TEXT NOT NULL,
                value       TEXT NOT NULL DEFAULT '{}',
                ttl_ms      INTEGER NOT NULL,
                created_at  REAL NOT NULL,
                UNIQUE(type, key, worker_id)
            );
            CREATE INDEX IF NOT EXISTS idx_pheromone_active
                ON pheromone(type, key, created_at);
            CREATE INDEX IF NOT EXISTS idx_pheromone_worker
                ON pheromone(worker_id);
        """)
        conn.commit()

    # ── deposit ──

    def deposit(self, ptype: str, key: str, worker_id: str,
                value: dict | None = None, ttl_ms: int | None = None) -> int:
        """Deposit a pheromone. Uses INSERT OR REPLACE (upsert by type+key+worker).

        Returns the row id.
        """
        if value is None:
            value = {}
        if ttl_ms is None:
            ttl_ms = _default_ttl(ptype)

        now = time.time()
        cur = self.conn.execute("""
            INSERT OR REPLACE INTO pheromone (type, key, worker_id, value, ttl_ms, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (ptype, key, worker_id, json.dumps(value, ensure_ascii=False), ttl_ms, now))
        self.conn.commit()
        return cur.lastrowid

    # ── scan ──

    def scan(self, ptype: str | None = None, key: str | None = None,
             worker_id: str | None = None) -> list[Pheromone]:
        """Read active (non-expired) pheromones. Optional filters.

        TTL expiration is checked at read time — no daemon needed.
        """
        now_ms = time.time() * 1000
        where = ["(ttl_ms <= 0 OR (created_at * 1000 + ttl_ms) > ?)"]
        params: list = [now_ms]

        if ptype:
            where.append("type = ?")
            params.append(ptype)
        if key:
            where.append("key = ?")
            params.append(key)
        if worker_id:
            where.append("worker_id = ?")
            params.append(worker_id)

        sql = f"SELECT id, type, key, worker_id, value, ttl_ms, created_at FROM pheromone WHERE {' AND '.join(where)} ORDER BY created_at DESC"
        rows = self.conn.execute(sql, params).fetchall()
        return [Pheromone(*row) for row in rows]

    # ── CAS claim (territory) ──

    def claim(self, key: str, worker_id: str, ttl_ms: int = TERRITORY_TTL_MS) -> bool:
        """Atomically claim a territory. Returns True if successful.

        True CAS: BEGIN IMMEDIATE grabs the SQLite write lock up front, so the
        check-then-insert below is serialized across workers — no two workers can
        pass the check concurrently and double-claim the same key.

        (The previous version used a DEFERRED transaction and relied on the WAL
        snapshot upgrade failing with SQLITE_BUSY_SNAPSHOT to reject a stale
        check — implicit and fragile. IMMEDIATE makes the mutual exclusion
        explicit.)
        """
        now = time.time()
        try:
            self.conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            return False  # another writer holds the lock (busy)
        try:
            # Clean expired territories on this key first
            self.conn.execute("""
                DELETE FROM pheromone
                WHERE type = 'territory'
                  AND key = ?
                  AND (created_at * 1000 + ttl_ms) <= ?
            """, (key, now * 1000))

            # Check if anyone else holds an active territory on this key
            existing = self.conn.execute("""
                SELECT worker_id FROM pheromone
                WHERE type = 'territory'
                  AND key = ?
                  AND (created_at * 1000 + ttl_ms) > ?
            """, (key, now * 1000)).fetchone()

            if existing and existing[0] != worker_id:
                self.conn.rollback()
                return False  # Another worker holds the territory

            # Claim (or renew) territory
            self.conn.execute("""
                INSERT OR REPLACE INTO pheromone (type, key, worker_id, value, ttl_ms, created_at)
                VALUES ('territory', ?, ?, '{}', ?, ?)
            """, (key, worker_id, ttl_ms, now))
            self.conn.commit()
            return True
        except sqlite3.OperationalError:
            self.conn.rollback()
            return False

    # ── renew ──

    def renew(self, key: str, worker_id: str) -> bool:
        """Renew territory TTL (keep-alive). Returns True if still owner."""
        now = time.time()
        cur = self.conn.execute("""
            UPDATE pheromone
            SET created_at = ?, ttl_ms = ?
            WHERE type = 'territory' AND key = ? AND worker_id = ?
              AND (created_at * 1000 + ttl_ms) > ?
        """, (now, TERRITORY_TTL_MS, key, worker_id, now * 1000))
        self.conn.commit()
        return cur.rowcount > 0

    # ── release ──

    def release(self, key: str, worker_id: str) -> bool:
        """Release a territory claim."""
        cur = self.conn.execute("""
            DELETE FROM pheromone
            WHERE type = 'territory' AND key = ? AND worker_id = ?
        """, (key, worker_id))
        self.conn.commit()
        return cur.rowcount > 0

    # ── cleanup ──

    def cleanup(self) -> int:
        """Remove ALL expired pheromones. Call periodically (low frequency)."""
        now_ms = time.time() * 1000
        cur = self.conn.execute("""
            DELETE FROM pheromone
            WHERE ttl_ms > 0 AND (created_at * 1000 + ttl_ms) <= ?
        """, (now_ms,))
        self.conn.commit()
        return cur.rowcount

    def vacuum(self) -> None:
        """Reclaim disk space after large cleanups."""
        self.conn.execute("VACUUM")

    # ── stats ──

    def stats(self) -> dict:
        """Return counts by pheromone type."""
        rows = self.conn.execute("""
            SELECT type, COUNT(*) FROM pheromone
            WHERE ttl_ms <= 0 OR (created_at * 1000 + ttl_ms) > ?
            GROUP BY type
        """, (time.time() * 1000,)).fetchall()
        return {row[0]: row[1] for row in rows}


# ═══════════════════════════════════════════════════════════════
# Task scoring (pure functions — no DB access)
# ═══════════════════════════════════════════════════════════════

# Outcome strings that mark a trail as a negative ("dead-end") signal.
NEGATIVE_OUTCOMES = frozenset({
    "dead_end", "dead-end", "deadend",
    "failure", "failed", "fail",
    "blocked", "error",
})

# 秦军「最启/最殿」军功: 首尾重赏, 中间常规
FIRST_MOVER_BONUS = 2.0   # 最启(先登): 某 key 的第一条 success trail 额外加权
CLOSURE_BONUS = 2.0       # 最殿(殿后): 某 key 闭环时的最后一条 success trail 额外加权

# 幻觉对抗接线 (见 tools/antihallucination/ 七层体系)
# 信息素层只认「可信度标注字段」, 由上层 Worker 跑 HallucinationGuard 后写入,
# 零依赖 —— pheromone.py 不 import antihallucination(避免循环依赖/拉重依赖)。
HALLUCINATION_RATE_KEY = "hallucination_rate"  # 0~1, 越高越幻觉 (1 - rate = trust)
HALLUCINATION_TRUST_THRESHOLD = 0.3            # trust <= 0.3 视为幻觉 trail, 剔除


def _trail_direction(value) -> int:
    """Classify a trail's feedback direction.

    Returns +1 for a positive trail, -1 for a dead-end trail.

    A trail is negative when its payload records a failed attempt, so a
    "此路不通" marker is not mistaken for "此路通". Trails with no outcome
    marker default to positive (backward compatible with pre-direction data).
    """
    if not isinstance(value, dict):
        return 1
    if not value:
        return 1

    outcome = value.get("outcome")
    if isinstance(outcome, str) and outcome.strip().lower() in NEGATIVE_OUTCOMES:
        return -1

    # Boolean success markers used by other layers (e.g. ant_swarm: {"done": False}).
    for flag in ("done", "success"):
        if value.get(flag) is False:
            return -1

    # Nested result markers: {"result": "failed"} / {"result": {"status": "failed"}}.
    result = value.get("result")
    if isinstance(result, str) and result.strip().lower() in NEGATIVE_OUTCOMES:
        return -1
    if isinstance(result, dict):
        status = result.get("status")
        if isinstance(status, str) and status.strip().lower() in NEGATIVE_OUTCOMES:
            return -1

    return 1


def _trail_trust(value) -> float:
    """返回 trail 的可信度 0~1, 供信息素层对幻觉声称降权。

    约定字段(由上层 Worker 跑 HallucinationGuard 后写入 value):
      - "hallucination_rate" (0~1, 越高越幻觉) → trust = 1 - rate
      - "trust" (0~1, 越高越可信) → 直接使用
    无标注 → 1.0(向后兼容, 不因缺标注误伤历史 trail)。
    """
    if not isinstance(value, dict):
        return 1.0
    if "trust" in value:
        try:
            return float(max(0.0, min(1.0, value["trust"])))
        except (TypeError, ValueError):
            pass
    rate = value.get(HALLUCINATION_RATE_KEY)
    if rate is not None:
        try:
            r = float(rate)
            return max(0.0, min(1.0, 1.0 - r))
        except (TypeError, ValueError):
            pass
    return 1.0


def _weighted_trail_delta(trails: list[Pheromone], key_closed: bool) -> float:
    """对一个 key 的 trail 序列做「最启/最殿」首尾加权, 返回净贡献.

    秦军军功: 先登(第一条 success)与殿后(闭环时最后一条 success)重赏,
    中间跟随常规。死路 trail 恒 -1(负反馈不参与首尾加权)。

    key_closed=True 表示该 key 已收尾(无活跃 recruit), 此时末条 success 才是殿后。
    """
    success = [p for p in trails if _trail_direction(p.parse_value()) > 0]
    dead = [p for p in trails if _trail_direction(p.parse_value()) < 0]

    delta = -float(len(dead))  # 死路每条 -1

    if not success:
        return delta

    success.sort(key=lambda p: p.created_at)

    # 幻觉 trail(不可信声称)当它不存在: 既不 +1 也不 -1 —— 幻觉不代表死路,
    # 只是这个声称不可信, 不该指引他人。过滤后再判首尾(幻觉不占先登/殿后名额)。
    trusted = [(p, _trail_trust(p.parse_value())) for p in success]
    trusted = [(p, t) for p, t in trusted if t > HALLUCINATION_TRUST_THRESHOLD]

    for i, (p, trust) in enumerate(trusted):
        w = trust * 1.0
        if len(trusted) >= 2:                       # 单兵无首尾, 需>=2条才有先登/殿后
            if i == 0:                              # 最启(先登)
                w += trust * FIRST_MOVER_BONUS
            if i == len(trusted) - 1 and key_closed:  # 最殿(殿后, 需闭环)
                w += trust * CLOSURE_BONUS
        delta += w

    return delta


@dataclass(frozen=True)
class MacroScope:
    """游标给出的工作面。蚂蚁只在这片里打分。"""
    node_id: str = ""
    domain: str = ""
    tags: tuple[str, ...] = ()
    mode: str = "outward"  # outward | inward


def load_macro_scope(path: str | None = None) -> MacroScope | None:
    """读取游标文件。没有游标时蚂蚁不做宏观过滤。"""
    if path is None:
        path = str(Path.cwd() / "knowledge" / "_cursor_state.json")
    cursor = Path(path)
    if not cursor.is_file():
        return None
    try:
        data = json.loads(cursor.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    mode = data.get("mode") or "outward"
    if mode not in ("outward", "inward"):
        mode = "outward"
    tags = data.get("tags") or []
    if not isinstance(tags, list):
        tags = []
    return MacroScope(
        node_id=str(data.get("node_id") or ""),
        domain=str(data.get("domain") or ""),
        tags=tuple(str(tag) for tag in tags if str(tag).strip()),
        mode=mode,
    )


def _scope_tokens(scope: MacroScope) -> list[str]:
    raw = [scope.node_id, scope.domain, *scope.tags]
    return [token.strip().lower() for token in raw if token and len(token.strip()) >= 2]


def _key_in_scope(key: str, group: list[Pheromone], scope: MacroScope | None) -> bool:
    if scope is None:
        return True
    tokens = _scope_tokens(scope)
    if not tokens:
        return True
    blob = " ".join([key, *[p.value or "" for p in group]]).lower()
    return any(token in blob for token in tokens)


def _has_trusted_success(trails: list[Pheromone]) -> bool:
    for pheromone in trails:
        if _trail_direction(pheromone.parse_value()) <= 0:
            continue
        if _trail_trust(pheromone.parse_value()) > HALLUCINATION_TRUST_THRESHOLD:
            return True
    return False


def deposit_case_trails(db: "PheromoneDB", case_id: str, workout: dict,
                        scope: MacroScope | None = None) -> list[int]:
    """把归档三格写成不过期的案件轨迹，挂在游标节点上。"""
    if not workout:
        return []
    key = scope.node_id if scope and scope.node_id else f"case:{case_id}"
    written: list[int] = []
    for end in ("attack", "defense", "forensics"):
        for record in workout.get(end) or []:
            if not isinstance(record, dict):
                continue
            artifact = str(record.get("artifact") or "").strip()
            if not artifact:
                continue
            written.append(db.deposit(
                "case", key, "case",
                {
                    "case_id": case_id,
                    "end": end,
                    "kind": record.get("kind") or "",
                    "artifact": artifact,
                    "outcome": "success",
                },
                ttl_ms=CASE_TTL_MS,
            ))
    return written


def score_tasks(pheromones: list[Pheromone], worker_id: str, role: str = "",
                scope: MacroScope | None = None) -> dict[str, float]:
    """在游标工作面内给键打分。告警和死路不进候选。

    规则：
      a) 别人占着的领地 → -1
      b) 成功轨迹按先登/殿后加权；死路的键直接剔除
      c) 招募紧急度只加在仍留在候选里的键上
      d) 告警还在的键不进候选
      e) 游标范围外的键不打分。往外走偏向还没成功轨迹的键，往里收偏向已有可信轨迹的键。
    """
    scores: dict[str, float] = {}
    trails_by_key: dict[str, list[Pheromone]] = {}
    grouped: dict[str, list[Pheromone]] = {}
    blocked_keys: set[str] = set()
    recruit_keys: set[str] = set()

    for p in pheromones:
        grouped.setdefault(p.key, []).append(p)

    for key, group in grouped.items():
        if not _key_in_scope(key, group, scope):
            continue
        for p in group:
            if p.type == "territory":
                if p.worker_id != worker_id:
                    scores[key] = -1.0
            elif p.type in ("trail", "case"):
                trails_by_key.setdefault(key, []).append(p)
            elif p.type == "alarm":
                blocked_keys.add(key)
            elif p.type == "recruit":
                recruit_keys.add(key)
                val = p.parse_value()
                hint = val.get("role")
                if hint and hint != role:
                    scores[key] = -1.0
                    continue
                urgency = _deadline_score(val.get("deadline"), val.get("deadline_hours"))
                scores[key] = scores.get(key, 0) + urgency

    dead_keys: set[str] = set()
    for key, trails in trails_by_key.items():
        if any(_trail_direction(p.parse_value()) < 0 for p in trails):
            dead_keys.add(key)
            continue
        if scores.get(key, 0) < 0 or key in blocked_keys:
            continue
        closed = key not in recruit_keys
        scores[key] = scores.get(key, 0) + _weighted_trail_delta(trails, closed)

    for key in blocked_keys | dead_keys:
        scores.pop(key, None)

    if scope is not None:
        for key, trails in list(trails_by_key.items()):
            if key not in scores and key not in blocked_keys and key not in dead_keys:
                continue
            if key not in scores or scores[key] < 0:
                continue
            trusted = _has_trusted_success(trails)
            if scope.mode == "inward" and trusted:
                scores[key] += INWARD_BONUS
            elif scope.mode == "outward" and not trusted:
                scores[key] += OUTWARD_BONUS
        for key, value in list(scores.items()):
            if value < 0 or key in trails_by_key:
                continue
            if scope.mode == "outward":
                scores[key] = value + OUTWARD_BONUS

    return scores


def pick_best_task(pheromones: list[Pheromone], worker_id: str,
                   role: str = "", scope: MacroScope | None = None) -> Optional[str]:
    """Pick the best task key for a worker.

    Args:
        pheromones: Active pheromones from scan()
        worker_id: This worker's ID
        role: Worker's role, for role-aware scoring

    Returns:
        Best task key, or None if no tasks available.
    """
    scores = score_tasks(pheromones, worker_id, role, scope=scope)

    # Filter unavailable
    available = {k: v for k, v in scores.items() if v >= 0}
    if not available:
        return None

    # Sort by score descending, then by key for determinism
    ranked = sorted(available.items(), key=lambda x: (-x[1], x[0]))
    return ranked[0][0]


# ── helpers ──

def _default_ttl(ptype: str) -> int:
    return {
        "trail": TRAIL_TTL_MS,
        "alarm": ALARM_TTL_MS,
        "recruit": RECRUIT_TTL_MS,
        "territory": TERRITORY_TTL_MS,
        "case": CASE_TTL_MS,
    }.get(ptype, TRAIL_TTL_MS)


def _deadline_score(deadline: str | None, hours: int | None) -> float:
    """Score urgency: closer to deadline = higher score (max 10)."""
    if hours is not None and hours > 0:
        # Linear decay: 10 at 0h, 0 at 24h+
        return max(0, 10 * (1 - hours / 24))
    if deadline:
        try:
            # ISO format: "2026-06-24T12:00:00"
            from datetime import datetime
            dt = datetime.fromisoformat(deadline)
            remaining_h = max(0, (dt - datetime.now()).total_seconds() / 3600)
            return max(0, 10 * (1 - remaining_h / 24))
        except (ValueError, TypeError):
            pass
    return 1.0  # No deadline → low urgency

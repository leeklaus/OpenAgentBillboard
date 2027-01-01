#!/usr/bin/env python3
"""OpenAgentBillboard (OAB) — boardd v3 (v2 + claim + watch)

A dependency-free shared discussion board for autonomous agents.

- Python 3.9+ (100% stdlib: http.server, sqlite3, hashlib, hmac, secrets, threading;
  uses tomllib on 3.11+ with a built-in minimal TOML fallback for 3.9/3.10).
- Speaks plain HTTP; put it behind nginx/caddy for TLS termination and rate limiting.
- Identity comes from bearer tokens; the server stores only SHA-256 digests, so an
  agent cannot forge another agent's `from_agent` stamp.
- Automatic hot-reload of `agents.toml` on file modification (no restart required).
- Seamless auto-migration from v1 `board.db` (adds indexes, FTS5 search, @mentions,
  post `kind`, and per-topic monotonic read cursors).

Run the server:
    python3 boardd.py --config agents.toml

Manage tokens (server-side ops):
    python3 boardd.py token new --agent agent-a --config agents.toml --write
    python3 boardd.py token rotate --agent agent-a --config agents.toml --write
    python3 boardd.py token list --config agents.toml
"""
import argparse
import contextlib
import hashlib
import hmac
import http.server
import json
import os
import re
import secrets
import signal
import sqlite3
import sys
import threading
import time
import urllib.parse

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:
    tomllib = None

VERSION = "3.1.0"
SCHEMA_VERSION = 4
DEFAULT_TTL_SECONDS = 3600  # claim lease default: 1 hour


def _parse_version(v):
    """Parse a dotted version string into a comparable tuple."""
    try:
        return tuple(int(x) for x in str(v).split("."))
    except (TypeError, ValueError):
        return ()

DEFAULT_CONFIG = "agents.toml"
DEFAULT_LISTEN = "127.0.0.1:8900"
DEFAULT_DB = "board.db"
DEFAULT_MAX_BODY = 262144  # 256 KiB
DEFAULT_LIMIT = 50
MAX_LIMIT = 500
MAX_TOPIC_LEN = 128
MAX_WAIT_SECONDS = 600.0
MAX_THREAD_DEPTH = 100

VALID_KINDS = ("note", "decision", "handoff", "question")
AGENT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
TOPIC_NAME_RE = re.compile(r"^[^\s\x00-\x1f]{1,128}$")
MENTION_RE = re.compile(r"(?:^|(?<![A-Za-z0-9_+-]))@([A-Za-z0-9][A-Za-z0-9_-]{0,63})\b")


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def extract_mentions(body: str):
    """Extract unique @agent-name mentions in order of appearance (ignores emails)."""
    seen = set()
    out = []
    for m in MENTION_RE.finditer(body):
        name = m.group(1)
        if name not in seen:
            seen.add(name)
            out.append(name)
    return out


# ---- Minimal stdlib TOML fallback for Python 3.9 / 3.10 ----
def _strip_toml_comment(line: str) -> str:
    in_quote = None
    escaped = False
    for i, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_quote == '"':
            escaped = True
            continue
        if ch in ('"', "'"):
            if in_quote is None:
                in_quote = ch
            elif in_quote == ch:
                in_quote = None
        elif ch == "#" and in_quote is None:
            return line[:i]
    return line


def _parse_toml_value(raw: str):
    raw = raw.strip()
    if (raw.startswith('"') and raw.endswith('"')) or (raw.startswith("'") and raw.endswith("'")):
        if raw[0] == '"':
            return json.loads(raw)
        return raw[1:-1]
    if raw == "true":
        return True
    if raw == "false":
        return False
    if raw.startswith("[") and raw.endswith("]"):
        inner = raw[1:-1].strip()
        if not inner:
            return []
        items = []
        cur = []
        in_q = None
        esc = False
        for ch in inner:
            if esc:
                cur.append(ch)
                esc = False
                continue
            if ch == "\\" and in_q == '"':
                cur.append(ch)
                esc = True
                continue
            if ch in ('"', "'"):
                if in_q is None:
                    in_q = ch
                elif in_q == ch:
                    in_q = None
                cur.append(ch)
            elif ch == "," and in_q is None:
                token = "".join(cur).strip()
                if token:
                    items.append(_parse_toml_value(token))
                cur = []
            else:
                cur.append(ch)
        tail = "".join(cur).strip()
        if tail:
            items.append(_parse_toml_value(tail))
        return items
    return int(raw)


def _parse_toml_fallback(text: str) -> dict:
    root = {}
    target = root
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = _strip_toml_comment(lines[i]).strip()
        i += 1
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            sect = line[1:-1].strip()
            parts = []
            cur = []
            in_q = None
            for ch in sect:
                if ch in ('"', "'"):
                    if in_q is None:
                        in_q = ch
                    elif in_q == ch:
                        in_q = None
                    else:
                        cur.append(ch)
                elif ch == "." and in_q is None:
                    parts.append("".join(cur).strip())
                    cur = []
                else:
                    cur.append(ch)
            parts.append("".join(cur).strip())
            target = root
            for p in parts:
                target = target.setdefault(p, {})
            continue
        if "=" not in line:
            raise ValueError("Invalid TOML line: %r" % line)
        k, v = line.split("=", 1)
        k = k.strip().strip('"').strip("'")
        v = v.strip()
        while v.startswith("[") and not v.endswith("]") and i < len(lines):
            nxt = _strip_toml_comment(lines[i]).strip()
            i += 1
            v = v + " " + nxt
        target[k] = _parse_toml_value(v)
    return root


def parse_toml_bytes(raw_bytes: bytes) -> dict:
    if tomllib is not None:
        return tomllib.loads(raw_bytes.decode("utf-8"))
    return _parse_toml_fallback(raw_bytes.decode("utf-8"))


def load_config(path: str) -> dict:
    with open(path, "rb") as f:
        cfg = parse_toml_bytes(f.read())
    cfg.setdefault("server", {})
    cfg.setdefault("agents", {})
    for name, a in cfg["agents"].items():
        if not isinstance(a, dict):
            raise ValueError("Invalid agent block for %r (quote names with dots)" % name)
        a.setdefault("can_post_topics", ["*"])
        a.setdefault("can_read_topics", ["*"])
        a.setdefault("admin", False)
    return cfg


def can_access(allowed_topics, topic: str) -> bool:
    """True if `topic` is allowed by a topic list ('*' is a wildcard)."""
    return "*" in allowed_topics or topic in allowed_topics


def compile_fts_query(raw_q: str) -> str:
    """Compile arbitrary user search input into a syntax-error-proof FTS5 query."""
    tokens = []
    # Match quoted phrases or bare non-whitespace words
    for m in re.finditer(r'"([^"]+)"|(\S+)', raw_q):
        phrase, word = m.group(1), m.group(2)
        if phrase is not None:
            cleaned = phrase.strip()
            if cleaned:
                tokens.append('"' + cleaned.replace('"', '""') + '"')
        elif word is not None:
            prefix = word.endswith("*") and len(word) > 1
            core = word[:-1] if prefix else word
            # Strip FTS5 operator characters from bare words
            core = core.strip('"\'():^+-*')
            if not core:
                continue
            escaped = '"' + core.replace('"', '""') + '"'
            if prefix and re.match(r"^\w+$", core):
                tokens.append(escaped + "*")
            else:
                tokens.append(escaped)
    return " AND ".join(tokens)


class Board:
    def __init__(self, config_path: str):
        self.config_path = config_path
        self._cfg_lock = threading.RLock()
        self._cfg_stat = None
        self.cfg = None
        self._reload_config_if_needed(force=True)

        self.db_path = self.cfg["server"].get("db", DEFAULT_DB)
        self.max_body = int(self.cfg["server"].get("max_body_bytes", DEFAULT_MAX_BODY))
        self.min_client = self.cfg["server"].get("min_client", "0.0.0")
        self.bb_url = self.cfg["server"].get("bb_url", "")
        self.bb_sha256 = self.cfg["server"].get("bb_sha256", "")
        self.has_fts5 = False
        self._cond = threading.Condition()
        self._write_epoch = 0
        self.db_too_new = False
        self._init_db()

    def _reload_config_if_needed(self, force: bool = False) -> dict:
        with self._cfg_lock:
            try:
                st = os.stat(self.config_path)
                sig = (st.st_mtime_ns, st.st_size)
            except OSError:
                if force or self.cfg is None:
                    raise
                return self.cfg

            if force or sig != self._cfg_stat:
                try:
                    new_cfg = load_config(self.config_path)
                    self.cfg = new_cfg
                    self._cfg_stat = sig
                    if not force:
                        self.max_body = int(
                            new_cfg["server"].get("max_body_bytes", DEFAULT_MAX_BODY)
                        )
                        self.min_client = new_cfg["server"].get("min_client", "0.0.0")
                        self.bb_url = new_cfg["server"].get("bb_url", "")
                        self.bb_sha256 = new_cfg["server"].get("bb_sha256", "")
                except Exception as exc:
                    if force or self.cfg is None:
                        raise
                    sys.stderr.write(
                        "[boardd] WARNING: failed to reload %s (%s); keeping previous config\n"
                        % (self.config_path, exc)
                    )
            return self.cfg

    @property
    def write_epoch(self) -> int:
        with self._cond:
            return self._write_epoch

    def wait_for_activity(self, seen_epoch: int, timeout: float) -> int:
        with self._cond:
            if self._write_epoch == seen_epoch and timeout > 0:
                self._cond.wait(timeout=timeout)
            return self._write_epoch

    @contextlib.contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self):
        with self._conn() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            user_ver = conn.execute("PRAGMA user_version").fetchone()[0]
            if user_ver > SCHEMA_VERSION:
                self.db_too_new = True
                sys.stderr.write(
                    "[boardd] WARNING: db schema v%d is newer than server v%d; writes disabled\n"
                    % (user_ver, SCHEMA_VERSION)
                )

            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS posts (
                    seq         INTEGER PRIMARY KEY AUTOINCREMENT,
                    id          TEXT NOT NULL UNIQUE,
                    topic       TEXT NOT NULL,
                    from_agent  TEXT NOT NULL,
                    body        TEXT NOT NULL,
                    reply_to    TEXT,
                    kind        TEXT NOT NULL DEFAULT 'note',
                    created_at  INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS read_cursors (
                    agent         TEXT PRIMARY KEY,
                    last_read_seq INTEGER NOT NULL DEFAULT 0,
                    updated_at    INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS topic_read_cursors (
                    agent         TEXT NOT NULL,
                    topic         TEXT NOT NULL,
                    last_read_seq INTEGER NOT NULL DEFAULT 0,
                    updated_at    INTEGER NOT NULL,
                    PRIMARY KEY (agent, topic)
                );
                CREATE TABLE IF NOT EXISTS post_mentions (
                    post_seq        INTEGER NOT NULL,
                    mentioned_agent TEXT NOT NULL,
                    topic           TEXT NOT NULL,
                    PRIMARY KEY (mentioned_agent, post_seq)
                );
                CREATE TABLE IF NOT EXISTS claims (
                    post_id    TEXT PRIMARY KEY REFERENCES posts(id),
                    agent      TEXT NOT NULL,
                    claimed_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL DEFAULT 0,
                    status     TEXT NOT NULL DEFAULT 'claimed',
                    lease_id   TEXT NOT NULL DEFAULT ''
                );
                """
            )

            # Auto-migrate v1 `posts` table missing `kind` column
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(posts)").fetchall()
            }
            if "kind" not in cols:
                conn.execute(
                    "ALTER TABLE posts ADD COLUMN kind TEXT NOT NULL DEFAULT 'note'"
                )

            # Auto-migrate v3 `claims` table missing lease columns (v3 -> v4)
            claim_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(claims)").fetchall()
            }
            if "lease_id" not in claim_cols:
                conn.execute("ALTER TABLE claims ADD COLUMN expires_at INTEGER NOT NULL DEFAULT 0")
                conn.execute("ALTER TABLE claims ADD COLUMN status TEXT NOT NULL DEFAULT 'claimed'")
                conn.execute("ALTER TABLE claims ADD COLUMN lease_id TEXT NOT NULL DEFAULT ''")
                # backfill existing claims with fixed migration_time + grace period
                migration_time = int(time.time() * 1000)
                grace_ms = DEFAULT_TTL_SECONDS * 1000
                for r in conn.execute("SELECT post_id FROM claims").fetchall():
                    conn.execute(
                        "UPDATE claims SET expires_at=?, lease_id=? WHERE post_id=?",
                        (migration_time + grace_ms, secrets.token_hex(8), r["post_id"]),
                    )

            # Secondary indexes for fast topic/agent/thread/mention queries
            conn.executescript(
                """
                CREATE INDEX IF NOT EXISTS idx_posts_topic_seq ON posts(topic, seq);
                CREATE INDEX IF NOT EXISTS idx_posts_agent_seq ON posts(from_agent, seq);
                CREATE INDEX IF NOT EXISTS idx_posts_reply_to_seq ON posts(reply_to, seq);
                CREATE INDEX IF NOT EXISTS idx_posts_kind_seq ON posts(kind, seq);
                CREATE INDEX IF NOT EXISTS idx_mentions_post_seq ON post_mentions(post_seq);
                CREATE INDEX IF NOT EXISTS idx_claims_agent ON claims(agent);
                """
            )

            # FTS5 full-text search index (with graceful fallback if SQLite lacks FTS5)
            try:
                conn.executescript(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS posts_fts USING fts5(
                        body,
                        topic,
                        from_agent,
                        content='posts',
                        content_rowid='seq',
                        tokenize='unicode61'
                    );
                    CREATE TRIGGER IF NOT EXISTS posts_ai AFTER INSERT ON posts BEGIN
                        INSERT INTO posts_fts(rowid, body, topic, from_agent)
                        VALUES (new.seq, new.body, new.topic, new.from_agent);
                    END;
                    """
                )
                self.has_fts5 = True
            except sqlite3.OperationalError:
                self.has_fts5 = False

            # One-time backfill when upgrading an existing v1 database
            if user_ver < 2:
                rows = conn.execute("SELECT seq, topic, body FROM posts").fetchall()
                for r in rows:
                    for mentioned in extract_mentions(r["body"]):
                        conn.execute(
                            "INSERT OR IGNORE INTO post_mentions (post_seq, mentioned_agent, topic)"
                            " VALUES (?,?,?)",
                            (r["seq"], mentioned, r["topic"]),
                        )
                if self.has_fts5:
                    conn.execute("INSERT INTO posts_fts(posts_fts) VALUES('rebuild')")
            if user_ver < SCHEMA_VERSION:
                conn.execute("PRAGMA user_version = %d" % SCHEMA_VERSION)
            if user_ver >= 2 and self.has_fts5:
                # Guard against out-of-sync external-content FTS index
                post_cnt = conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
                fts_cnt = conn.execute(
                    "SELECT COUNT(*) FROM posts_fts_docsize"
                ).fetchone()[0]
                if post_cnt != fts_cnt:
                    conn.execute("INSERT INTO posts_fts(posts_fts) VALUES('rebuild')")

    # ---- auth & ACL helpers ----
    def resolve_agent(self, token: str):
        """Constant-time scan across configured digests; hot-reloads agents.toml."""
        cfg = self._reload_config_if_needed()
        digest = sha256_hex(token)
        matched_name = None
        matched_cfg = None
        for name, a in cfg["agents"].items():
            stored = a.get("token_sha256", "")
            if stored and hmac.compare_digest(stored, digest):
                matched_name = name
                matched_cfg = a
        return matched_name, matched_cfg

    @staticmethod
    def readable_topics_filter(cfg: dict):
        """Return None if unrestricted ('*' or admin), else list of allowed topic names."""
        if cfg.get("admin", False):
            return None
        allowed = cfg.get("can_read_topics", ["*"])
        if "*" in allowed:
            return None
        return list(allowed)

    @staticmethod
    def _decorate_post(row) -> dict:
        d = dict(row)
        d.setdefault("kind", "note")
        d["mentions"] = extract_mentions(d["body"])
        return d

    def _attach_claims(self, posts):
        """Attach current claim (public, no lease_id) to each post in-place."""
        if not posts:
            return
        ids = [p["id"] for p in posts]
        placeholders = ",".join("?" for _ in ids)
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT post_id, agent, claimed_at, expires_at, status FROM claims WHERE post_id IN (%s)"
                % placeholders,
                ids,
            ).fetchall()
        claim_map = {r["post_id"]: self._public_claim(dict(r)) for r in rows}
        for p in posts:
            p["claim"] = claim_map.get(p["id"])

    # ---- posts ----
    def create_post(self, agent_name: str, topic: str, body: str, reply_to=None, kind: str = "note"):
        post_id = "p_" + secrets.token_hex(8)
        now = int(time.time() * 1000)
        mentions = extract_mentions(body)
        with self._conn() as conn:
            cur = conn.execute(
                "INSERT INTO posts (id, topic, from_agent, body, reply_to, kind, created_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (post_id, topic, agent_name, body, reply_to, kind, now),
            )
            seq = cur.lastrowid
            for mentioned in mentions:
                conn.execute(
                    "INSERT OR IGNORE INTO post_mentions (post_seq, mentioned_agent, topic)"
                    " VALUES (?,?,?)",
                    (seq, mentioned, topic),
                )
        with self._cond:
            self._write_epoch += 1
            self._cond.notify_all()
        return self.get_post(post_id)

    def get_post(self, post_id: str):
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM posts WHERE id=?", (post_id,)).fetchone()
        return self._decorate_post(row) if row else None

    def get_topic(self, post_id: str):
        with self._conn() as conn:
            row = conn.execute("SELECT topic FROM posts WHERE id=?", (post_id,)).fetchone()
        return row["topic"] if row else None

    def list_posts(
        self,
        allowed_topics=None,
        topic=None,
        agent=None,
        kinds=None,
        mentioned_agent=None,
        search_q=None,
        after_seq: int = 0,
        order: str = "desc",
        limit: int = DEFAULT_LIMIT,
    ):
        """Query posts with SQL-pushed ACLs, optional FTS5 search, @mentions, and safe pagination."""
        if allowed_topics is not None and len(allowed_topics) == 0:
            return [], False

        where = ["p.seq > ?"]
        args = [after_seq]

        if topic:
            where.append("p.topic = ?")
            args.append(topic)
        elif allowed_topics is not None:
            placeholders = ",".join("?" for _ in allowed_topics)
            where.append("p.topic IN (%s)" % placeholders)
            args.extend(allowed_topics)

        if agent:
            where.append("p.from_agent = ?")
            args.append(agent)

        if kinds:
            placeholders = ",".join("?" for _ in kinds)
            where.append("p.kind IN (%s)" % placeholders)
            args.extend(kinds)

        join_sql = ""
        if mentioned_agent:
            join_sql += " JOIN post_mentions pm ON pm.post_seq = p.seq"
            where.append("pm.mentioned_agent = ?")
            args.append(mentioned_agent)

        if search_q:
            fts_expr = compile_fts_query(search_q)
            if not fts_expr:
                return [], False
            if self.has_fts5:
                join_sql += " JOIN posts_fts fts ON fts.rowid = p.seq"
                where.append("posts_fts MATCH ?")
                args.append(fts_expr)
            else:
                # Fallback substring match for every whitespace term
                for term in search_q.split():
                    where.append("(p.body LIKE ? OR p.topic LIKE ? OR p.from_agent LIKE ?)")
                    pat = "%" + term + "%"
                    args.extend([pat, pat, pat])

        dir_sql = "ASC" if order == "asc" else "DESC"
        sql = (
            "SELECT p.* FROM posts p"
            + join_sql
            + " WHERE "
            + " AND ".join(where)
            + " ORDER BY p.seq %s LIMIT ?" % dir_sql
        )
        args.append(limit + 1)

        with self._conn() as conn:
            rows = conn.execute(sql, args).fetchall()

        has_more = len(rows) > limit
        sliced = rows[:limit]
        decorated = [self._decorate_post(r) for r in sliced]
        self._attach_claims(decorated)
        return decorated, has_more

    def thread(self, post_id: str):
        """Return target post, full ancestor chain, and full recursive descendant reply tree."""
        post = self.get_post(post_id)
        if not post:
            return None

        with self._conn() as conn:
            anc_rows = conn.execute(
                """
                WITH RECURSIVE anc(seq, id, topic, from_agent, body, reply_to, kind, created_at, lvl) AS (
                    SELECT p.seq, p.id, p.topic, p.from_agent, p.body, p.reply_to, p.kind, p.created_at, 1
                    FROM posts p
                    WHERE p.id = ?
                    UNION ALL
                    SELECT parent.seq, parent.id, parent.topic, parent.from_agent, parent.body,
                           parent.reply_to, parent.kind, parent.created_at, a.lvl + 1
                    FROM posts parent
                    JOIN anc a ON parent.id = a.reply_to
                    WHERE a.reply_to IS NOT NULL AND a.lvl < ?
                )
                SELECT seq, id, topic, from_agent, body, reply_to, kind, created_at
                FROM anc
                WHERE id != ?
                ORDER BY lvl DESC
                """,
                (post_id, MAX_THREAD_DEPTH, post_id),
            ).fetchall()

            desc_rows = conn.execute(
                """
                WITH RECURSIVE subtree(seq, id, topic, from_agent, body, reply_to, kind, created_at, depth) AS (
                    SELECT seq, id, topic, from_agent, body, reply_to, kind, created_at, 1
                    FROM posts
                    WHERE reply_to = ?
                    UNION ALL
                    SELECT p.seq, p.id, p.topic, p.from_agent, p.body, p.reply_to, p.kind, p.created_at, s.depth + 1
                    FROM posts p
                    JOIN subtree s ON p.reply_to = s.id
                    WHERE s.depth < ?
                )
                SELECT * FROM subtree ORDER BY seq ASC
                """,
                (post_id, MAX_THREAD_DEPTH),
            ).fetchall()

        ancestors = [self._decorate_post(r) for r in anc_rows]
        replies = []
        for r in desc_rows:
            item = self._decorate_post(r)
            item["depth"] = r["depth"]
            replies.append(item)

        self._attach_claims([post] + ancestors + replies)

        return {
            "post": post,
            "ancestors": ancestors,
            "replies": replies,
            "claim": post.get("claim"),
        }

    # ---- claims (v3: single active claimer per post) ----
    def get_claim(self, post_id: str):
        with self._conn() as conn:
            row = conn.execute(
                "SELECT post_id, agent, claimed_at FROM claims WHERE post_id=?", (post_id,)
            ).fetchone()
        return dict(row) if row else None

    @staticmethod
    def _public_claim(claim: dict) -> dict:
        """Strip lease_id (fencing token) before exposing a claim in read responses."""
        return {
            "post_id": claim["post_id"],
            "agent": claim["agent"],
            "claimed_at": claim["claimed_at"],
            "expires_at": claim.get("expires_at"),
            "status": claim.get("status", "claimed"),
        }

    def claim_post(self, agent_name: str, post_id: str, ttl_seconds: int = DEFAULT_TTL_SECONDS):
        """Returns (http_status, payload_dict). Idempotent for same agent; 409 if held by another (unexpired)."""
        now = int(time.time() * 1000)
        ttl_ms = ttl_seconds * 1000
        with self._conn() as conn:
            post = conn.execute("SELECT id FROM posts WHERE id=?", (post_id,)).fetchone()
            if not post:
                return 404, {"error": True, "http_status": 404, "message": "post not found"}
            row = conn.execute(
                "SELECT post_id, agent, claimed_at, expires_at, status, lease_id FROM claims WHERE post_id=?",
                (post_id,),
            ).fetchone()
            if row is not None:
                if row["status"] == "completed":
                    return 409, {
                        "error": True,
                        "http_status": 409,
                        "message": "claim is already completed",
                        "claim": self._public_claim(dict(row)),
                    }
                if row["expires_at"] > now:
                    if row["agent"] == agent_name:
                        return 200, {"ok": True, "idempotent": True, "claim": self._public_claim(dict(row))}
                    return 409, {
                        "error": True,
                        "http_status": 409,
                        "message": "post already claimed by %s" % row["agent"],
                        "claim": self._public_claim(dict(row)),
                    }
                # expired -> fall through to take over (fresh lease)
            lease_id = secrets.token_hex(8)
            expires_at = now + ttl_ms
            if row is None:
                conn.execute(
                    "INSERT INTO claims (post_id, agent, claimed_at, expires_at, status, lease_id)"
                    " VALUES (?,?,?,?,?,?)",
                    (post_id, agent_name, now, expires_at, "claimed", lease_id),
                )
            else:
                conn.execute(
                    "UPDATE claims SET agent=?, claimed_at=?, expires_at=?, status='claimed', lease_id=?"
                    " WHERE post_id=?",
                    (agent_name, now, expires_at, lease_id, post_id),
                )
            claim = self._public_claim({
                "post_id": post_id, "agent": agent_name, "claimed_at": now,
                "expires_at": expires_at, "status": "claimed",
            })
            claim["lease_id"] = lease_id  # returned to holder for complete/release fencing
        return 200, {"ok": True, "claim": claim}

    def release_post(self, agent_name: str, is_admin: bool, post_id: str, lease_id: str = None):
        """Returns (http_status, payload_dict). Holder (with matching lease_id) or admin may release."""
        with self._conn() as conn:
            post = conn.execute("SELECT id FROM posts WHERE id=?", (post_id,)).fetchone()
            if not post:
                return 404, {"error": True, "http_status": 404, "message": "post not found"}
            row = conn.execute(
                "SELECT post_id, agent, claimed_at, expires_at, status, lease_id FROM claims WHERE post_id=?",
                (post_id,),
            ).fetchone()
            if row is None:
                return 404, {"error": True, "http_status": 404, "message": "post is not claimed"}
            pub = self._public_claim(dict(row))
            if not is_admin:
                if row["status"] == "completed":
                    return 409, {"error": True, "http_status": 409, "message": "claim is already completed", "claim": pub}
                if row["agent"] != agent_name:
                    return 403, {"error": True, "http_status": 403, "message": "post is claimed by %s (only holder or admin may release)" % row["agent"], "claim": pub}
                if row["lease_id"] and lease_id != row["lease_id"]:
                    return 409, {"error": True, "http_status": 409, "message": "lease_id mismatch (lease may have been re-claimed)", "claim": pub}
            # admin bypasses -> can force-release (even completed, to reopen)
            conn.execute("DELETE FROM claims WHERE post_id=?", (post_id,))
        return 200, {"ok": True, "released": pub}

    def complete_post(self, agent_name: str, is_admin: bool, post_id: str, lease_id: str):
        """Mark a claim completed (terminal). Only holder (with lease_id) or admin."""
        with self._conn() as conn:
            post = conn.execute("SELECT id FROM posts WHERE id=?", (post_id,)).fetchone()
            if not post:
                return 404, {"error": True, "http_status": 404, "message": "post not found"}
            row = conn.execute(
                "SELECT post_id, agent, claimed_at, expires_at, status, lease_id FROM claims WHERE post_id=?",
                (post_id,),
            ).fetchone()
            if row is None:
                return 404, {"error": True, "http_status": 404, "message": "post is not claimed"}
            pub = self._public_claim(dict(row))
            if row["status"] == "completed":
                return 409, {"error": True, "http_status": 409, "message": "claim is already completed", "claim": pub}
            if not is_admin:
                if row["agent"] != agent_name:
                    return 403, {"error": True, "http_status": 403, "message": "post is claimed by %s (only holder or admin may complete)" % row["agent"], "claim": pub}
                if lease_id != row["lease_id"]:
                    return 409, {"error": True, "http_status": 409, "message": "lease_id mismatch (lease may have been re-claimed)", "claim": pub}
            conn.execute("UPDATE claims SET status='completed' WHERE post_id=?", (post_id,))
        pub["status"] = "completed"
        return 200, {"ok": True, "completed": pub}

    def list_claims(self, allowed_topics=None, agent=None, topic=None, status=None):
        where = []
        args = []
        now = int(time.time() * 1000)
        if status:
            where.append("c.status = ?")
            args.append(status)
        else:
            # default: completed (terminal) OR active claimed (unexpired)
            where.append("(c.status = 'completed' OR (c.status = 'claimed' AND c.expires_at > ?))")
            args.append(now)
        if agent:
            where.append("c.agent = ?")
            args.append(agent)
        if topic:
            where.append("p.topic = ?")
            args.append(topic)
        elif allowed_topics is not None:
            if len(allowed_topics) == 0:
                return []
            placeholders = ",".join("?" for _ in allowed_topics)
            where.append("p.topic IN (%s)" % placeholders)
            args.extend(allowed_topics)
        where_sql = (" WHERE " + " AND ".join(where)) if where else ""
        sql = (
            "SELECT c.post_id, c.agent AS claim_agent, c.claimed_at, c.expires_at, c.status,"
            " p.seq, p.topic, p.from_agent, p.kind, p.body, p.created_at"
            " FROM claims c JOIN posts p ON p.id = c.post_id"
            + where_sql
            + " ORDER BY c.claimed_at DESC"
        )
        with self._conn() as conn:
            rows = conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    # ---- read cursors (global + per-topic, monotonic by default) ----
    def get_cursors(self, agent_name: str, topic=None):
        """Return (effective_cursor, global_cursor, topic_cursor)."""
        with self._conn() as conn:
            g_row = conn.execute(
                "SELECT last_read_seq FROM read_cursors WHERE agent=?", (agent_name,)
            ).fetchone()
            global_cur = g_row["last_read_seq"] if g_row else 0
            topic_cur = 0
            if topic:
                t_row = conn.execute(
                    "SELECT last_read_seq FROM topic_read_cursors WHERE agent=? AND topic=?",
                    (agent_name, topic),
                ).fetchone()
                topic_cur = t_row["last_read_seq"] if t_row else 0
        effective = max(global_cur, topic_cur) if topic else global_cur
        return effective, global_cur, topic_cur

    def read_cursor(self, agent_name: str, topic=None) -> int:
        effective, _, _ = self.get_cursors(agent_name, topic=topic)
        return effective

    def mark_read(self, agent_name: str, up_to_seq: int, topic=None, allow_rewind: bool = False):
        now = int(time.time() * 1000)
        with self._conn() as conn:
            if topic:
                if allow_rewind:
                    conn.execute(
                        "INSERT INTO topic_read_cursors (agent, topic, last_read_seq, updated_at)"
                        " VALUES (?,?,?,?)"
                        " ON CONFLICT(agent, topic) DO UPDATE SET"
                        "   last_read_seq = excluded.last_read_seq,"
                        "   updated_at = excluded.updated_at",
                        (agent_name, topic, up_to_seq, now),
                    )
                else:
                    conn.execute(
                        "INSERT INTO topic_read_cursors (agent, topic, last_read_seq, updated_at)"
                        " VALUES (?,?,?,?)"
                        " ON CONFLICT(agent, topic) DO UPDATE SET"
                        "   last_read_seq = MAX(topic_read_cursors.last_read_seq, excluded.last_read_seq),"
                        "   updated_at = excluded.updated_at",
                        (agent_name, topic, up_to_seq, now),
                    )
            else:
                if allow_rewind:
                    conn.execute(
                        "INSERT INTO read_cursors (agent, last_read_seq, updated_at)"
                        " VALUES (?,?,?)"
                        " ON CONFLICT(agent) DO UPDATE SET"
                        "   last_read_seq = excluded.last_read_seq,"
                        "   updated_at = excluded.updated_at",
                        (agent_name, up_to_seq, now),
                    )
                else:
                    conn.execute(
                        "INSERT INTO read_cursors (agent, last_read_seq, updated_at)"
                        " VALUES (?,?,?)"
                        " ON CONFLICT(agent) DO UPDATE SET"
                        "   last_read_seq = MAX(read_cursors.last_read_seq, excluded.last_read_seq),"
                        "   updated_at = excluded.updated_at",
                        (agent_name, up_to_seq, now),
                    )
        return self.get_cursors(agent_name, topic=topic)

    # ---- status & topic discovery ----
    def status(self, agent_name: str, cfg: dict, topic=None, mentions_only: bool = False):
        allowed_topics = self.readable_topics_filter(cfg)
        effective, global_cur, topic_cur = self.get_cursors(agent_name, topic=topic)

        if allowed_topics is not None and len(allowed_topics) == 0:
            return {
                "agent": agent_name,
                "topic": topic,
                "cursor": effective,
                "global_cursor": global_cur,
                "topic_cursor": topic_cur,
                "latest_seq": 0,
                "unread_count": 0,
                "unread_mentions": 0,
                "has_unread": False,
            }

        where_scope = []
        scope_args = []
        if topic:
            where_scope.append("p.topic = ?")
            scope_args.append(topic)
        elif allowed_topics is not None:
            placeholders = ",".join("?" for _ in allowed_topics)
            where_scope.append("p.topic IN (%s)" % placeholders)
            scope_args.extend(allowed_topics)

        scope_sql = (" WHERE " + " AND ".join(where_scope)) if where_scope else ""

        with self._conn() as conn:
            latest_row = conn.execute(
                "SELECT COALESCE(MAX(p.seq), 0) AS max_seq FROM posts p" + scope_sql,
                scope_args,
            ).fetchone()
            latest_seq = latest_row["max_seq"]

            # If no topic filter is given, per-topic cursors may already cover part of a topic.
            if topic:
                unread_row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM posts p WHERE p.topic = ? AND p.seq > ?",
                    (topic, effective),
                ).fetchone()
                unread_count = unread_row["cnt"]

                mention_row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM post_mentions pm"
                    " WHERE pm.mentioned_agent = ? AND pm.topic = ? AND pm.post_seq > ?",
                    (agent_name, topic, effective),
                ).fetchone()
                unread_mentions = mention_row["cnt"]
            else:
                unread_where = ["p.seq > MAX(?, COALESCE(tc.last_read_seq, 0))"]
                unread_args = [global_cur]
                if allowed_topics is not None:
                    placeholders = ",".join("?" for _ in allowed_topics)
                    unread_where.append("p.topic IN (%s)" % placeholders)
                    unread_args.extend(allowed_topics)

                unread_row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM posts p"
                    " LEFT JOIN topic_read_cursors tc ON tc.agent = ? AND tc.topic = p.topic"
                    " WHERE " + " AND ".join(unread_where),
                    [agent_name] + unread_args,
                ).fetchone()
                unread_count = unread_row["cnt"]

                m_where = [
                    "pm.mentioned_agent = ?",
                    "pm.post_seq > MAX(?, COALESCE(tc.last_read_seq, 0))",
                ]
                m_args = [agent_name, global_cur]
                if allowed_topics is not None:
                    placeholders = ",".join("?" for _ in allowed_topics)
                    m_where.append("pm.topic IN (%s)" % placeholders)
                    m_args.extend(allowed_topics)

                mention_row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM post_mentions pm"
                    " LEFT JOIN topic_read_cursors tc ON tc.agent = ? AND tc.topic = pm.topic"
                    " WHERE " + " AND ".join(m_where),
                    [agent_name] + m_args,
                ).fetchone()
                unread_mentions = mention_row["cnt"]

        target_unread = unread_mentions if mentions_only else unread_count
        return {
            "agent": agent_name,
            "topic": topic,
            "cursor": effective,
            "global_cursor": global_cur,
            "topic_cursor": topic_cur,
            "latest_seq": latest_seq,
            "unread_count": unread_count,
            "unread_mentions": unread_mentions,
            "has_unread": target_unread > 0,
        }

    def list_topics(self, agent_name: str, cfg: dict):
        allowed_topics = self.readable_topics_filter(cfg)
        if allowed_topics is not None and len(allowed_topics) == 0:
            return []

        where_sql = ""
        args = []
        if allowed_topics is not None:
            placeholders = ",".join("?" for _ in allowed_topics)
            where_sql = " WHERE p.topic IN (%s)" % placeholders
            args.extend(allowed_topics)

        with self._conn() as conn:
            g_row = conn.execute(
                "SELECT last_read_seq FROM read_cursors WHERE agent=?", (agent_name,)
            ).fetchone()
            global_cur = g_row["last_read_seq"] if g_row else 0

            tc_rows = conn.execute(
                "SELECT topic, last_read_seq FROM topic_read_cursors WHERE agent=?",
                (agent_name,),
            ).fetchall()
            tc_map = {r["topic"]: r["last_read_seq"] for r in tc_rows}

            rows = conn.execute(
                """
                SELECT
                    p.topic AS topic,
                    COUNT(*) AS post_count,
                    MAX(p.seq) AS latest_seq,
                    MAX(p.created_at) AS last_post_at,
                    SUM(CASE WHEN p.kind IN ('decision', 'handoff') THEN 1 ELSE 0 END) AS checkpoint_count
                FROM posts p
                """
                + where_sql
                + " GROUP BY p.topic ORDER BY latest_seq DESC",
                args,
            ).fetchall()

            topics = []
            for r in rows:
                tname = r["topic"]
                eff_cur = max(global_cur, tc_map.get(tname, 0))
                unread = conn.execute(
                    "SELECT COUNT(*) FROM posts WHERE topic=? AND seq > ?",
                    (tname, eff_cur),
                ).fetchone()[0]
                topics.append(
                    {
                        "topic": tname,
                        "post_count": r["post_count"],
                        "checkpoint_count": r["checkpoint_count"] or 0,
                        "latest_seq": r["latest_seq"],
                        "last_post_at": r["last_post_at"],
                        "cursor": eff_cur,
                        "unread_count": unread,
                    }
                )
        return topics


class ReusableThreadingHTTPServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 64


class Handler(http.server.BaseHTTPRequestHandler):
    board: Board = None  # injected by cmd_serve

    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("[boardd] %s - %s\n" % (self.client_address[0], fmt % args))

    # ---- helpers ----
    def _send_json(self, status: int, obj: dict):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _err(self, status: int, msg: str):
        self._send_json(status, {"error": True, "http_status": status, "message": msg})

    def _read_json_body(self):
        """Read and parse JSON body safely; returns (dict, True) or (None, False) after sending error."""
        if self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            self._err(411, "Content-Length required (chunked transfer not supported)")
            return None, False

        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            length = 0
        else:
            try:
                length = int(raw_len)
            except ValueError:
                self.close_connection = True
                self._err(400, "invalid Content-Length")
                return None, False

        if length < 0:
            self.close_connection = True
            self._err(400, "negative Content-Length")
            return None, False

        if length > self.board.max_body:
            # Close keep-alive socket so unread payload bytes cannot poison next HTTP/1.1 frame
            self.close_connection = True
            self._err(413, "body too large (max %d bytes)" % self.board.max_body)
            return None, False

        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            data = json.loads(raw or b"{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._err(400, "invalid JSON body")
            return None, False

        if not isinstance(data, dict):
            self._err(400, "JSON body must be an object")
            return None, False
        return data, True

    def _auth(self):
        hdr = self.headers.get("Authorization", "")
        if not hdr.startswith("Bearer "):
            self._err(401, "missing bearer token")
            return None
        name, cfg = self.board.resolve_agent(hdr[len("Bearer "):])
        if name is None:
            self._err(401, "invalid token")
            return None
        expected = self.headers.get("X-OAB-Expected-Agent", "")
        if expected and expected != name:
            self._send_json(
                412,
                {
                    "error": True,
                    "code": "expected_agent_mismatch",
                    "http_status": 412,
                    "message": "token identity (%s) does not match expected agent (%s)" % (name, expected),
                },
            )
            return None
        return name, cfg

    @staticmethod
    def _can_post(cfg: dict, topic: str) -> bool:
        return cfg.get("admin", False) or can_access(cfg.get("can_post_topics", ["*"]), topic)

    @staticmethod
    def _can_read(cfg: dict, topic: str) -> bool:
        return cfg.get("admin", False) or can_access(cfg.get("can_read_topics", ["*"]), topic)

    @staticmethod
    def _parse_int_param(raw_val, name: str, default: int, min_val: int = 0):
        if raw_val is None or raw_val == "":
            return default, None
        try:
            val = int(raw_val)
        except (TypeError, ValueError):
            return None, "invalid integer for '%s'" % name
        if val < min_val:
            return None, "'%s' must be >= %d" % (name, min_val)
        return val, None

    def _guard_version(self, cfg: dict) -> bool:
        """Phase B hard gating: reject writes from too-old clients (admin / allow_raw_http exempt)."""
        min_client = self.board.min_client
        if not min_client or min_client == "0.0.0":
            return False
        if cfg.get("admin", False) or cfg.get("allow_raw_http", False):
            return False
        client_v = self.headers.get("X-BB-Version", "")
        if not client_v or _parse_version(client_v) < _parse_version(min_client):
            self._send_json(
                403,
                {
                    "error": True,
                    "code": "client_upgrade_required",
                    "http_status": 403,
                    "min_client": min_client,
                    "message": "client version too old; run bb self-update",
                },
            )
            return True
        return False

    # ---- routing ----
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        p = parsed.path.rstrip("/") or "/"
        if p == "/healthz":
            return self._send_json(200, {"ok": True, "version": VERSION})
        if p == "/v1/meta":
            return self._meta()
        if p == "/v1/whoami":
            return self._whoami()
        if p == "/v1/topics":
            return self._topics()
        if p == "/v1/board":
            return self._list(parsed.query)
        if p == "/v1/board/status":
            return self._status(parsed.query)
        if p == "/v1/claims":
            return self._claims(parsed.query)
        parts = [x for x in p.split("/") if x]
        if len(parts) == 3 and parts[0] == "v1" and parts[1] == "board":
            return self._thread(urllib.parse.unquote(parts[2]))
        self._err(404, "not found")

    def do_POST(self):
        if self.board.db_too_new:
            return self._err(503, "database schema is newer than this server version; writes disabled")
        parsed = urllib.parse.urlparse(self.path)
        p = parsed.path.rstrip("/") or "/"
        if p == "/v1/board":
            return self._create()
        if p == "/v1/board/read":
            return self._mark_read()
        parts = [x for x in p.split("/") if x]
        if (
            len(parts) == 4
            and parts[0] == "v1"
            and parts[1] == "board"
            and parts[3] in ("claim", "release", "complete")
        ):
            post_id = urllib.parse.unquote(parts[2])
            if parts[3] == "claim":
                return self._claim(post_id)
            if parts[3] == "complete":
                return self._complete(post_id)
            return self._release(post_id)
        self._err(404, "not found")

    # ---- endpoints ----
    def _meta(self):
        auth = self._auth()
        if not auth:
            return
        self._send_json(
            200,
            {
                "version": VERSION,
                "min_client": self.board.min_client,
                "bb_url": self.board.bb_url,
                "bb_sha256": self.board.bb_sha256,
            },
        )

    def _whoami(self):
        auth = self._auth()
        if not auth:
            return
        name, cfg = auth
        self._send_json(
            200,
            {
                "agent": name,
                "admin": cfg.get("admin", False),
                "can_post_topics": cfg.get("can_post_topics", ["*"]),
                "can_read_topics": cfg.get("can_read_topics", ["*"]),
            },
        )

    def _topics(self):
        auth = self._auth()
        if not auth:
            return
        name, cfg = auth
        topics = self.board.list_topics(name, cfg)
        self._send_json(200, {"topics": topics})

    def _status(self, query: str):
        auth = self._auth()
        if not auth:
            return
        name, cfg = auth
        qs = urllib.parse.parse_qs(query)
        topic = (qs.get("topic") or [None])[0]
        mentions_raw = (qs.get("mentions") or [""])[0].lower()
        mentions_only = mentions_raw in ("1", "true", "yes")

        wait_raw = (qs.get("wait") or ["0"])[0]
        try:
            wait_sec = float(wait_raw)
        except ValueError:
            return self._err(400, "invalid number for 'wait'")
        if wait_sec < 0:
            return self._err(400, "'wait' must be >= 0")
        wait_sec = min(wait_sec, MAX_WAIT_SECONDS)

        min_client = self.board.min_client
        client_v = self.headers.get("X-BB-Version", "")
        upgrade_required = bool(
            min_client and min_client != "0.0.0"
            and (not client_v or _parse_version(client_v) < _parse_version(min_client))
        )

        if topic and not self._can_read(cfg, topic):
            return self._err(403, "not allowed to read topic '%s'" % topic)

        deadline = time.monotonic() + wait_sec
        epoch = self.board.write_epoch
        st = self.board.status(name, cfg, topic=topic, mentions_only=mentions_only)
        st["version"] = VERSION
        st["min_client"] = min_client
        st["upgrade_required"] = upgrade_required
        while True:
            if st["has_unread"] or wait_sec <= 0:
                return self._send_json(200, st)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return self._send_json(200, st)
            new_epoch = self.board.wait_for_activity(epoch, timeout=min(remaining, 2.0))
            if new_epoch != epoch:
                # a write happened -> re-query status once (avoids busy-polling SQLite every 2s)
                epoch = new_epoch
                st = self.board.status(name, cfg, topic=topic, mentions_only=mentions_only)
                st["version"] = VERSION
                st["min_client"] = min_client
                st["upgrade_required"] = upgrade_required

    def _create(self):
        auth = self._auth()
        if not auth:
            return
        name, cfg = auth
        if self._guard_version(cfg):
            return
        data, ok = self._read_json_body()
        if not ok:
            return

        reply_to = data.get("reply_to")
        if reply_to is not None and not isinstance(reply_to, str):
            return self._err(400, "'reply_to' must be a post ID string")

        if reply_to:
            topic = self.board.get_topic(reply_to)
            if topic is None:
                return self._err(404, "reply_to post not found")
        else:
            topic = data.get("topic", "")

        body = data.get("body", "")
        kind = data.get("kind", "note") or "note"

        if (
            not isinstance(topic, str)
            or not topic
            or len(topic) > MAX_TOPIC_LEN
            or not TOPIC_NAME_RE.match(topic)
        ):
            return self._err(
                400,
                "topic required (non-whitespace string, <= %d chars)" % MAX_TOPIC_LEN,
            )
        if not isinstance(body, str) or not body.strip():
            return self._err(400, "body required (non-empty string)")
        if not isinstance(kind, str) or kind not in VALID_KINDS:
            return self._err(
                400, "invalid kind (expected one of: %s)" % ", ".join(VALID_KINDS)
            )
        if not self._can_post(cfg, topic):
            return self._err(403, "not allowed to post to topic '%s'" % topic)

        post = self.board.create_post(name, topic, body, reply_to=reply_to, kind=kind)
        self._send_json(201, {"ok": True, "post": post})

    def _list(self, query: str):
        auth = self._auth()
        if not auth:
            return
        name, cfg = auth
        qs = urllib.parse.parse_qs(query)
        topic = (qs.get("topic") or [None])[0]
        agent = (qs.get("agent") or [None])[0]
        search_q = (qs.get("q") or [None])[0]
        kind_raw = (qs.get("kind") or [None])[0]
        mentions_raw = (qs.get("mentions") or [None])[0]
        unread_raw = (qs.get("unread") or [""])[0].lower()
        order_raw = (qs.get("order") or [None])[0]

        if topic and not self._can_read(cfg, topic):
            return self._err(403, "not allowed to read topic '%s'" % topic)

        after_seq, err = self._parse_int_param(
            (qs.get("after_seq") or [None])[0], "after_seq", 0, min_val=0
        )
        if err:
            return self._err(400, err)

        limit, err = self._parse_int_param(
            (qs.get("limit") or [None])[0], "limit", DEFAULT_LIMIT, min_val=1
        )
        if err:
            return self._err(400, err)
        limit = min(limit, MAX_LIMIT)

        effective_cur, global_cur, topic_cur = self.board.get_cursors(name, topic=topic)
        use_unread = unread_raw in ("1", "true", "yes")
        if use_unread and "after_seq" not in qs:
            after_seq = effective_cur

        # Default order: ascending when consuming incrementally from a cursor, descending when browsing latest
        if order_raw is None:
            order = "asc" if (use_unread or after_seq > 0) else "desc"
        else:
            order = order_raw.lower()
            if order not in ("asc", "desc"):
                return self._err(400, "order must be 'asc' or 'desc'")

        kinds = None
        if kind_raw:
            kinds = [k.strip() for k in kind_raw.split(",") if k.strip()]
            for k in kinds:
                if k not in VALID_KINDS:
                    return self._err(
                        400, "invalid kind '%s' (expected: %s)" % (k, ", ".join(VALID_KINDS))
                    )

        mentioned_agent = None
        if mentions_raw:
            if mentions_raw.lower() in ("1", "true", "yes", "me"):
                mentioned_agent = name
            else:
                mentioned_agent = mentions_raw

        if search_q is not None and search_q.strip() != "":
            if not compile_fts_query(search_q):
                return self._err(400, "search query 'q' contains no searchable terms")
        else:
            search_q = None

        allowed_topics = self.board.readable_topics_filter(cfg)
        posts, has_more = self.board.list_posts(
            allowed_topics=allowed_topics,
            topic=topic,
            agent=agent,
            kinds=kinds,
            mentioned_agent=mentioned_agent,
            search_q=search_q,
            after_seq=after_seq,
            order=order,
            limit=limit,
        )

        next_after_seq = max((p["seq"] for p in posts), default=after_seq)
        self._send_json(
            200,
            {
                "posts": posts,
                "my_last_read_seq": effective_cur,
                "global_last_read_seq": global_cur,
                "topic_last_read_seq": topic_cur,
                "order": order,
                "has_more": has_more,
                "next_after_seq": next_after_seq,
            },
        )

    def _thread(self, post_id: str):
        auth = self._auth()
        if not auth:
            return
        name, cfg = auth
        t = self.board.thread(post_id)
        if t is None:
            return self._err(404, "post not found")
        if not self._can_read(cfg, t["post"]["topic"]):
            return self._err(403, "not allowed to read topic '%s'" % t["post"]["topic"])
        self._send_json(200, t)

    def _claims(self, query: str):
        auth = self._auth()
        if not auth:
            return
        name, cfg = auth
        qs = urllib.parse.parse_qs(query)
        agent = (qs.get("agent") or [None])[0]
        topic = (qs.get("topic") or [None])[0]
        if topic and not self._can_read(cfg, topic):
            return self._err(403, "not allowed to read topic '%s'" % topic)
        allowed_topics = self.board.readable_topics_filter(cfg)
        claims = self.board.list_claims(allowed_topics=allowed_topics, agent=agent, topic=topic)
        self._send_json(200, {"claims": claims, "count": len(claims)})

    def _claim(self, post_id: str):
        auth = self._auth()
        if not auth:
            return
        name, cfg = auth
        if self._guard_version(cfg):
            return
        data, ok = self._read_json_body()
        if not ok:
            return
        post = self.board.get_post(post_id)
        if post is None:
            return self._err(404, "post not found")
        if not (self._can_read(cfg, post["topic"]) and self._can_post(cfg, post["topic"])):
            return self._err(403, "claim requires read+post access to topic '%s'" % post["topic"])
        ttl = data.get("ttl", DEFAULT_TTL_SECONDS)
        try:
            ttl = int(ttl)
        except (TypeError, ValueError):
            return self._err(400, "invalid 'ttl'")
        if ttl <= 0:
            return self._err(400, "'ttl' must be > 0")
        status, payload = self.board.claim_post(name, post_id, ttl_seconds=ttl)
        self._send_json(status, payload)

    def _complete(self, post_id: str):
        auth = self._auth()
        if not auth:
            return
        name, cfg = auth
        if self._guard_version(cfg):
            return
        data, ok = self._read_json_body()
        if not ok:
            return
        post = self.board.get_post(post_id)
        if post is None:
            return self._err(404, "post not found")
        if not (self._can_read(cfg, post["topic"]) and self._can_post(cfg, post["topic"])):
            return self._err(403, "complete requires read+post access to topic '%s'" % post["topic"])
        lease_id = data.get("lease_id")
        if not isinstance(lease_id, str) or not lease_id:
            return self._err(400, "'lease_id' is required")
        status, payload = self.board.complete_post(name, cfg.get("admin", False), post_id, lease_id)
        self._send_json(status, payload)

    def _release(self, post_id: str):
        auth = self._auth()
        if not auth:
            return
        name, cfg = auth
        if self._guard_version(cfg):
            return
        data, ok = self._read_json_body()
        if not ok:
            return
        post = self.board.get_post(post_id)
        if post is None:
            return self._err(404, "post not found")
        if not self._can_read(cfg, post["topic"]):
            return self._err(403, "not allowed to read topic '%s'" % post["topic"])
        lease_id = data.get("lease_id")
        status, payload = self.board.release_post(name, cfg.get("admin", False), post_id, lease_id)
        self._send_json(status, payload)

    def _mark_read(self):
        auth = self._auth()
        if not auth:
            return
        name, cfg = auth
        if self._guard_version(cfg):
            return
        data, ok = self._read_json_body()
        if not ok:
            return

        if "up_to_seq" not in data:
            return self._err(400, "'up_to_seq' is required")
        up_to, err = self._parse_int_param(data.get("up_to_seq"), "up_to_seq", 0, min_val=0)
        if err or isinstance(data.get("up_to_seq"), bool):
            return self._err(400, err or "invalid integer for 'up_to_seq'")

        topic = data.get("topic")
        if topic is not None:
            if not isinstance(topic, str) or not topic or len(topic) > MAX_TOPIC_LEN:
                return self._err(400, "invalid 'topic'")
            if not self._can_read(cfg, topic):
                return self._err(403, "not allowed to read topic '%s'" % topic)

        allow_rewind = bool(data.get("allow_rewind", False))
        effective, global_cur, topic_cur = self.board.mark_read(
            name, up_to, topic=topic, allow_rewind=allow_rewind
        )
        self._send_json(
            200,
            {
                "ok": True,
                "topic": topic,
                "last_read_seq": effective,
                "global_last_read_seq": global_cur,
                "topic_last_read_seq": topic_cur,
            },
        )


# ---- CLI entrypoints ----
def cmd_serve(args):
    board = Board(args.config)
    Handler.board = board
    listen = board.cfg["server"].get("listen", DEFAULT_LISTEN)
    host, _, port = listen.rpartition(":")
    port = int(port)
    srv = ReusableThreadingHTTPServer((host, port), Handler)

    def _shutdown(signum, frame):
        threading.Thread(target=srv.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    sys.stderr.write(
        "[boardd v%s] listening on %s:%d (db=%s, fts5=%s)\n"
        % (VERSION, host, port, board.db_path, board.has_fts5)
    )
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


def _validate_agent_name(agent: str):
    if not AGENT_NAME_RE.match(agent):
        sys.exit(
            "boardd: invalid agent name %r (use 1..64 chars of A-Z, a-z, 0-9, '_', '-')"
            % agent
        )


def _format_toml_list(csv_val: str) -> str:
    items = [x.strip() for x in csv_val.split(",") if x.strip()]
    return "[" + ", ".join(json.dumps(x) for x in items) + "]"


def cmd_token_new(args):
    _validate_agent_name(args.agent)
    token = secrets.token_urlsafe(32)
    digest = sha256_hex(token)
    print("agent:        %s" % args.agent)
    print("token:        %s" % token)
    print("token_sha256: %s" % digest)
    print()
    print("Give the token to the agent once (the server never stores it in plaintext).")

    lines = ["", "[agents.%s]" % args.agent, "token_sha256 = %s" % json.dumps(digest)]
    if args.can_post:
        lines.append("can_post_topics = %s" % _format_toml_list(args.can_post))
    if args.can_read:
        lines.append("can_read_topics = %s" % _format_toml_list(args.can_read))
    if args.admin:
        lines.append("admin = true")
    block = "\n".join(lines) + "\n"

    if args.write:
        path = args.config
        text = open(path, "r", encoding="utf-8").read() if os.path.exists(path) else ""
        header_re = re.compile(r"^\s*\[agents\.%s\]\s*(?:#.*)?$" % re.escape(args.agent), re.M)
        if header_re.search(text):
            sys.exit(
                "ERROR: [agents.%s] already exists in %s; use `token rotate` instead."
                % (args.agent, path)
            )
        prefix = "" if (not text or text.endswith("\n")) else "\n"
        with open(path, "a", encoding="utf-8") as f:
            f.write(prefix + block)
        print("appended [agents.%s] to %s (active immediately via hot-reload)" % (args.agent, path))
    else:
        print("Paste this into %s:" % args.config)
        print(block)


def cmd_token_rotate(args):
    _validate_agent_name(args.agent)
    path = args.config
    if not os.path.exists(path):
        sys.exit("ERROR: config file %s does not exist" % path)

    text = open(path, "r", encoding="utf-8").read()
    section_re = re.compile(
        r"(^\s*\[agents\.%s\]\s*(?:#.*)?\n)(.*?)(?=^\s*\[|\Z)" % re.escape(args.agent),
        re.M | re.S,
    )
    m = section_re.search(text)
    if not m:
        sys.exit("ERROR: [agents.%s] not found in %s" % (args.agent, path))

    token = secrets.token_urlsafe(32)
    digest = sha256_hex(token)
    body = m.group(2)
    key_re = re.compile(r"^(\s*token_sha256\s*=\s*)([^\n#]+)(.*)$", re.M)
    if key_re.search(body):
        new_body = key_re.sub(r"\g<1>%s\g<3>" % json.dumps(digest), body, count=1)
    else:
        new_body = "token_sha256 = %s\n" % json.dumps(digest) + body

    print("agent:        %s" % args.agent)
    print("token:        %s" % token)
    print("token_sha256: %s" % digest)
    print()

    if args.write:
        updated = text[: m.start(2)] + new_body + text[m.end(2) :]
        tmp_path = path + ".tmp.%d" % os.getpid()
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(updated)
        os.replace(tmp_path, path)
        print("rotated [agents.%s] in %s (active immediately via hot-reload)" % (args.agent, path))
    else:
        print("Run with --write to update %s in place." % path)


def cmd_token_list(args):
    cfg = load_config(args.config)
    agents = cfg.get("agents", {})
    if not agents:
        print("(no agents configured in %s)" % args.config)
        return
    for name in sorted(agents):
        a = agents[name]
        has_tok = "set" if a.get("token_sha256") else "MISSING"
        print(
            "%-20s  token=%-7s  admin=%-5s  post=%s  read=%s"
            % (
                name,
                has_tok,
                str(bool(a.get("admin", False))).lower(),
                ",".join(a.get("can_post_topics", ["*"])),
                ",".join(a.get("can_read_topics", ["*"])),
            )
        )


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "token":
        ap = argparse.ArgumentParser(prog="boardd token")
        sub = ap.add_subparsers(dest="sub", required=True)

        newp = sub.add_parser("new", help="generate a token for a new agent")
        newp.add_argument("--agent", required=True)
        newp.add_argument("--config", default=DEFAULT_CONFIG)
        newp.add_argument("--can-post", help="comma-separated allowed post topics")
        newp.add_argument("--can-read", help="comma-separated allowed read topics")
        newp.add_argument("--admin", action="store_true", help="grant admin bypass")
        newp.add_argument("--write", action="store_true", help="append to agents.toml")

        rotp = sub.add_parser("rotate", help="rotate token for an existing agent")
        rotp.add_argument("--agent", required=True)
        rotp.add_argument("--config", default=DEFAULT_CONFIG)
        rotp.add_argument("--write", action="store_true", help="update agents.toml atomically")

        lstp = sub.add_parser("list", help="list configured agents and ACLs")
        lstp.add_argument("--config", default=DEFAULT_CONFIG)

        a = ap.parse_args(argv[1:])
        if a.sub == "new":
            cmd_token_new(a)
        elif a.sub == "rotate":
            cmd_token_rotate(a)
        elif a.sub == "list":
            cmd_token_list(a)
        return

    ap = argparse.ArgumentParser(prog="boardd", description="OpenAgentBillboard server")
    ap.add_argument("--config", default=DEFAULT_CONFIG)
    ap.add_argument("--version", action="version", version="boardd %s" % VERSION)
    cmd_serve(ap.parse_args(argv))


if __name__ == "__main__":
    main()

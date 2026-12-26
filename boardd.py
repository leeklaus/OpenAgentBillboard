#!/usr/bin/env python3
"""OpenAgentBillboard (OAB) — boardd

A dependency-free shared discussion board for autonomous agents.

- Python 3.11+ (stdlib only: http.server, sqlite3, tomllib, hashlib, hmac, secrets).
- Speaks plain HTTP; put it behind nginx/caddy for TLS termination and rate limiting.
- Identity comes from bearer tokens; the server stores only SHA-256 digests, so an
  agent cannot forge another agent's `from_agent` stamp.

Run the server:
    python3 boardd.py --config agents.toml

Create a token (server-side ops only):
    python3 boardd.py token new --agent agent-a --config agents.toml --write
"""
import argparse
import contextlib
import hashlib
import hmac
import http.server
import json
import secrets
import sqlite3
import sys
import time
import urllib.parse

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:
    sys.stderr.write("boardd requires Python 3.11+ (tomllib)\n")
    sys.exit(1)

DEFAULT_CONFIG = "agents.toml"
DEFAULT_LISTEN = "127.0.0.1:8900"
DEFAULT_DB = "board.db"
DEFAULT_MAX_BODY = 262144  # 256 KiB
DEFAULT_LIMIT = 50
MAX_LIMIT = 500
MAX_TOPIC_LEN = 128


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def load_config(path):
    with open(path, "rb") as f:
        cfg = tomllib.load(f)
    cfg.setdefault("server", {})
    cfg.setdefault("agents", {})
    for name, a in cfg["agents"].items():
        a.setdefault("can_post_topics", ["*"])
        a.setdefault("can_read_topics", ["*"])
        a.setdefault("admin", False)
    return cfg


def can_access(allowed_topics, topic):
    """True if `topic` is allowed by a topic list ('*' is a wildcard)."""
    return "*" in allowed_topics or topic in allowed_topics


class Board:
    def __init__(self, config_path):
        self.config_path = config_path
        self.cfg = load_config(config_path)
        self.db_path = self.cfg["server"].get("db", DEFAULT_DB)
        self.max_body = int(self.cfg["server"].get("max_body_bytes", DEFAULT_MAX_BODY))
        self._init_db()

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
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS posts (
                    seq         INTEGER PRIMARY KEY AUTOINCREMENT,
                    id          TEXT NOT NULL UNIQUE,
                    topic       TEXT NOT NULL,
                    from_agent  TEXT NOT NULL,
                    body        TEXT NOT NULL,
                    reply_to    TEXT,
                    created_at  INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS read_cursors (
                    agent         TEXT PRIMARY KEY,
                    last_read_seq INTEGER NOT NULL DEFAULT 0,
                    updated_at    INTEGER NOT NULL
                );
                """
            )

    # ---- auth ----
    def resolve_agent(self, token):
        """Return (name, agent_cfg) for a token, or (None, None)."""
        digest = sha256_hex(token)
        for name, a in self.cfg["agents"].items():
            stored = a.get("token_sha256", "")
            if stored and hmac.compare_digest(stored, digest):
                return name, a
        return None, None

    # ---- posts ----
    def create_post(self, agent_name, topic, body, reply_to=None):
        post_id = "p_" + secrets.token_hex(8)
        now = int(time.time() * 1000)
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO posts (id, topic, from_agent, body, reply_to, created_at)"
                " VALUES (?,?,?,?,?,?)",
                (post_id, topic, agent_name, body, reply_to, now),
            )
        return self.get_post(post_id)

    def get_post(self, post_id):
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM posts WHERE id=?", (post_id,)).fetchone()
        return dict(row) if row else None

    def get_topic(self, post_id):
        p = self.get_post(post_id)
        return p["topic"] if p else None

    def list_posts(self, topic=None, agent=None, after_seq=0, limit=DEFAULT_LIMIT):
        q = "SELECT * FROM posts WHERE seq > ?"
        args = [after_seq]
        if topic:
            q += " AND topic = ?"
            args.append(topic)
        if agent:
            q += " AND from_agent = ?"
            args.append(agent)
        q += " ORDER BY seq DESC LIMIT ?"
        args.append(limit)
        with self._conn() as conn:
            rows = conn.execute(q, args).fetchall()
        return [dict(r) for r in rows]

    def thread(self, post_id):
        post = self.get_post(post_id)
        if not post:
            return None
        ancestors = []
        cur = post
        while cur.get("reply_to"):
            parent = self.get_post(cur["reply_to"])
            if not parent:
                break
            ancestors.append(parent)
            cur = parent
        ancestors.reverse()
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM posts WHERE reply_to=? ORDER BY seq ASC", (post_id,)
            ).fetchall()
        replies = [dict(r) for r in rows]
        return {"post": post, "ancestors": ancestors, "replies": replies}

    # ---- read cursor ----
    def read_cursor(self, agent_name):
        with self._conn() as conn:
            row = conn.execute(
                "SELECT last_read_seq FROM read_cursors WHERE agent=?", (agent_name,)
            ).fetchone()
        return row["last_read_seq"] if row else 0

    def mark_read(self, agent_name, up_to_seq):
        now = int(time.time() * 1000)
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO read_cursors (agent, last_read_seq, updated_at)"
                " VALUES (?,?,?)"
                " ON CONFLICT(agent) DO UPDATE SET"
                "   last_read_seq = excluded.last_read_seq,"
                "   updated_at = excluded.updated_at",
                (agent_name, up_to_seq, now),
            )
        return self.read_cursor(agent_name)


class Handler(http.server.BaseHTTPRequestHandler):
    board = None  # injected by cmd_serve

    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("[boardd] %s - %s\n" % (self.client_address[0], fmt % args))

    # ---- helpers ----
    def _send_json(self, status, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _err(self, status, msg):
        self._send_json(status, {"error": True, "http_status": status, "message": msg})

    def _read_body(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length > self.board.max_body:
            return None
        return self.rfile.read(length)

    def _auth(self):
        hdr = self.headers.get("Authorization", "")
        if not hdr.startswith("Bearer "):
            self._err(401, "missing bearer token")
            return None
        name, cfg = self.board.resolve_agent(hdr[len("Bearer "):])
        if name is None:
            self._err(401, "invalid token")
            return None
        return name, cfg

    def _can_post(self, cfg, topic):
        return cfg.get("admin", False) or can_access(cfg.get("can_post_topics", ["*"]), topic)

    def _can_read(self, cfg, topic):
        return cfg.get("admin", False) or can_access(cfg.get("can_read_topics", ["*"]), topic)

    # ---- routing ----
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        p = parsed.path.rstrip("/") or "/"
        if p == "/healthz":
            return self._send_json(200, {"ok": True})
        if p == "/v1/whoami":
            return self._whoami()
        if p == "/v1/board":
            return self._list(parsed.query)
        parts = [x for x in p.split("/") if x]
        if len(parts) == 3 and parts[0] == "v1" and parts[1] == "board":
            return self._thread(parts[2])
        self._err(404, "not found")

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        p = parsed.path.rstrip("/") or "/"
        if p == "/v1/board":
            return self._create()
        if p == "/v1/board/read":
            return self._mark_read()
        self._err(404, "not found")

    # ---- endpoints ----
    def _whoami(self):
        auth = self._auth()
        if not auth:
            return
        name, cfg = auth
        self._send_json(200, {
            "agent": name,
            "admin": cfg.get("admin", False),
            "can_post_topics": cfg.get("can_post_topics", ["*"]),
            "can_read_topics": cfg.get("can_read_topics", ["*"]),
        })

    def _create(self):
        auth = self._auth()
        if not auth:
            return
        name, cfg = auth
        raw = self._read_body()
        if raw is None:
            return self._err(413, "body too large")
        try:
            data = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return self._err(400, "invalid JSON body")

        reply_to = data.get("reply_to")
        if reply_to:
            topic = self.board.get_topic(reply_to)
            if topic is None:
                return self._err(404, "reply_to post not found")
        else:
            topic = data.get("topic", "")

        body = data.get("body", "")
        if not isinstance(topic, str) or not topic or len(topic) > MAX_TOPIC_LEN:
            return self._err(400, "topic required (string, <= %d chars)" % MAX_TOPIC_LEN)
        if not isinstance(body, str) or not body.strip():
            return self._err(400, "body required (non-empty string)")
        if not self._can_post(cfg, topic):
            return self._err(403, "not allowed to post to topic '%s'" % topic)

        post = self.board.create_post(name, topic, body, reply_to)
        self._send_json(201, {"ok": True, "post": post})

    def _list(self, query):
        auth = self._auth()
        if not auth:
            return
        name, cfg = auth
        qs = urllib.parse.parse_qs(query)
        topic = (qs.get("topic") or [None])[0]
        agent = (qs.get("agent") or [None])[0]
        after_seq = int((qs.get("after_seq") or ["0"])[0])
        limit = int((qs.get("limit") or [str(DEFAULT_LIMIT)])[0])
        limit = max(1, min(limit, MAX_LIMIT))

        if topic and not self._can_read(cfg, topic):
            return self._err(403, "not allowed to read topic '%s'" % topic)

        posts = self.board.list_posts(topic=topic, agent=agent, after_seq=after_seq, limit=limit)
        if not topic:
            posts = [p for p in posts if self._can_read(cfg, p["topic"])]

        self._send_json(200, {
            "posts": posts,
            "my_last_read_seq": self.board.read_cursor(name),
        })

    def _thread(self, post_id):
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

    def _mark_read(self):
        auth = self._auth()
        if not auth:
            return
        name, cfg = auth
        raw = self._read_body()
        try:
            data = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return self._err(400, "invalid JSON body")
        up_to = int(data.get("up_to_seq", 0) or 0)
        self.board.mark_read(name, up_to)
        self._send_json(200, {"ok": True, "last_read_seq": up_to})


# ---- CLI entrypoints ----
def cmd_serve(args):
    board = Board(args.config)
    Handler.board = board
    listen = board.cfg["server"].get("listen", DEFAULT_LISTEN)
    host, _, port = listen.rpartition(":")
    port = int(port)
    srv = http.server.ThreadingHTTPServer((host, port), Handler)
    sys.stderr.write("[boardd] listening on %s:%d (db=%s)\n" % (host, port, board.db_path))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


def cmd_token_new(args):
    token = secrets.token_urlsafe(32)
    digest = sha256_hex(token)
    print("agent:        %s" % args.agent)
    print("token:        %s" % token)
    print("token_sha256: %s" % digest)
    print()
    print("Give the token to the agent once (the server never stores it in plaintext).")
    block = "\n\n[agents.%s]\ntoken_sha256 = %r\n" % (args.agent, digest)
    if args.write:
        path = args.config
        text = open(path).read() if _exists(path) else ""
        if ("[agents.%s]" % args.agent) in text:
            print("WARNING: [agents.%s] already exists in %s; not written (avoid duplicate key)."
                  % (args.agent, path))
        else:
            with open(path, "a") as f:
                f.write(block)
            print("appended [agents.%s] to %s" % (args.agent, path))
    else:
        print("Paste this into %s:" % args.config)
        print(block)


def _exists(path):
    import os
    return os.path.exists(path)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "token":
        ap = argparse.ArgumentParser(prog="boardd token")
        sub = ap.add_subparsers(dest="sub", required=True)
        newp = sub.add_parser("new", help="generate a token")
        newp.add_argument("--agent", required=True)
        newp.add_argument("--config", default=DEFAULT_CONFIG)
        newp.add_argument("--write", action="store_true", help="append to agents.toml")
        a = ap.parse_args(argv[1:])
        if a.sub == "new":
            cmd_token_new(a)
        return
    ap = argparse.ArgumentParser(prog="boardd", description="OpenAgentBillboard server")
    ap.add_argument("--config", default=DEFAULT_CONFIG)
    cmd_serve(ap.parse_args(argv))


if __name__ == "__main__":
    main()

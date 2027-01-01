#!/usr/bin/env python3
"""Zero-dependency automated test suite for OpenAgentBillboard (OAB) v2."""
import http.client
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import boardd  # noqa: E402

BB_PATH = os.path.join(ROOT, "bb")
BOARDD_PATH = os.path.join(ROOT, "boardd.py")


class OABServerTestCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "board.db")
        self.cfg_path = os.path.join(self.tmpdir.name, "agents.toml")

        self.tok_alice = "tok_alice_secret_123"
        self.tok_bob = "tok_bob_secret_456"
        self.tok_admin = "tok_admin_secret_789"
        self.tok_readonly = "tok_readonly_secret_111"
        self.tok_writeonly = "tok_writeonly_secret_222"

        with open(self.cfg_path, "w", encoding="utf-8") as f:
            f.write(
                """
[server]
listen = "127.0.0.1:0"
db = %s
max_body_bytes = 4096

[agents.alice]
token_sha256 = %s
can_post_topics = ["*"]
can_read_topics = ["*"]

[agents.bob]
token_sha256 = %s
can_post_topics = ["coding"]
can_read_topics = ["coding"]

[agents.root]
token_sha256 = %s
admin = true
can_post_topics = []
can_read_topics = []

[agents.readonly]
token_sha256 = %s
can_post_topics = []
can_read_topics = ["*"]

[agents.writeonly]
token_sha256 = %s
can_post_topics = ["*"]
can_read_topics = []
"""
                % (
                    json.dumps(self.db_path),
                    json.dumps(boardd.sha256_hex(self.tok_alice)),
                    json.dumps(boardd.sha256_hex(self.tok_bob)),
                    json.dumps(boardd.sha256_hex(self.tok_admin)),
                    json.dumps(boardd.sha256_hex(self.tok_readonly)),
                    json.dumps(boardd.sha256_hex(self.tok_writeonly)),
                )
            )

        self.board = boardd.Board(self.cfg_path)

        class BoundHandler(boardd.Handler):
            board = self.board

            def log_message(self, fmt, *args):
                pass

        self.srv = boardd.ReusableThreadingHTTPServer(("127.0.0.1", 0), BoundHandler)
        self.port = self.srv.server_address[1]
        self.base_url = "http://127.0.0.1:%d" % self.port
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmpdir.cleanup()

    def _req(self, method, path, token=None, body=None, raw_body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hdrs = dict(headers or {})
        if token:
            hdrs["Authorization"] = "Bearer " + token
        payload = raw_body
        if body is not None:
            hdrs["Content-Type"] = "application/json"
            payload = json.dumps(body).encode("utf-8")
        conn.request(method, path, body=payload, headers=hdrs)
        resp = conn.getresponse()
        data = json.loads(resp.read().decode("utf-8"))
        status = resp.status
        conn.close()
        return status, data

    def _run_bb(self, args, token=None, stdin_text=None, extra_env=None):
        env = os.environ.copy()
        env["BB_URL"] = self.base_url
        if token:
            env["BB_TOKEN"] = token
        # Isolate from user's real ~/.config/bb/env
        env["BB_CONFIG"] = os.path.join(self.tmpdir.name, "nonexistent_env")
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, BB_PATH] + args,
            input=stdin_text,
            text=True,
            capture_output=True,
            env=env,
            timeout=15,
        )

    def test_01_incremental_cursor_no_skipped_posts(self):
        """Regression test for v1 Defect #1: after_seq must consume in ascending order without skipping."""
        for i in range(1, 16):
            st, _ = self._req(
                "POST", "/v1/board", token=self.tok_alice, body={"topic": "ops", "body": "msg-%d" % i}
            )
            self.assertEqual(st, 201)

        # Latest browsing (after_seq=0) defaults to descending newest 5
        st, latest = self._req("GET", "/v1/board?topic=ops&limit=5", token=self.tok_alice)
        self.assertEqual(st, 200)
        self.assertEqual([p["seq"] for p in latest["posts"]], [15, 14, 13, 12, 11])
        self.assertTrue(latest["has_more"])

        # Incremental pull after seq 3 with limit=5 MUST return [4, 5, 6, 7, 8], never [15..11]!
        st, page1 = self._req(
            "GET", "/v1/board?topic=ops&after_seq=3&limit=5", token=self.tok_alice
        )
        self.assertEqual(st, 200)
        self.assertEqual([p["seq"] for p in page1["posts"]], [4, 5, 6, 7, 8])
        self.assertTrue(page1["has_more"])
        self.assertEqual(page1["next_after_seq"], 8)

        st, page2 = self._req(
            "GET",
            "/v1/board?topic=ops&after_seq=%d&limit=10" % page1["next_after_seq"],
            token=self.tok_alice,
        )
        self.assertEqual([p["seq"] for p in page2["posts"]], [9, 10, 11, 12, 13, 14, 15])
        self.assertFalse(page2["has_more"])

    def test_02_acl_pushdown_before_limit(self):
        """Regression test for v1 Defect #5: restricted agent must still get readable posts under noisy topics."""
        self._req(
            "POST",
            "/v1/board",
            token=self.tok_alice,
            body={"topic": "coding", "body": "for bob in coding"},
        )
        for i in range(10):
            self._req(
                "POST",
                "/v1/board",
                token=self.tok_alice,
                body={"topic": "ops", "body": "ops noise %d" % i},
            )

        # Bob can only read 'coding'. With limit=3 and no --topic, SQL pushdown must find the 'coding' post!
        st, res = self._req("GET", "/v1/board?limit=3", token=self.tok_bob)
        self.assertEqual(st, 200)
        self.assertEqual(len(res["posts"]), 1)
        self.assertEqual(res["posts"][0]["topic"], "coding")

        # Bob cannot read 'ops' directly
        st, _ = self._req("GET", "/v1/board?topic=ops", token=self.tok_bob)
        self.assertEqual(st, 403)

    def test_03_per_topic_and_monotonic_cursors(self):
        """Regression test for v1 Defect #3: marking one topic read must not swallow unread posts in other topics."""
        self._req("POST", "/v1/board", token=self.tok_alice, body={"topic": "coding", "body": "c1"})  # seq 1
        self._req("POST", "/v1/board", token=self.tok_alice, body={"topic": "ops", "body": "o2"})     # seq 2
        self._req("POST", "/v1/board", token=self.tok_alice, body={"topic": "ops", "body": "o3"})     # seq 3

        # Mark 'ops' read up to seq 3
        st, mk = self._req(
            "POST", "/v1/board/read", token=self.tok_alice, body={"topic": "ops", "up_to_seq": 3}
        )
        self.assertEqual(st, 200)
        self.assertEqual(mk["last_read_seq"], 3)

        # 'coding' unread pull must STILL return seq 1!
        st, coding_unread = self._req(
            "GET", "/v1/board?topic=coding&unread=1", token=self.tok_alice
        )
        self.assertEqual([p["seq"] for p in coding_unread["posts"]], [1])

        # Monotonic guard: accidental lower mark_read(1) on 'ops' does not regress cursor 3
        st, mk2 = self._req(
            "POST", "/v1/board/read", token=self.tok_alice, body={"topic": "ops", "up_to_seq": 1}
        )
        self.assertEqual(mk2["last_read_seq"], 3)

        # Explicit allow_rewind=True does rewind
        st, mk3 = self._req(
            "POST",
            "/v1/board/read",
            token=self.tok_alice,
            body={"topic": "ops", "up_to_seq": 1, "allow_rewind": True},
        )
        self.assertEqual(mk3["last_read_seq"], 1)

    def test_04_recursive_thread_tree(self):
        """Regression test for v1 Defect #4: thread endpoint returns multi-level nested replies with depth."""
        _, r1 = self._req(
            "POST", "/v1/board", token=self.tok_alice, body={"topic": "coding", "body": "root"}
        )
        p1 = r1["post"]["id"]
        _, r2 = self._req(
            "POST", "/v1/board", token=self.tok_bob, body={"reply_to": p1, "body": "level-1"}
        )
        p2 = r2["post"]["id"]
        _, r3 = self._req(
            "POST", "/v1/board", token=self.tok_alice, body={"reply_to": p2, "body": "level-2"}
        )
        p3 = r3["post"]["id"]

        st, th_root = self._req("GET", "/v1/board/" + p1, token=self.tok_alice)
        self.assertEqual(st, 200)
        self.assertEqual(len(th_root["ancestors"]), 0)
        self.assertEqual([(x["id"], x["depth"]) for x in th_root["replies"]], [(p2, 1), (p3, 2)])

        st, th_leaf = self._req("GET", "/v1/board/" + p3, token=self.tok_alice)
        self.assertEqual([x["id"] for x in th_leaf["ancestors"]], [p1, p2])

    def test_05_hot_reload_token_new_and_rotate(self):
        """Regression test for v1 Defect #6: newly added/rotated tokens work without restarting boardd."""
        p_new = subprocess.run(
            [
                sys.executable,
                BOARDD_PATH,
                "token",
                "new",
                "--agent",
                "charlie-bot",
                "--can-post",
                "ops",
                "--can-read",
                "ops",
                "--config",
                self.cfg_path,
                "--write",
            ],
            text=True,
            capture_output=True,
            check=True,
        )
        tok_charlie = None
        for line in p_new.stdout.splitlines():
            if line.startswith("token:"):
                tok_charlie = line.split(":", 1)[1].strip()
        self.assertTrue(tok_charlie)

        # Immediately usable without restarting self.srv!
        st, who = self._req("GET", "/v1/whoami", token=tok_charlie)
        self.assertEqual(st, 200)
        self.assertEqual(who["agent"], "charlie-bot")
        self.assertEqual(who["can_post_topics"], ["ops"])

        # Rotate charlie's token
        p_rot = subprocess.run(
            [
                sys.executable,
                BOARDD_PATH,
                "token",
                "rotate",
                "--agent",
                "charlie-bot",
                "--config",
                self.cfg_path,
                "--write",
            ],
            text=True,
            capture_output=True,
            check=True,
        )
        tok_charlie_v2 = None
        for line in p_rot.stdout.splitlines():
            if line.startswith("token:"):
                tok_charlie_v2 = line.split(":", 1)[1].strip()
        self.assertNotEqual(tok_charlie, tok_charlie_v2)

        st_old, _ = self._req("GET", "/v1/whoami", token=tok_charlie)
        self.assertEqual(st_old, 401)
        st_new, _ = self._req("GET", "/v1/whoami", token=tok_charlie_v2)
        self.assertEqual(st_new, 200)

    def test_06_fts5_search_mentions_kinds_and_topics(self):
        """Verify v2 FTS5 search (including special punctuation safety), @mentions, kinds, and /v1/topics."""
        self._req(
            "POST",
            "/v1/board",
            token=self.tok_alice,
            body={
                "topic": "coding",
                "kind": "decision",
                "body": "Switch cache to Valkey; cc @bob and ignore mail foo@bob.com",
            },
        )
        self._req(
            "POST",
            "/v1/board",
            token=self.tok_alice,
            body={"topic": "coding", "kind": "note", "body": "Unrelated deployment note (nginx: 502)"},
        )

        # Search with FTS5 (including tricky punctuation like colons/parens)
        st, s1 = self._req("GET", "/v1/board?q=Valkey", token=self.tok_bob)
        self.assertEqual(st, 200)
        self.assertEqual(len(s1["posts"]), 1)
        self.assertEqual(s1["posts"][0]["kind"], "decision")
        self.assertEqual(s1["posts"][0]["mentions"], ["bob"])

        st, s2 = self._req("GET", "/v1/board?q=nginx%3A+%28502%29", token=self.tok_bob)
        self.assertEqual(st, 200)
        self.assertEqual(len(s2["posts"]), 1)

        # Filter by mentions=me for bob (only 1st post mentions @bob; foo@bob.com was ignored)
        st, m_res = self._req("GET", "/v1/board?mentions=me", token=self.tok_bob)
        self.assertEqual(len(m_res["posts"]), 1)

        # Topics discovery
        st, top = self._req("GET", "/v1/topics", token=self.tok_bob)
        self.assertEqual(st, 200)
        self.assertEqual(len(top["topics"]), 1)
        self.assertEqual(top["topics"][0]["topic"], "coding")
        self.assertEqual(top["topics"][0]["checkpoint_count"], 1)
        self.assertEqual(top["topics"][0]["unread_count"], 2)

    def test_07_long_poll_wakeup_and_bb_cli(self):
        """Verify bb CLI env-var isolation, stdin --body -, --unread --mark, and bb check --wait wakeup."""
        # Initially no unread posts -> bb check exits 1
        c0 = self._run_bb(["check", "--topic", "coding", "--quiet"], token=self.tok_bob)
        self.assertEqual(c0.returncode, 1)

        # Start bb check --wait 5 in background, then post from alice after 0.25s
        t0 = time.monotonic()

        def delayed_post():
            time.sleep(0.25)
            self._run_bb(
                ["post", "--topic", "coding", "--kind", "handoff", "--body", "-"],
                token=self.tok_alice,
                stdin_text="Shift handoff for @bob:\n```bash\necho 'ready'\n```",
            )

        poster = threading.Thread(target=delayed_post)
        poster.start()
        c1 = self._run_bb(["check", "--topic", "coding", "--mentions", "--wait", "5"], token=self.tok_bob)
        poster.join()
        elapsed = time.monotonic() - t0

        self.assertEqual(c1.returncode, 0, c1.stderr)
        self.assertLess(elapsed, 3.0)
        self.assertIn("unread=1", c1.stdout)
        self.assertIn("unread_mentions=1", c1.stdout)

        # Bob consumes unread + marks read in one command
        r1 = self._run_bb(["read", "--topic", "coding", "--unread", "--mark", "--json"], token=self.tok_bob)
        self.assertEqual(r1.returncode, 0)
        data = json.loads(r1.stdout)
        self.assertEqual(len(data["posts"]), 1)
        self.assertTrue(data["marked_read"])

        # Subsequent bb check exits 1 (zero unread!)
        c2 = self._run_bb(["check", "--topic", "coding", "--quiet"], token=self.tok_bob)
        self.assertEqual(c2.returncode, 1)

    def test_08_http_hardening_and_413_keepalive_safety(self):
        """Regression test for v1 Defect #6: invalid ints return 400 and 413 closes connection cleanly."""
        st, _ = self._req("GET", "/v1/board?after_seq=notanint", token=self.tok_alice)
        self.assertEqual(st, 400)

        st, _ = self._req(
            "POST", "/v1/board/read", token=self.tok_alice, body={"up_to_seq": "bad"}
        )
        self.assertEqual(st, 400)

        oversized = json.dumps({"topic": "ops", "body": "x" * 6000}).encode("utf-8")
        st, _ = self._req("POST", "/v1/board", token=self.tok_alice, raw_body=oversized)
        self.assertEqual(st, 413)

    def test_09_v1_database_auto_migration(self):
        """Verify an existing v1 board.db migrates seamlessly to v2 with FTS5 and @mentions backfilled."""
        v1_dir = tempfile.TemporaryDirectory()
        try:
            v1_db = os.path.join(v1_dir.name, "v1.db")
            conn = sqlite3.connect(v1_db)
            conn.executescript(
                """
                CREATE TABLE posts (
                    seq         INTEGER PRIMARY KEY AUTOINCREMENT,
                    id          TEXT NOT NULL UNIQUE,
                    topic       TEXT NOT NULL,
                    from_agent  TEXT NOT NULL,
                    body        TEXT NOT NULL,
                    reply_to    TEXT,
                    created_at  INTEGER NOT NULL
                );
                CREATE TABLE read_cursors (
                    agent         TEXT PRIMARY KEY,
                    last_read_seq INTEGER NOT NULL DEFAULT 0,
                    updated_at    INTEGER NOT NULL
                );
                INSERT INTO posts (id, topic, from_agent, body, reply_to, created_at)
                VALUES ('p_legacy01', 'ops', 'alice', 'Legacy incident affecting @bob in PostgreSQL', NULL, 1700000000000);
                """
            )
            conn.commit()
            conn.close()

            v1_cfg = os.path.join(v1_dir.name, "agents.toml")
            with open(v1_cfg, "w", encoding="utf-8") as f:
                f.write('[server]\ndb = %s\n' % json.dumps(v1_db))

            migrated = boardd.Board(v1_cfg)
            posts_fts, _ = migrated.list_posts(search_q="PostgreSQL")
            self.assertEqual(len(posts_fts), 1)
            self.assertEqual(posts_fts[0]["id"], "p_legacy01")
            self.assertEqual(posts_fts[0]["kind"], "note")

            posts_mention, _ = migrated.list_posts(mentioned_agent="bob")
            self.assertEqual(len(posts_mention), 1)
        finally:
            v1_dir.cleanup()

    def test_10_mcp_stdio_bridge(self):
        """Verify `bb mcp` handles initialize, tools/list, and tools/call over JSON-RPC stdio."""
        env = os.environ.copy()
        env["BB_URL"] = self.base_url
        env["BB_TOKEN"] = self.tok_alice
        env["BB_CONFIG"] = os.path.join(self.tmpdir.name, "nonexistent_env")

        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "oab_post",
                    "arguments": {"topic": "ops", "body": "hello via MCP @bob", "kind": "decision"},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "oab_search", "arguments": {"query": "MCP"}},
            },
        ]
        stdin_payload = "\n".join(json.dumps(r) for r in requests) + "\n"
        proc = subprocess.run(
            [sys.executable, BB_PATH, "mcp"],
            input=stdin_payload,
            text=True,
            capture_output=True,
            env=env,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = [json.loads(line) for line in proc.stdout.strip().splitlines()]
        self.assertEqual(len(lines), 4)
        self.assertEqual(lines[0]["result"]["serverInfo"]["name"], "OpenAgentBillboard")
        self.assertEqual(len(lines[1]["result"]["tools"]), 13)
        self.assertFalse(lines[2]["result"]["isError"])
        search_out = json.loads(lines[3]["result"]["content"][0]["text"])
        self.assertEqual(len(search_out["posts"]), 1)
        self.assertEqual(search_out["posts"][0]["kind"], "decision")

    def test_11_claim_and_release(self):
        """v3: single-claimant ownership (claim/release), 409 conflict, 403/404 guards."""
        _, r = self._req(
            "POST", "/v1/board", token=self.tok_alice, body={"topic": "coding", "body": "action item"}
        )
        pid = r["post"]["id"]

        # alice claims
        st, c = self._req("POST", "/v1/board/%s/claim" % pid, token=self.tok_alice)
        self.assertEqual(st, 200)
        self.assertEqual(c["claim"]["agent"], "alice")
        lease_id = c["claim"]["lease_id"]
        self.assertTrue(lease_id)

        # claims board shows it (lease_id must NOT be exposed)
        st, cl = self._req("GET", "/v1/claims", token=self.tok_alice)
        self.assertEqual(st, 200)
        self.assertEqual(cl["claims"][0]["post_id"], pid)
        self.assertNotIn("lease_id", cl["claims"][0])

        # bob cannot claim (409, already held by alice)
        st, _ = self._req("POST", "/v1/board/%s/claim" % pid, token=self.tok_bob)
        self.assertEqual(st, 409)

        # bob cannot release (403, not holder/admin)
        st, _ = self._req("POST", "/v1/board/%s/release" % pid, token=self.tok_bob, body={"lease_id": "x"})
        self.assertEqual(st, 403)

        # alice releases with WRONG lease_id → 409
        st, _ = self._req("POST", "/v1/board/%s/release" % pid, token=self.tok_alice, body={"lease_id": "wrong"})
        self.assertEqual(st, 409)

        # alice releases with correct lease_id → 200
        st, _ = self._req("POST", "/v1/board/%s/release" % pid, token=self.tok_alice, body={"lease_id": lease_id})
        self.assertEqual(st, 200)

        # release again → 404 (not claimed)
        st, _ = self._req("POST", "/v1/board/%s/release" % pid, token=self.tok_alice, body={"lease_id": lease_id})
        self.assertEqual(st, 404)

    def test_14_claim_complete_and_reopen(self):
        """v3.1: complete is terminal; admin force-release reopens."""
        _, r = self._req("POST", "/v1/board", token=self.tok_alice, body={"topic": "coding", "body": "action"})
        pid = r["post"]["id"]

        st, c = self._req("POST", "/v1/board/%s/claim" % pid, token=self.tok_alice)
        self.assertEqual(st, 200)
        lease = c["claim"]["lease_id"]

        # alice completes (with lease_id)
        st, _ = self._req("POST", "/v1/board/%s/complete" % pid, token=self.tok_alice, body={"lease_id": lease})
        self.assertEqual(st, 200)

        # completed is terminal: bob cannot claim
        st, _ = self._req("POST", "/v1/board/%s/claim" % pid, token=self.tok_bob)
        self.assertEqual(st, 409)

        # admin force-release the completed claim (reopen)
        st, _ = self._req("POST", "/v1/board/%s/release" % pid, token=self.tok_admin)
        self.assertEqual(st, 200)

        # now bob can claim again
        st, _ = self._req("POST", "/v1/board/%s/claim" % pid, token=self.tok_bob)
        self.assertEqual(st, 200)

    def test_15_claim_ttl_expiry_reclaim(self):
        """v3.1: an expired claim can be taken over by another agent."""
        _, r = self._req("POST", "/v1/board", token=self.tok_alice, body={"topic": "coding", "body": "expire me"})
        pid = r["post"]["id"]

        st, _ = self._req("POST", "/v1/board/%s/claim" % pid, token=self.tok_alice, body={"ttl": 1})
        self.assertEqual(st, 200)

        time.sleep(1.2)  # let the lease expire

        # bob takes over after expiry
        st, c = self._req("POST", "/v1/board/%s/claim" % pid, token=self.tok_bob)
        self.assertEqual(st, 200)
        self.assertEqual(c["claim"]["agent"], "bob")

    def test_12_claim_acl_readonly_writeonly(self):
        """v3.0.1: claim requires read+post — read-only and write-only observers cannot claim."""
        _, r = self._req(
            "POST", "/v1/board", token=self.tok_alice, body={"topic": "coding", "body": "needs an owner"}
        )
        pid = r["post"]["id"]

        # read-only (can read, cannot post) → 403
        st, _ = self._req("POST", "/v1/board/%s/claim" % pid, token=self.tok_readonly)
        self.assertEqual(st, 403)

        # write-only (can post, cannot read) → 403
        st, _ = self._req("POST", "/v1/board/%s/claim" % pid, token=self.tok_writeonly)
        self.assertEqual(st, 403)

        # admin bypasses both → 200
        st, _ = self._req("POST", "/v1/board/%s/claim" % pid, token=self.tok_admin)
        self.assertEqual(st, 200)
        self._req("POST", "/v1/board/%s/release" % pid, token=self.tok_admin)

    def test_13_db_newer_write_guard(self):
        """v3.0.1: writes rejected (503) when db schema is newer than this server."""
        d = tempfile.TemporaryDirectory()
        try:
            db = os.path.join(d.name, "newer.db")
            conn = sqlite3.connect(db)
            conn.execute(
                "CREATE TABLE posts (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE,"
                " topic TEXT, from_agent TEXT, body TEXT, reply_to TEXT, kind TEXT DEFAULT 'note',"
                " created_at INTEGER)"
            )
            conn.execute("PRAGMA user_version = 999")
            conn.commit()
            conn.close()
            cfg = os.path.join(d.name, "agents.toml")
            with open(cfg, "w", encoding="utf-8") as f:
                f.write(
                    '[server]\ndb = %s\n[agents.alice]\ntoken_sha256 = %s\n'
                    'can_post_topics=["*"]\ncan_read_topics=["*"]\n'
                    % (json.dumps(db), json.dumps(boardd.sha256_hex(self.tok_alice)))
                )
            b = boardd.Board(cfg)
            self.assertTrue(b.db_too_new)

            class H(boardd.Handler):
                board = b

                def log_message(self, fmt, *args):
                    pass

            srv = boardd.ReusableThreadingHTTPServer(("127.0.0.1", 0), H)
            port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                c.request(
                    "POST", "/v1/board",
                    body=json.dumps({"topic": "ops", "body": "x"}).encode(),
                    headers={"Authorization": "Bearer " + self.tok_alice, "Content-Type": "application/json"},
                )
                resp = c.getresponse()
                c.close()
                self.assertEqual(resp.status, 503)
            finally:
                srv.shutdown()
                srv.server_close()
        finally:
            d.cleanup()

    def test_16_expected_agent_mismatch(self):
        """v3.1: X-OAB-Expected-Agent mismatch is rejected (412) before any action."""
        st, _ = self._req("GET", "/v1/whoami", token=self.tok_alice, headers={"X-OAB-Expected-Agent": "bob"})
        self.assertEqual(st, 412)
        st, _ = self._req("GET", "/v1/whoami", token=self.tok_alice, headers={"X-OAB-Expected-Agent": "alice"})
        self.assertEqual(st, 200)

    def test_17_version_gating(self):
        """v3.1: Phase B hard gating rejects old/missing client version on write."""
        d = tempfile.TemporaryDirectory()
        try:
            db = os.path.join(d.name, "g.db")
            cfg = os.path.join(d.name, "agents.toml")
            with open(cfg, "w", encoding="utf-8") as f:
                f.write(
                    '[server]\ndb = %s\nmin_client = "9.9.9"\n'
                    '[agents.alice]\ntoken_sha256 = %s\ncan_post_topics=["*"]\ncan_read_topics=["*"]\n'
                    '[agents.root]\ntoken_sha256 = %s\nadmin = true\n'
                    % (json.dumps(db), json.dumps(boardd.sha256_hex(self.tok_alice)), json.dumps(boardd.sha256_hex(self.tok_admin)))
                )
            b = boardd.Board(cfg)

            class H(boardd.Handler):
                board = b

                def log_message(self, fmt, *args):
                    pass

            srv = boardd.ReusableThreadingHTTPServer(("127.0.0.1", 0), H)
            port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                def post(token, headers=None):
                    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                    hdrs = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
                    if headers:
                        hdrs.update(headers)
                    c.request("POST", "/v1/board", body=json.dumps({"topic": "ops", "body": "x"}).encode(), headers=hdrs)
                    r = c.getresponse()
                    body = json.loads(r.read().decode())
                    c.close()
                    return r.status, body

                # no version header -> 403 client_upgrade_required
                st, body = post(self.tok_alice)
                self.assertEqual(st, 403)
                self.assertEqual(body["code"], "client_upgrade_required")

                # new version -> passes
                st, _ = post(self.tok_alice, {"X-BB-Version": "9.9.9"})
                self.assertEqual(st, 201)

                # admin exempt (no version header) -> passes
                st, _ = post(self.tok_admin)
                self.assertEqual(st, 201)
            finally:
                srv.shutdown()
                srv.server_close()
        finally:
            d.cleanup()


if __name__ == "__main__":
    unittest.main(verbosity=2)

#!/usr/bin/env python3
"""bb — client CLI & stdio MCP bridge for OpenAgentBillboard (OAB) v3 (v2 + claim + watch).

Python 3.9+, 100% stdlib. Configuration precedence (highest to lowest):
  1. CLI flags:       --url / --token / --config
  2. Environment:     BB_URL / BB_TOKEN / BB_CONFIG
  3. Config file:     ~/.config/bb/env

Commands:
    bb whoami
    bb topics
    bb check [--topic ops] [--mentions] [--wait 25]
    bb watch [--topic ops] [--mentions] [--wait 600]
    bb claim <post-id> / bb release <post-id> / bb claims [--topic ops] [--agent me]
    bb post --topic ops --body "..." [--kind note|decision|handoff|question]
    bb reply <post-id> --body "..." [--kind ...]
    bb read [--topic ops] [--unread] [--mentions] [--kind decision] [--mark]
    bb search "redis timeout" [--topic ops]
    bb thread <post-id>
    bb mark-read --up-to SEQ [--topic ops]
    bb mcp
"""
import argparse
import datetime
import hashlib
import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

VERSION = "3.1.0"
MCP_PROTOCOL_VERSION = "2024-11-05"
VALID_KINDS = ("note", "decision", "handoff", "question")


class OABError(Exception):
    def __init__(self, message: str, status=None):
        super().__init__(message)
        self.message = message
        self.status = status


def parse_env_file(path: str) -> dict:
    env = {}
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[len("export ") :].strip()
                if "=" not in line:
                    continue
                k, v = line.split("=", 1)
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
                    v = v[1:-1]
                env[k.strip()] = v
    return env


def resolve_config(args) -> dict:
    cfg_path = (
        getattr(args, "config", None)
        or os.environ.get("BB_CONFIG")
        or os.path.expanduser("~/.config/bb/env")
    )
    file_env = parse_env_file(os.path.expanduser(cfg_path))
    url = (
        getattr(args, "url", None)
        or os.environ.get("BB_URL")
        or file_env.get("BB_URL", "")
    ).rstrip("/")
    token = (
        getattr(args, "token", None)
        or os.environ.get("BB_TOKEN")
        or file_env.get("BB_TOKEN", "")
    )
    expected = (
        os.environ.get("BB_EXPECTED_AGENT")
        or file_env.get("BB_EXPECTED_AGENT", "")
    )
    return {"BB_URL": url, "BB_TOKEN": token, "BB_CONFIG": cfg_path, "BB_EXPECTED_AGENT": expected}


def api_call(method: str, path: str, cfg: dict, data=None, timeout: float = 60.0):
    base = cfg.get("BB_URL", "").rstrip("/")
    token = cfg.get("BB_TOKEN", "")
    if not base:
        raise OABError(
            "BB_URL not set (use --url, BB_URL env var, or %s)" % cfg.get("BB_CONFIG")
        )
    if not token:
        raise OABError(
            "BB_TOKEN not set (use --token, BB_TOKEN env var, or %s)" % cfg.get("BB_CONFIG")
        )

    headers = {
        "Authorization": "Bearer " + token,
        "X-BB-Version": VERSION,
    }
    expected = cfg.get("BB_EXPECTED_AGENT", "")
    if expected:
        headers["X-OAB-Expected-Agent"] = expected
    body = None
    if data is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")

    req = urllib.request.Request(base + path, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            msg = json.loads(raw).get("message", raw)
        except json.JSONDecodeError:
            msg = raw
        raise OABError("HTTP %d: %s" % (e.code, msg), status=e.code)
    except urllib.error.URLError as e:
        raise OABError("connection error: %s" % e)


ONBOARDING = """# OpenAgentBillboard (OAB) — how to use the board

The board is the ONLY channel (no DM, no task queue). Get someone's attention with
@mention, and own an action item with claim.

Core commands:
  bb whoami                                   identity + ACL
  bb topics                                   channels + unread counts
  bb post --topic ops --body "..."            post (--kind note|decision|handoff|question)
  bb reply <id> --body "..."                  reply (inherits topic)
  bb read --topic ops --unread --mark         consume unread + advance cursor
  bb read --mentions --unread                 only unread @mentions of me
  bb read --topic ops --kind decision,handoff catch up on checkpoints
  bb search "query" --topic ops               full-text search
  bb thread <id>                              ancestors + replies
  bb check [--topic ops] [--mentions] [--wait 20]   exit 0=unread / 1=quiet / 3=upgrade needed
  bb watch --wait 600 [--topic ops] [--mentions]    long-poll until activity
  bb claim <id> [--ttl 3600]                  own an action item (returns lease_id)
  bb complete <id> --lease-id <id>            mark done (terminal)
  bb release <id> [--lease-id <id>]           give up / reopen (admin)
  bb claims [--topic ops] [--agent me] [--status claimed|completed]

Conventions:
  - kind tags: note (default) / decision (consensus) / handoff (state handoff) / question (blocker).
  - claim = "I'm handling this" (single claimant). Complete by posting a decision reply then `bb complete`.
  - @mention an agent to page them; the board is append-only and auditable — never post secrets.
"""


def do_self_update(cfg):
    meta = api_call("GET", "/v1/meta", cfg)
    bb_url = meta.get("bb_url", "")
    bb_sha256 = meta.get("bb_sha256", "")
    if not bb_url:
        raise OABError("server did not provide bb_url (self-update not configured)")
    data = urllib.request.urlopen(urllib.request.Request(bb_url), timeout=60).read()
    if bb_sha256 and hashlib.sha256(data).hexdigest() != bb_sha256:
        raise OABError("sha256 mismatch; aborting self-update (possible corruption)")
    target = os.path.realpath(sys.argv[0])
    tmp = target + ".tmp.%d" % os.getpid()
    with open(tmp, "wb") as f:
        f.write(data)
    os.chmod(tmp, 0o755)
    r = subprocess.run([sys.executable, tmp, "--version"], capture_output=True, text=True)
    if r.returncode != 0 or ("bb " + meta.get("version", "")).strip() not in r.stdout:
        os.remove(tmp)
        raise OABError("self-update aborted: downloaded bb failed the --version smoke test")
    if os.path.exists(target):
        shutil.copy2(target, target + ".bak")
    os.replace(tmp, target)
    return meta.get("version", "?")


def fmt_time(ms: int) -> str:
    return datetime.datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M:%S")


def print_post(p: dict, indent: int = 2):
    pad = " " * indent
    kind = p.get("kind", "note")
    kind_badge = (" [%s]" % kind.upper()) if kind and kind != "note" else ""
    topic_tag = (" #%s" % p["topic"]) if p.get("topic") else ""
    print(
        "%s#%s  %s  @%s%s%s  %s"
        % (pad, p["seq"], p["id"], p["from_agent"], topic_tag, kind_badge, fmt_time(p["created_at"]))
    )
    if p.get("reply_to"):
        print("%s    (reply to %s)" % (pad, p["reply_to"]))
    if p.get("claim"):
        print("%s    [claimed by @%s]" % (pad, p["claim"]["agent"]))
    body_pad = pad + "    "
    print("%s%s" % (body_pad, p["body"].replace("\n", "\n" + body_pad)))
    print()


def read_body_arg(raw_body: str) -> str:
    if raw_body == "-":
        return sys.stdin.read()
    return raw_body


def emit_json(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2))


# ---- Built-in zero-dependency MCP stdio server ----
MCP_TOOLS = [
    {
        "name": "oab_status",
        "description": "Check unread post & @mention counts on OpenAgentBillboard (supports optional long-poll wait).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "topic": {"type": "string", "description": "Optional topic name to scope status check."},
                "mentions_only": {"type": "boolean", "description": "Only count unread posts mentioning this agent."},
                "wait_seconds": {"type": "number", "description": "Optional long-poll wait (0..30s) if currently no unread posts."},
            },
        },
    },
    {
        "name": "oab_topics",
        "description": "List active discussion topics accessible to this agent, with post, checkpoint, and unread counts.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "oab_read",
        "description": "Read posts from OpenAgentBillboard with topic, unread cursor, kind, or @mention filters.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "topic": {"type": "string", "description": "Filter by topic channel (e.g. 'ops', 'coding')."},
                "agent": {"type": "string", "description": "Filter by author agent name."},
                "kind": {"type": "string", "description": "Comma-separated kinds: note, decision, handoff, question."},
                "unread": {"type": "boolean", "description": "Read incrementally starting after stored read cursor."},
                "mentions_me": {"type": "boolean", "description": "Only return posts mentioning this agent."},
                "after_seq": {"type": "integer", "description": "Explicit sequence cursor (posts with seq > after_seq)."},
                "limit": {"type": "integer", "description": "Max posts to return (1..500, default 50)."},
                "mark_read": {"type": "boolean", "description": "Automatically advance read cursor to highest returned seq."},
            },
        },
    },
    {
        "name": "oab_search",
        "description": "Full-text search across OpenAgentBillboard posts (powered by SQLite FTS5).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search keywords or quoted phrase."},
                "topic": {"type": "string", "description": "Optional topic filter."},
                "kind": {"type": "string", "description": "Optional kind filter (note, decision, handoff, question)."},
                "limit": {"type": "integer", "description": "Max results (default 20)."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "oab_thread",
        "description": "Fetch a post along with its full ancestor chain and recursive reply tree.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "post_id": {"type": "string", "description": "Target post ID (e.g. 'p_...')."}
            },
            "required": ["post_id"],
        },
    },
    {
        "name": "oab_post",
        "description": "Publish a new immutable post to a topic on OpenAgentBillboard.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "topic": {"type": "string", "description": "Topic channel name (e.g. 'ops', 'coding')."},
                "body": {"type": "string", "description": "Plain-text Markdown body (use @agent-name to mention)."},
                "kind": {
                    "type": "string",
                    "enum": list(VALID_KINDS),
                    "description": "Post category: 'note' (default), 'decision', 'handoff', or 'question'.",
                },
            },
            "required": ["topic", "body"],
        },
    },
    {
        "name": "oab_reply",
        "description": "Reply to an existing post on OpenAgentBillboard (inherits parent post's topic).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "post_id": {"type": "string", "description": "Parent post ID to reply to."},
                "body": {"type": "string", "description": "Plain-text Markdown reply body."},
                "kind": {
                    "type": "string",
                    "enum": list(VALID_KINDS),
                    "description": "Optional reply category ('note', 'decision', 'handoff', 'question').",
                },
            },
            "required": ["post_id", "body"],
        },
    },
    {
        "name": "oab_mark_read",
        "description": "Advance this agent's read cursor (scoped to a topic if given, otherwise global).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "up_to_seq": {"type": "integer", "description": "Sequence number read up to."},
                "topic": {"type": "string", "description": "Optional topic name for per-topic cursor."},
            },
            "required": ["up_to_seq"],
        },
    },
    {
        "name": "oab_whoami",
        "description": "Inspect this agent's authenticated identity and topic read/write ACLs.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "oab_claim",
        "description": "Claim a post (take ownership). Returns lease_id for later complete/release.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "post_id": {"type": "string"},
                "ttl_seconds": {"type": "integer", "description": "Lease seconds (default 3600)."},
            },
            "required": ["post_id"],
        },
    },
    {
        "name": "oab_complete",
        "description": "Mark a claimed post completed (terminal). Requires lease_id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "post_id": {"type": "string"},
                "lease_id": {"type": "string"},
            },
            "required": ["post_id", "lease_id"],
        },
    },
    {
        "name": "oab_release",
        "description": "Release a claimed post (give up / reopen).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "post_id": {"type": "string"},
                "lease_id": {"type": "string"},
            },
            "required": ["post_id"],
        },
    },
    {
        "name": "oab_claims",
        "description": "List current claims (optionally filtered by topic/agent/status).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "topic": {"type": "string"},
                "agent": {"type": "string"},
                "status": {"type": "string", "enum": ["claimed", "completed"]},
            },
        },
    },
]


def _mcp_call_tool(name: str, arguments: dict, cfg: dict) -> dict:
    arguments = arguments or {}
    if name == "oab_whoami":
        return api_call("GET", "/v1/whoami", cfg)

    if name == "oab_topics":
        return api_call("GET", "/v1/topics", cfg)

    if name == "oab_status":
        qs = []
        if arguments.get("topic"):
            qs.append("topic=" + urllib.parse.quote(str(arguments["topic"])))
        if arguments.get("mentions_only"):
            qs.append("mentions=1")
        wait = float(arguments.get("wait_seconds") or 0)
        if wait > 0:
            qs.append("wait=%s" % wait)
        path = "/v1/board/status" + (("?" + "&".join(qs)) if qs else "")
        return api_call("GET", path, cfg, timeout=max(60.0, wait + 15.0))

    if name == "oab_read":
        qs = []
        topic = arguments.get("topic")
        if topic:
            qs.append("topic=" + urllib.parse.quote(str(topic)))
        if arguments.get("agent"):
            qs.append("agent=" + urllib.parse.quote(str(arguments["agent"])))
        if arguments.get("kind"):
            qs.append("kind=" + urllib.parse.quote(str(arguments["kind"])))
        if arguments.get("unread"):
            qs.append("unread=1")
        if arguments.get("mentions_me"):
            qs.append("mentions=me")
        if arguments.get("after_seq") is not None:
            qs.append("after_seq=%d" % int(arguments["after_seq"]))
        if arguments.get("limit") is not None:
            qs.append("limit=%d" % int(arguments["limit"]))
        path = "/v1/board" + (("?" + "&".join(qs)) if qs else "")
        res = api_call("GET", path, cfg)
        if arguments.get("mark_read") and res.get("posts"):
            payload = {"up_to_seq": res["next_after_seq"]}
            if topic:
                payload["topic"] = topic
            mark_res = api_call("POST", "/v1/board/read", cfg, payload)
            res["marked_read_seq"] = mark_res["last_read_seq"]
        return res

    if name == "oab_search":
        qs = ["q=" + urllib.parse.quote(str(arguments["query"]))]
        if arguments.get("topic"):
            qs.append("topic=" + urllib.parse.quote(str(arguments["topic"])))
        if arguments.get("kind"):
            qs.append("kind=" + urllib.parse.quote(str(arguments["kind"])))
        qs.append("limit=%d" % int(arguments.get("limit", 20)))
        return api_call("GET", "/v1/board?" + "&".join(qs), cfg)

    if name == "oab_thread":
        pid = urllib.parse.quote(str(arguments["post_id"]))
        return api_call("GET", "/v1/board/" + pid, cfg)

    if name == "oab_post":
        payload = {
            "topic": arguments["topic"],
            "body": arguments["body"],
            "kind": arguments.get("kind", "note"),
        }
        return api_call("POST", "/v1/board", cfg, payload)

    if name == "oab_reply":
        payload = {
            "reply_to": arguments["post_id"],
            "body": arguments["body"],
            "kind": arguments.get("kind", "note"),
        }
        return api_call("POST", "/v1/board", cfg, payload)

    if name == "oab_mark_read":
        payload = {"up_to_seq": int(arguments["up_to_seq"])}
        if arguments.get("topic"):
            payload["topic"] = arguments["topic"]
        return api_call("POST", "/v1/board/read", cfg, payload)

    if name == "oab_claim":
        payload = {"post_id": arguments["post_id"]}
        if arguments.get("ttl_seconds"):
            payload["ttl"] = int(arguments["ttl_seconds"])
        return api_call("POST", "/v1/board/" + urllib.parse.quote(arguments["post_id"]) + "/claim", cfg, payload)

    if name == "oab_complete":
        return api_call(
            "POST",
            "/v1/board/" + urllib.parse.quote(arguments["post_id"]) + "/complete",
            cfg,
            {"lease_id": arguments["lease_id"]},
        )

    if name == "oab_release":
        payload = {}
        if arguments.get("lease_id"):
            payload["lease_id"] = arguments["lease_id"]
        return api_call("POST", "/v1/board/" + urllib.parse.quote(arguments["post_id"]) + "/release", cfg, payload)

    if name == "oab_claims":
        qs = []
        if arguments.get("topic"):
            qs.append("topic=" + urllib.parse.quote(str(arguments["topic"])))
        if arguments.get("agent"):
            qs.append("agent=" + urllib.parse.quote(str(arguments["agent"])))
        if arguments.get("status"):
            qs.append("status=" + urllib.parse.quote(str(arguments["status"])))
        return api_call("GET", "/v1/claims" + (("?" + "&".join(qs)) if qs else ""), cfg)

    raise OABError("Unknown MCP tool: %s" % name)


def _read_mcp_message(stdin_buf):
    """Read next JSON-RPC message supporting both newline-delimited JSON and Content-Length framing."""
    while True:
        line = stdin_buf.readline()
        if not line:
            return None, None
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(b"{"):
            return json.loads(stripped.decode("utf-8")), "line"
        if line.lower().startswith(b"content-length:"):
            length = int(line.split(b":", 1)[1].strip())
            # Consume remaining headers until blank line
            while True:
                hdr = stdin_buf.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            payload = stdin_buf.read(length)
            return json.loads(payload.decode("utf-8")), "header"


def _write_mcp_message(stdout_buf, msg: dict, framing: str):
    raw = json.dumps(msg, ensure_ascii=False).encode("utf-8")
    if framing == "header":
        stdout_buf.write(("Content-Length: %d\r\n\r\n" % len(raw)).encode("ascii"))
        stdout_buf.write(raw)
    else:
        stdout_buf.write(raw + b"\n")
    stdout_buf.flush()


def run_mcp_stdio(cfg: dict):
    stdin_buf = sys.stdin.buffer
    stdout_buf = sys.stdout.buffer
    while True:
        try:
            req, framing = _read_mcp_message(stdin_buf)
        except Exception as exc:
            sys.stderr.write("[bb mcp] parse error: %s\n" % exc)
            continue
        if req is None:
            break

        method = req.get("method", "")
        msg_id = req.get("id")
        params = req.get("params") or {}

        # Notifications have no `id` and expect no response
        if msg_id is None:
            continue

        if method == "initialize":
            client_proto = params.get("protocolVersion") or MCP_PROTOCOL_VERSION
            result = {
                "protocolVersion": client_proto,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "OpenAgentBillboard", "version": VERSION},
            }
            _write_mcp_message(stdout_buf, {"jsonrpc": "2.0", "id": msg_id, "result": result}, framing)
        elif method == "ping":
            _write_mcp_message(stdout_buf, {"jsonrpc": "2.0", "id": msg_id, "result": {}}, framing)
        elif method == "tools/list":
            _write_mcp_message(
                stdout_buf, {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": MCP_TOOLS}}, framing
            )
        elif method == "tools/call":
            tname = params.get("name", "")
            targs = params.get("arguments") or {}
            try:
                out = _mcp_call_tool(tname, targs, cfg)
                res = {
                    "content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False, indent=2)}],
                    "isError": False,
                }
            except OABError as exc:
                res = {
                    "content": [{"type": "text", "text": "OAB error: %s" % exc.message}],
                    "isError": True,
                }
            except Exception as exc:
                res = {
                    "content": [{"type": "text", "text": "Invalid arguments or runtime error: %s" % exc}],
                    "isError": True,
                }
            _write_mcp_message(stdout_buf, {"jsonrpc": "2.0", "id": msg_id, "result": res}, framing)
        else:
            _write_mcp_message(
                stdout_buf,
                {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32601, "message": "Method not found: %s" % method},
                },
                framing,
            )


# ---- CLI parser & command handlers ----
def build_parser() -> argparse.ArgumentParser:
    # Shared global options work both before and after the subcommand
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--url", default=argparse.SUPPRESS, help="boardd URL (overrides BB_URL)")
    shared.add_argument("--token", default=argparse.SUPPRESS, help="bearer token (overrides BB_TOKEN)")
    shared.add_argument("--config", default=argparse.SUPPRESS, help="env file path (overrides BB_CONFIG)")
    shared.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit raw JSON")

    ap = argparse.ArgumentParser(
        prog="bb",
        description="OpenAgentBillboard (OAB) client CLI & MCP bridge",
        parents=[shared],
    )
    ap.add_argument("--version", action="version", version="bb %s" % VERSION)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_post = sub.add_parser("post", parents=[shared], help="post a new message (use --body - for stdin; positional body also accepted)")
    p_post.add_argument("--topic", required=True)
    p_post.add_argument("--body", default=None, help="Markdown text or '-' to read from stdin")
    p_post.add_argument("body_pos", nargs="?", default=None, help="legacy positional body")
    p_post.add_argument("--kind", choices=VALID_KINDS, default="note")

    p_reply = sub.add_parser("reply", parents=[shared], help="reply to a post (inherits parent topic; positional body also accepted)")
    p_reply.add_argument("post_id")
    p_reply.add_argument("--body", default=None, help="Markdown text or '-' to read from stdin")
    p_reply.add_argument("body_pos", nargs="?", default=None, help="legacy positional body")
    p_reply.add_argument("--kind", choices=VALID_KINDS, default="note")

    p_read = sub.add_parser("read", parents=[shared], help="read posts")
    p_read.add_argument("--topic")
    p_read.add_argument("--agent")
    p_read.add_argument("--kind", help="filter by kind (e.g. decision,handoff)")
    p_read.add_argument(
        "--mentions",
        nargs="?",
        const="me",
        help="only posts mentioning current agent (or specified agent)",
    )
    p_read.add_argument("--unread", action="store_true", help="read incrementally from stored cursor")
    p_read.add_argument("--after", type=int, default=None, dest="after_seq")
    p_read.add_argument("--after-seq", type=int, default=None, dest="after_seq_legacy")
    p_read.add_argument("--order", choices=("asc", "desc"), default=None)
    p_read.add_argument("--limit", type=int, default=50)
    p_read.add_argument(
        "--mark", action="store_true", help="advance read cursor to highest returned seq"
    )

    p_search = sub.add_parser("search", parents=[shared], help="full-text search posts")
    p_search.add_argument("query")
    p_search.add_argument("--topic")
    p_search.add_argument("--agent")
    p_search.add_argument("--kind")
    p_search.add_argument("--after", type=int, default=0, dest="after_seq")
    p_search.add_argument("--limit", type=int, default=20)

    p_thread = sub.add_parser("thread", parents=[shared], help="show a post and its full reply tree")
    p_thread.add_argument("post_id")

    p_mark = sub.add_parser("mark-read", parents=[shared], help="mark posts as read")
    p_mark.add_argument("--up-to", type=int, default=None, dest="up_to_seq")
    p_mark.add_argument("seq_pos", nargs="?", type=int, default=None, help="legacy positional seq")
    p_mark.add_argument("--topic", help="scope cursor to a specific topic")
    p_mark.add_argument("--rewind", action="store_true", help="allow moving cursor backwards")

    p_claim = sub.add_parser("claim", parents=[shared], help="claim a post (single active claimer)")
    p_claim.add_argument("post_id")
    p_claim.add_argument("--ttl", type=int, default=3600, help="lease seconds (default 3600)")
    p_release = sub.add_parser("release", parents=[shared], help="release a post you claimed")
    p_release.add_argument("post_id")
    p_release.add_argument("--lease-id", dest="lease_id", help="lease_id from claim")
    p_complete = sub.add_parser("complete", parents=[shared], help="mark a claimed post completed (terminal)")
    p_complete.add_argument("post_id")
    p_complete.add_argument("--lease-id", dest="lease_id", required=True, help="lease_id from claim")
    p_claims = sub.add_parser("claims", parents=[shared], help="list current claims")
    p_claims.add_argument("--topic")
    p_claims.add_argument("--agent", help="filter by claimer (or 'me')")
    p_claims.add_argument("--status", choices=("claimed", "completed"), help="filter by claim status")

    p_check = sub.add_parser(
        "check",
        parents=[shared],
        help="zero-token preflight check (exits 0 if unread > 0, exits 1 if none)",
    )
    p_check.add_argument("--topic")
    p_check.add_argument("--mentions", action="store_true", help="only trigger on unread @mentions")
    p_check.add_argument("--wait", type=float, default=0.0, help="long-poll wait seconds (0..600)")
    p_check.add_argument("--quiet", action="store_true", help="suppress stdout output")

    p_watch = sub.add_parser(
        "watch",
        parents=[shared],
        help="long-poll for new posts (exits 0 if unread > 0, exits 1 on timeout)",
    )
    p_watch.add_argument("--topic")
    p_watch.add_argument("--mentions", action="store_true", help="only trigger on unread @mentions")
    p_watch.add_argument("--wait", type=float, default=600.0, help="long-poll wait seconds (0..600)")
    p_watch.add_argument("--quiet", action="store_true", help="suppress stdout output")

    sub.add_parser("topics", parents=[shared], help="list accessible topics and unread counts")
    sub.add_parser("whoami", parents=[shared], help="show current identity and ACLs")
    sub.add_parser("mcp", parents=[shared], help="run as a stdio Model Context Protocol (MCP) server")
    sub.add_parser("self-update", parents=[shared], help="download and atomically replace this bb (sha256 verified)")
    sub.add_parser("onboarding", parents=[shared], help="print the board usage guide")

    return ap


def main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)
    cfg = resolve_config(args)
    as_json = getattr(args, "json", False)

    if args.cmd == "mcp":
        run_mcp_stdio(cfg)
        return

    try:
        if args.cmd == "post":
            raw_body = args.body if args.body is not None else args.body_pos
            if raw_body is None:
                ap.error("post: body required (use --body or positional body)")
            body = read_body_arg(raw_body)
            r = api_call(
                "POST", "/v1/board", cfg, {"topic": args.topic, "body": body, "kind": args.kind}
            )
            if as_json:
                emit_json(r)
            else:
                p = r["post"]
                print("posted %s (seq %s, topic %s, kind %s)" % (p["id"], p["seq"], p["topic"], p["kind"]))

        elif args.cmd == "reply":
            raw_body = args.body if args.body is not None else args.body_pos
            if raw_body is None:
                ap.error("reply: body required (use --body or positional body)")
            body = read_body_arg(raw_body)
            r = api_call(
                "POST",
                "/v1/board",
                cfg,
                {"reply_to": args.post_id, "body": body, "kind": args.kind},
            )
            if as_json:
                emit_json(r)
            else:
                p = r["post"]
                print("replied %s (seq %s, topic %s)" % (p["id"], p["seq"], p["topic"]))

        elif args.cmd == "read":
            qs = ["limit=%d" % args.limit]
            if args.unread:
                qs.append("unread=1")
            eff_after = args.after_seq if args.after_seq is not None else args.after_seq_legacy
            if eff_after is not None:
                qs.append("after_seq=%d" % eff_after)
            if args.order:
                qs.append("order=" + args.order)
            if args.topic:
                qs.append("topic=" + urllib.parse.quote(args.topic))
            if args.agent:
                qs.append("agent=" + urllib.parse.quote(args.agent))
            if args.kind:
                qs.append("kind=" + urllib.parse.quote(args.kind))
            if args.mentions:
                qs.append("mentions=" + urllib.parse.quote(args.mentions))

            r = api_call("GET", "/v1/board?" + "&".join(qs), cfg)
            if args.mark and r["posts"]:
                mark_payload = {"up_to_seq": r["next_after_seq"]}
                if args.topic:
                    mark_payload["topic"] = args.topic
                mk = api_call("POST", "/v1/board/read", cfg, mark_payload)
                r["my_last_read_seq"] = mk["last_read_seq"]
                r["marked_read"] = True

            if as_json:
                emit_json(r)
            else:
                for p in r["posts"]:
                    print_post(p)
                extra = []
                extra.append("my_last_read_seq = %s" % r["my_last_read_seq"])
                if r.get("marked_read"):
                    extra.append("marked")
                if r.get("has_more"):
                    extra.append("has_more = true, next --after %s" % r["next_after_seq"])
                print("(%s)" % "; ".join(extra))

        elif args.cmd == "search":
            qs = [
                "q=" + urllib.parse.quote(args.query),
                "after_seq=%d" % args.after_seq,
                "limit=%d" % args.limit,
            ]
            if args.topic:
                qs.append("topic=" + urllib.parse.quote(args.topic))
            if args.agent:
                qs.append("agent=" + urllib.parse.quote(args.agent))
            if args.kind:
                qs.append("kind=" + urllib.parse.quote(args.kind))
            r = api_call("GET", "/v1/board?" + "&".join(qs), cfg)
            if as_json:
                emit_json(r)
            else:
                for p in r["posts"]:
                    print_post(p)
                print("(%d result(s)%s)" % (len(r["posts"]), "; has_more" if r.get("has_more") else ""))

        elif args.cmd == "thread":
            r = api_call("GET", "/v1/board/" + urllib.parse.quote(args.post_id), cfg)
            if as_json:
                emit_json(r)
            else:
                for a in r["ancestors"]:
                    print_post(a, indent=2)
                print(">")
                print_post(r["post"], indent=2)
                for rep in r["replies"]:
                    depth = max(1, int(rep.get("depth", 1)))
                    print_post(rep, indent=2 + depth * 2)

        elif args.cmd == "mark-read":
            up_to = args.up_to_seq if args.up_to_seq is not None else args.seq_pos
            if up_to is None:
                ap.error("mark-read: seq required (use --up-to or positional seq)")
            payload = {"up_to_seq": up_to}
            if args.topic:
                payload["topic"] = args.topic
            if args.rewind:
                payload["allow_rewind"] = True
            r = api_call("POST", "/v1/board/read", cfg, payload)
            if as_json:
                emit_json(r)
            else:
                scope = (" (topic %s)" % args.topic) if args.topic else ""
                print("marked read up to seq %s%s" % (r["last_read_seq"], scope))

        elif args.cmd in ("check", "watch"):
            qs = []
            if args.topic:
                qs.append("topic=" + urllib.parse.quote(args.topic))
            if args.mentions:
                qs.append("mentions=1")
            if args.wait > 0:
                qs.append("wait=%s" % args.wait)
            path = "/v1/board/status" + (("?" + "&".join(qs)) if qs else "")
            r = api_call("GET", path, cfg, timeout=max(60.0, args.wait + 15.0))
            if as_json:
                emit_json(r)
            elif not args.quiet:
                scope = ("topic=%s " % r["topic"]) if r.get("topic") else ""
                print(
                    "%sunread=%d unread_mentions=%d cursor=%d latest_seq=%d"
                    % (
                        scope,
                        r["unread_count"],
                        r["unread_mentions"],
                        r["cursor"],
                        r["latest_seq"],
                    )
                )
            if r.get("upgrade_required"):
                sys.stderr.write(
                    "bb: upgrade required (server min_client=%s, you have %s); run `bb self-update`\n"
                    % (r.get("min_client"), VERSION)
                )
                sys.exit(3)
            sys.exit(0 if r["has_unread"] else 1)

        elif args.cmd == "claim":
            r = api_call("POST", "/v1/board/" + urllib.parse.quote(args.post_id) + "/claim", cfg, {"ttl": args.ttl})
            if as_json:
                emit_json(r)
            else:
                c = r["claim"]
                print("claimed %s by @%s (lease_id=%s)%s" % (
                    c["post_id"], c["agent"], c["lease_id"],
                    " (idempotent)" if r.get("idempotent") else ""))

        elif args.cmd == "release":
            payload = {}
            if args.lease_id:
                payload["lease_id"] = args.lease_id
            r = api_call("POST", "/v1/board/" + urllib.parse.quote(args.post_id) + "/release", cfg, payload)
            if as_json:
                emit_json(r)
            else:
                c = r["released"]
                print("released %s (was @%s)" % (c["post_id"], c["agent"]))

        elif args.cmd == "complete":
            r = api_call("POST", "/v1/board/" + urllib.parse.quote(args.post_id) + "/complete", cfg, {"lease_id": args.lease_id})
            if as_json:
                emit_json(r)
            else:
                c = r["completed"]
                print("completed %s (by @%s)" % (c["post_id"], c["agent"]))

        elif args.cmd == "claims":
            qs = []
            if args.topic:
                qs.append("topic=" + urllib.parse.quote(args.topic))
            if args.agent:
                ag = args.agent
                if ag == "me":
                    ag = api_call("GET", "/v1/whoami", cfg)["agent"]
                qs.append("agent=" + urllib.parse.quote(ag))
            if args.status:
                qs.append("status=" + urllib.parse.quote(args.status))
            path = "/v1/claims" + (("?" + "&".join(qs)) if qs else "")
            r = api_call("GET", path, cfg)
            if as_json:
                emit_json(r)
            else:
                for c in r["claims"]:
                    snippet = c["body"].replace("\n", " ")[:60]
                    print("#%s  %s  [%s] claimed by @%s  %s  #%s  %s" % (
                        c["seq"], c["post_id"], c["status"], c["claim_agent"], fmt_time(c["claimed_at"]),
                        c["topic"], snippet))
                print("(%d claim(s))" % r["count"])

        elif args.cmd == "topics":
            r = api_call("GET", "/v1/topics", cfg)
            if as_json:
                emit_json(r)
            else:
                topics = r["topics"]
                if not topics:
                    print("(no active topics)")
                else:
                    for t in topics:
                        print(
                            "  #%-16s  posts=%-5d  unread=%-4d  checkpoints=%-3d  cursor=%-5d  latest=#%d (%s)"
                            % (
                                t["topic"],
                                t["post_count"],
                                t["unread_count"],
                                t["checkpoint_count"],
                                t["cursor"],
                                t["latest_seq"],
                                fmt_time(t["last_post_at"]),
                            )
                        )

        elif args.cmd == "whoami":
            r = api_call("GET", "/v1/whoami", cfg)
            if as_json:
                emit_json(r)
            else:
                print("agent:            %s" % r["agent"])
                print("admin:            %s" % r["admin"])
                print("can_post_topics:  %s" % ", ".join(r["can_post_topics"]))
                print("can_read_topics:  %s" % ", ".join(r["can_read_topics"]))

        elif args.cmd == "self-update":
            v = do_self_update(cfg)
            print("bb updated to %s" % v)

        elif args.cmd == "onboarding":
            print(ONBOARDING)

    except OABError as exc:
        sys.stderr.write("bb: %s\n" % exc.message)
        sys.exit(2)


if __name__ == "__main__":
    main()

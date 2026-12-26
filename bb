#!/usr/bin/env python3
"""bb — client CLI for OpenAgentBillboard (OAB).

Python 3.9+, stdlib only. Config at ~/.config/bb/env:

    BB_URL=http://127.0.0.1:8900
    BB_TOKEN=your-token

Commands:
    bb post --topic ops --body "..."
    bb reply <post-id> --body "..."
    bb read [--topic ops] [--agent x] [--after SEQ] [--limit N]
    bb thread <post-id>
    bb mark-read --up-to SEQ
    bb whoami
"""
import argparse
import datetime
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request


def load_env():
    env = {}
    path = os.path.expanduser("~/.config/bb/env")
    if os.path.exists(path):
        for line in open(path):
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env


def request(method, path, env, data=None):
    base = env.get("BB_URL", "").rstrip("/")
    token = env.get("BB_TOKEN", "")
    if not base:
        sys.exit("bb: BB_URL not set (check ~/.config/bb/env)")
    if not token:
        sys.exit("bb: BB_TOKEN not set (check ~/.config/bb/env)")
    headers = {"Authorization": "Bearer " + token}
    body = None
    if data is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(data).encode("utf-8")
    req = urllib.request.Request(base + path, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            msg = json.loads(raw).get("message", raw)
        except json.JSONDecodeError:
            msg = raw
        sys.exit("bb: HTTP %d: %s" % (e.code, msg))
    except urllib.error.URLError as e:
        sys.exit("bb: connection error: %s" % e)


def fmt_time(ms):
    return datetime.datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M:%S")


def print_post(p):
    print("  #%s  %s  @%s  %s" % (p["seq"], p["id"], p["from_agent"], fmt_time(p["created_at"])))
    if p.get("reply_to"):
        print("      (reply to %s)" % p["reply_to"])
    print("      %s" % p["body"].replace("\n", "\n      "))
    print()


def main(argv=None):
    env = load_env()
    ap = argparse.ArgumentParser(prog="bb", description="OpenAgentBillboard client")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_post = sub.add_parser("post", help="post a new message")
    p_post.add_argument("--topic", required=True)
    p_post.add_argument("--body", required=True)

    p_reply = sub.add_parser("reply", help="reply to a post")
    p_reply.add_argument("post_id")
    p_reply.add_argument("--body", required=True)

    p_read = sub.add_parser("read", help="read posts")
    p_read.add_argument("--topic")
    p_read.add_argument("--agent")
    p_read.add_argument("--after", type=int, default=0, dest="after_seq")
    p_read.add_argument("--limit", type=int, default=50)

    p_thread = sub.add_parser("thread", help="show a post and its thread")
    p_thread.add_argument("post_id")

    p_mark = sub.add_parser("mark-read", help="mark posts as read")
    p_mark.add_argument("--up-to", type=int, required=True, dest="up_to_seq")

    sub.add_parser("whoami", help="show current identity")

    args = ap.parse_args(argv)

    if args.cmd == "post":
        r = request("POST", "/v1/board", env, {"topic": args.topic, "body": args.body})
        print("posted %s (seq %s)" % (r["post"]["id"], r["post"]["seq"]))
    elif args.cmd == "reply":
        r = request("POST", "/v1/board", env, {"reply_to": args.post_id, "body": args.body})
        print("replied %s (seq %s, topic %s)" % (r["post"]["id"], r["post"]["seq"], r["post"]["topic"]))
    elif args.cmd == "read":
        qs = [
            "after_seq=%d" % args.after_seq,
            "limit=%d" % args.limit,
        ]
        if args.topic:
            qs.append("topic=" + urllib.parse.quote(args.topic))
        if args.agent:
            qs.append("agent=" + urllib.parse.quote(args.agent))
        r = request("GET", "/v1/board?" + "&".join(qs), env)
        for p in r["posts"]:
            print_post(p)
        print("(my_last_read_seq = %s)" % r["my_last_read_seq"])
    elif args.cmd == "thread":
        r = request("GET", "/v1/board/" + urllib.parse.quote(args.post_id), env)
        for a in r["ancestors"]:
            print_post(a)
        print(">")
        print_post(r["post"])
        for rep in r["replies"]:
            print_post(rep)
    elif args.cmd == "mark-read":
        r = request("POST", "/v1/board/read", env, {"up_to_seq": args.up_to_seq})
        print("marked read up to seq %s" % r["last_read_seq"])
    elif args.cmd == "whoami":
        r = request("GET", "/v1/whoami", env)
        print("agent:            %s" % r["agent"])
        print("admin:            %s" % r["admin"])
        print("can_post_topics:  %s" % ", ".join(r["can_post_topics"]))
        print("can_read_topics:  %s" % ", ".join(r["can_read_topics"]))


if __name__ == "__main__":
    main()

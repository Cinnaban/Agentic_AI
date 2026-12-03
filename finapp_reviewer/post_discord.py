#!/usr/bin/env python3
"""Post a FinApp review to a Discord channel using the existing bot token.

Dependency-free (stdlib urllib). Reads DISCORD_BOT_TOKEN from the environment,
falling back to the project .env. Never prints the token.

Usage:
  python post_discord.py <review_file> [--channel ID] [--title TEXT] [--dry-run]
  cat review.md | python post_discord.py - --title "FinApp_Review_2026-11-27"

--title  Prepends "**<title>**" as a bold header if the text doesn't already
         start with a bold line.
--dry-run  Validates token/channel/chunking and prints a preview WITHOUT posting.

Prints a JSON result: {ok, channel_id, token_source, chunks, message_ids, errors}.
Exit code 0 on success, 1 on post failure, 2 on config failure.
"""
import argparse
import json
import os
import sys
import urllib.request
import urllib.error

ENV_FILE = "/Users/bunnyhouse_mastercontrol/Agentic_AI/.env"
DEFAULT_CHANNEL = "1546567252541706351"  # stockmanager_updates
DISCORD_API = "https://discord.com/api/v10/channels/{ch}/messages"
CHUNK_LIMIT = 1900  # Discord hard limit is 2000


def load_env_file(path):
    if not os.path.exists(path):
        return {}
    d = {}
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            d[k.strip()] = v.strip().strip('"').strip("'")
    return d


def get_token():
    for k in ("DISCORD_BOT_TOKEN", "HERMES_DISCORD_TOKEN"):
        t = os.getenv(k)
        if t:
            return t, "env:" + k
    env = load_env_file(ENV_FILE)
    for k in ("DISCORD_BOT_TOKEN", "HERMES_DISCORD_TOKEN"):
        if env.get(k):
            return env[k], "file:" + os.path.basename(ENV_FILE)
    return None, None


def chunk_text(text, limit=CHUNK_LIMIT):
    text = text.strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]
    parts, cur = [], ""
    for line in text.split("\n"):
        while len(line) > limit:  # hard-split overlong lines
            if cur and len(cur) + 1 + limit > limit:
                parts.append(cur)
                cur = ""
            cur += line[:limit]
            line = line[limit:]
        cand = cur + "\n" + line if cur else line
        if len(cand) <= limit:
            cur = cand
        else:
            parts.append(cur)
            cur = line
    if cur.strip():
        parts.append(cur)
    return [p for p in parts if p.strip()]


def post(token, channel, content):
    url = DISCORD_API.format(ch=channel)
    data = json.dumps({"content": content}).encode()
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Authorization", "Bot " + token)
    req.add_header("Content-Type", "application/json")
    # Discord/Cloudflare rejects the default Python-urllib UA with 403/1010;
    # a well-formed UA is required (Discord docs: Name/Version (URL, contact)).
    req.add_header("User-Agent", "FinApp-Review-Bot/1.0 (https://github.com/bunnyhouse/Agentic_AI, weekly-review)")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = r.read().decode()
            msg = json.loads(body) if body else {}
            return True, {"status": r.status, "message_id": msg.get("id")}, None
    except urllib.error.HTTPError as e:
        try:
            err = e.read().decode()[:300]
        except Exception:
            err = "(no body)"
        return False, None, "HTTP %s: %s" % (e.code, err)
    except Exception as e:  # noqa: BLE001
        return False, None, str(e)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("file", nargs="?", help="review text file, or '-' for stdin")
    ap.add_argument("--channel", default=None)
    ap.add_argument("--title", default=None)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    if a.file and a.file != "-":
        try:
            with open(a.file) as f:
                text = f.read()
        except OSError as e:
            print(json.dumps({"ok": False, "error": "cannot read file: %s" % e}))
            return 2
    else:
        text = sys.stdin.read()

    channel = str(a.channel or os.getenv("DISCORD_UPDATES_CHANNEL_ID") or DEFAULT_CHANNEL)

    if a.title:
        first = text.lstrip().split("\n", 1)[0]
        if not first.startswith("**"):
            text = "**%s**\n\n%s" % (a.title, text)

    token, tsrc = get_token()
    if not token:
        print(json.dumps({"ok": False, "error": "no DISCORD_BOT_TOKEN found (env or .env)"}))
        return 2

    chunks = chunk_text(text)
    if a.dry_run:
        print(json.dumps({
            "ok": True, "dry_run": True, "channel_id": channel, "token_source": tsrc,
            "chunks": len(chunks), "total_chars": len(text),
            "first_chunk_preview": chunks[0][:220] if chunks else "",
        }))
        return 0

    ids, errors = [], []
    for i, c in enumerate(chunks):
        ok, info, err = post(token, channel, c)
        if ok:
            ids.append(info.get("message_id") if info else None)
        else:
            errors.append("chunk%d: %s" % (i + 1, err))

    print(json.dumps({
        "ok": not errors, "channel_id": channel, "token_source": tsrc,
        "chunks": len(chunks), "message_ids": ids, "errors": errors,
    }))
    return 0 if not errors else 1


if __name__ == "__main__":
    sys.exit(main())

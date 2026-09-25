#!/usr/bin/env python3
"""Post a Markdown file to a Slack channel as a Canvas.

Usage:
  python3 post_canvas.py --channel <name-without-#> --title "<title>" --file <markdown-file> [--dry-run]

Behaviour is documented in the value-estimates skill (SKILL.md, Step 9).
All HTTP goes through api(), which uses urllib.request.Request +
urllib.request.urlopen, so tests can patch urllib.request.urlopen.
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API_BASE = "https://slack.com/api/"

TOKEN_RE = re.compile(r'^\s*(?:export\s+)?SLACK_BOT_TOKEN=["\']?([^"\'\s]+)', re.MULTILINE)


def find_token():
    """Return the Slack bot token from env or ~/.zshenv, or None."""
    token = os.environ.get("SLACK_BOT_TOKEN")
    if token and not token.startswith("$"):
        return token

    zshenv_path = os.path.join(os.path.expanduser("~"), ".zshenv")
    try:
        with open(zshenv_path, "r") as fh:
            content = fh.read()
    except OSError:
        return None

    match = TOKEN_RE.search(content)
    if match:
        value = match.group(1)
        if value.startswith("$"):
            return None
        return value
    return None


def api(method, token, payload=None, params=None):
    """Call a Slack Web API method.

    GET when payload is None, POST JSON otherwise. Handles 429 by sleeping
    Retry-After (default 5) and retrying once. Raises SystemExit on ok:false
    (after the caller-visible message is printed to stderr).
    """
    url = API_BASE + method
    if params:
        url = url + "?" + urllib.parse.urlencode(params)

    headers = {"Authorization": "Bearer %s" % token}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"

    request = urllib.request.Request(url, data=data, headers=headers)

    def _do_request():
        with urllib.request.urlopen(request) as response:
            return json.loads(response.read().decode("utf-8"))

    try:
        try:
            result = _do_request()
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                retry_after = 5
                try:
                    retry_after = int(exc.headers.get("Retry-After", 5))
                except (TypeError, ValueError):
                    retry_after = 5
                time.sleep(retry_after)
                result = _do_request()
            else:
                raise
    except urllib.error.HTTPError as exc:
        message = "Slack API error on %s: HTTP %s" % (method, exc.code)
        raise SystemExit(message)
    except urllib.error.URLError as exc:
        message = "Slack API error on %s: %s" % (method, exc.reason)
        raise SystemExit(message)

    if not result.get("ok", False):
        error = result.get("error", "unknown_error")
        message = "Slack API error on %s: %s" % (method, error)
        if error == "missing_scope":
            needed = result.get("needed")
            if needed:
                message += " (needed: %s)" % needed
        if error == "free_team_canvas_tab_already_exists":
            message += " (hint: this channel already has a canvas tab)"
        raise SystemExit(message)

    return result


def resolve_channel(token, channel_name):
    """Resolve a channel name (with or without leading '#') to an id.

    Exits non-zero if not found, or found but the bot is not a member.
    """
    wanted = channel_name.lstrip("#")

    cursor = None
    channels = []
    while True:
        params = {
            "types": "public_channel,private_channel",
            "exclude_archived": "true",
            "limit": "1000",
        }
        if cursor:
            params["cursor"] = cursor
        result = api("conversations.list", token, payload=None, params=params)
        channels.extend(result.get("channels", []))
        cursor = (result.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            break

    for channel in channels:
        if channel.get("name") == wanted:
            if not channel.get("is_member", False):
                message = (
                    "Bot is not a member of #%s — run /invite in Slack to add it."
                    % wanted
                )
                raise SystemExit(message)
            return channel["id"]

    message = "channel not found (is the bot invited?): #%s" % wanted
    raise SystemExit(message)


def build_arg_parser():
    parser = argparse.ArgumentParser(description="Post a Markdown file to Slack as a Canvas.")
    parser.add_argument("--channel", required=True, help="channel name, with or without leading #")
    parser.add_argument("--title", required=True, help="canvas title")
    parser.add_argument("--file", required=True, help="path to a markdown file")
    parser.add_argument("--dry-run", action="store_true", help="resolve everything but do not post")
    return parser


def main(argv=None):
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    token = find_token()
    if not token:
        message = (
            "SLACK_BOT_TOKEN not found in the environment or in ~/.zshenv. "
            "Note: ~/.zshenv is read as plain text, not evaluated as a shell "
            "script, so a value like SLACK_BOT_TOKEN=$(op read ...) will not "
            "be resolved. Export the literal token value, or set the "
            "SLACK_BOT_TOKEN environment variable directly."
        )
        raise SystemExit(message)

    with open(args.file, "r") as fh:
        markdown = fh.read()

    channel_id = resolve_channel(token, args.channel)

    auth = api("auth.test", token, payload=None, params=None)
    team_url = auth.get("url", "")
    team_id = auth.get("team_id", "")

    canvas_payload = {
        "title": args.title,
        "document_content": {"type": "markdown", "markdown": markdown},
        "channel_id": channel_id,
    }

    if args.dry_run:
        print("Channel: #%s" % args.channel.lstrip("#"))
        print("Channel id: %s" % channel_id)
        print("canvases.create payload:")
        print(json.dumps(canvas_payload, indent=2))
        return 0

    create_result = api("canvases.create", token, payload=canvas_payload)
    canvas_id = create_result["canvas_id"]

    link = "%sdocs/%s/%s" % (team_url, team_id, canvas_id)
    print("canvas created: %s" % link, file=sys.stderr)

    message_payload = {
        "channel": channel_id,
        "text": "%s: %s" % (args.title, link),
    }
    api("chat.postMessage", token, payload=message_payload)

    print(link)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

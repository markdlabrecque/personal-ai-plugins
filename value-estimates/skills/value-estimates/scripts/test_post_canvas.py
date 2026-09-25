"""Tests for post_canvas.py.

Run with:
  python3 -m unittest discover -s value-estimates/skills/value-estimates/scripts -p 'test_*.py' -v

All network access is mocked via urllib.request.urlopen. HOME is pointed at a
temp directory (so a real ~/.zshenv is never read) and SLACK_BOT_TOKEN is
cleared from the environment before each test unless a test explicitly sets it.
"""

import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.parse
from unittest import mock

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import post_canvas  # noqa: E402  (module under test; imported after sys.path setup)


class FakeResponse:
    """Minimal stand-in for the object returned by urllib.request.urlopen()."""

    def __init__(self, payload, status=200):
        self._payload = json.dumps(payload).encode("utf-8")
        self.status = status
        self.code = status

    def read(self):
        return self._payload

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _endpoint_of(request):
    url = request.full_url if hasattr(request, "full_url") else request.get_full_url()
    return urllib.parse.urlparse(url).path.rsplit("/", 1)[-1]


def _query_of(request):
    url = request.full_url if hasattr(request, "full_url") else request.get_full_url()
    parsed = urllib.parse.urlparse(url)
    return {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}


def _body_of(request):
    if not request.data:
        return None
    return json.loads(request.data.decode("utf-8"))


def _headers_of(request):
    # urllib.request.Request normalizes header casing (e.g. "Content-type"),
    # so compare case-insensitively.
    return {k.lower(): v for k, v in request.header_items()}


DEFAULT_CHANNEL = {"id": "C123", "name": "general", "is_member": True}
DEFAULT_AUTH = {"ok": True, "url": "https://acme.slack.com/", "team_id": "T123"}


def make_urlopen(handlers, calls):
    """Build a urlopen replacement.

    handlers maps endpoint name -> a callable(request) -> dict payload, OR a
    list of such callables/dicts consumed in order (one per call, for
    pagination). calls is a list that every intercepted Request is appended to.
    """

    def _urlopen(request, *args, **kwargs):
        calls.append(request)
        endpoint = _endpoint_of(request)
        if endpoint not in handlers:
            raise AssertionError("unexpected request to endpoint: %s" % endpoint)
        handler = handlers[endpoint]
        if isinstance(handler, list):
            if not handler:
                raise AssertionError("no more responses queued for %s" % endpoint)
            item = handler.pop(0)
        else:
            item = handler
        payload = item(request) if callable(item) else item
        return FakeResponse(payload)

    return _urlopen


def default_handlers(channel=None, auth=None, canvas_id="F999", post_ok=True):
    channel = channel or dict(DEFAULT_CHANNEL)
    auth = auth or dict(DEFAULT_AUTH)
    return {
        "conversations.list": {"ok": True, "channels": [channel]},
        "auth.test": auth,
        "canvases.create": {"ok": True, "canvas_id": canvas_id},
        "chat.postMessage": {"ok": post_ok},
    }


class PostCanvasTestCase(unittest.TestCase):
    def setUp(self):
        self._orig_environ = dict(os.environ)
        os.environ.pop("SLACK_BOT_TOKEN", None)
        self.tmp_home = tempfile.mkdtemp(prefix="post_canvas_home_")
        os.environ["HOME"] = self.tmp_home

        self.tmp_dir = tempfile.mkdtemp(prefix="post_canvas_work_")
        self.md_path = os.path.join(self.tmp_dir, "summary.md")
        self.md_content = "# Project X\n\nRange: 2026-09-01 to 2026-09-30\n"
        with open(self.md_path, "w") as fh:
            fh.write(self.md_content)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._orig_environ)
        shutil.rmtree(self.tmp_home, ignore_errors=True)
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _write_zshenv(self, content):
        with open(os.path.join(self.tmp_home, ".zshenv"), "w") as fh:
            fh.write(content)

    def _argv(self, channel="general", title="Sept Value Estimates", dry_run=False, file_path=None):
        argv = [
            "--channel", channel,
            "--title", title,
            "--file", file_path or self.md_path,
        ]
        if dry_run:
            argv.append("--dry-run")
        return argv

    def _run(self, argv, handlers):
        calls = []
        urlopen = make_urlopen(handlers, calls)
        out, err = io.StringIO(), io.StringIO()
        exit_code = None
        exc = None
        with mock.patch("urllib.request.urlopen", side_effect=urlopen):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                try:
                    result = post_canvas.main(argv)
                    exit_code = 0 if result is None else result
                except SystemExit as e:
                    exc = e
                    exit_code = e.code
        return {
            "calls": calls,
            "stdout": out.getvalue(),
            "stderr": err.getvalue(),
            "exit_code": exit_code,
            "system_exit": exc,
        }

    def _assert_exits_nonzero_with_message(self, argv, handlers, *expected_substrings):
        result = self._run(argv, handlers)
        code = result["exit_code"]
        self.assertIsNotNone(result["system_exit"], "expected main() to raise SystemExit")
        self.assertTrue(
            code not in (0, None),
            "expected non-zero exit, got %r" % (code,),
        )
        combined = result["stdout"] + result["stderr"]
        if isinstance(code, str):
            combined += code
        for substring in expected_substrings:
            self.assertIn(
                substring,
                combined,
                "expected %r in combined output/exit message: %r" % (substring, combined),
            )
        return result

    # -- Token resolution -------------------------------------------------

    def test_token_from_env_used_in_authorization_header(self):
        os.environ["SLACK_BOT_TOKEN"] = "xoxb-env-token"
        handlers = default_handlers()
        result = self._run(self._argv(dry_run=True), handlers)
        self.assertIsNone(result["system_exit"], result["stderr"])
        list_calls = [c for c in result["calls"] if _endpoint_of(c) == "conversations.list"]
        self.assertTrue(list_calls, "expected at least one conversations.list call")
        headers = _headers_of(list_calls[0])
        self.assertEqual(headers.get("authorization"), "Bearer xoxb-env-token")

    def test_token_from_fake_zshenv(self):
        self._write_zshenv('export SLACK_BOT_TOKEN="xoxb-zshenv-token"\n')
        handlers = default_handlers()
        result = self._run(self._argv(dry_run=True), handlers)
        self.assertIsNone(result["system_exit"], result["stderr"])
        list_calls = [c for c in result["calls"] if _endpoint_of(c) == "conversations.list"]
        self.assertTrue(list_calls)
        headers = _headers_of(list_calls[0])
        self.assertEqual(headers.get("authorization"), "Bearer xoxb-zshenv-token")

    def test_token_from_fake_zshenv_without_export_keyword(self):
        self._write_zshenv("SLACK_BOT_TOKEN=xoxb-no-export\n")
        handlers = default_handlers()
        result = self._run(self._argv(dry_run=True), handlers)
        self.assertIsNone(result["system_exit"], result["stderr"])
        list_calls = [c for c in result["calls"] if _endpoint_of(c) == "conversations.list"]
        headers = _headers_of(list_calls[0])
        self.assertEqual(headers.get("authorization"), "Bearer xoxb-no-export")

    def test_missing_token_errors_naming_env_var_and_zshenv(self):
        # No SLACK_BOT_TOKEN in env, and no ~/.zshenv file at all.
        handlers = default_handlers()
        self._assert_exits_nonzero_with_message(
            self._argv(dry_run=True), handlers, "SLACK_BOT_TOKEN", "~/.zshenv"
        )

    def test_missing_token_when_zshenv_lacks_the_var(self):
        self._write_zshenv("export SOME_OTHER_VAR=1\n")
        handlers = default_handlers()
        self._assert_exits_nonzero_with_message(
            self._argv(dry_run=True), handlers, "SLACK_BOT_TOKEN", "~/.zshenv"
        )

    # -- Channel resolution -------------------------------------------------

    def test_channel_resolution_across_two_pages(self):
        os.environ["SLACK_BOT_TOKEN"] = "xoxb-env-token"
        page1 = {
            "ok": True,
            "channels": [{"id": "C001", "name": "random", "is_member": True}],
            "response_metadata": {"next_cursor": "cursor-abc"},
        }

        def page2(request):
            query = _query_of(request)
            assert query.get("cursor") == "cursor-abc", query
            return {
                "ok": True,
                "channels": [{"id": "C123", "name": "general", "is_member": True}],
                "response_metadata": {"next_cursor": ""},
            }

        handlers = default_handlers()
        handlers["conversations.list"] = [page1, page2]
        result = self._run(self._argv(dry_run=True), handlers)
        self.assertIsNone(result["system_exit"], result["stderr"])
        list_calls = [c for c in result["calls"] if _endpoint_of(c) == "conversations.list"]
        self.assertEqual(len(list_calls), 2)

    def test_channel_name_with_leading_hash_is_resolved(self):
        os.environ["SLACK_BOT_TOKEN"] = "xoxb-env-token"
        handlers = default_handlers()
        result = self._run(self._argv(channel="#general", dry_run=True), handlers)
        self.assertIsNone(result["system_exit"], result["stderr"])
        self.assertIn("C123", result["stdout"])

    def test_channel_not_found(self):
        os.environ["SLACK_BOT_TOKEN"] = "xoxb-env-token"
        handlers = default_handlers()
        handlers["conversations.list"] = {"ok": True, "channels": [
            {"id": "C999", "name": "other-channel", "is_member": True}
        ]}
        self._assert_exits_nonzero_with_message(
            self._argv(channel="general", dry_run=True), handlers, "channel not found"
        )

    def test_channel_found_but_bot_not_member(self):
        os.environ["SLACK_BOT_TOKEN"] = "xoxb-env-token"
        handlers = default_handlers(
            channel={"id": "C123", "name": "general", "is_member": False}
        )
        self._assert_exits_nonzero_with_message(
            self._argv(dry_run=True), handlers, "/invite"
        )

    # -- canvases.create / chat.postMessage payloads ------------------------

    def test_canvases_create_exact_body_and_headers(self):
        os.environ["SLACK_BOT_TOKEN"] = "xoxb-env-token"
        handlers = default_handlers()
        result = self._run(self._argv(title="Sept Value Estimates", dry_run=False), handlers)
        self.assertIsNone(result["system_exit"], result["stderr"])

        create_calls = [c for c in result["calls"] if _endpoint_of(c) == "canvases.create"]
        self.assertEqual(len(create_calls), 1)
        request = create_calls[0]

        headers = _headers_of(request)
        self.assertEqual(headers.get("content-type"), "application/json; charset=utf-8")
        self.assertEqual(headers.get("authorization"), "Bearer xoxb-env-token")

        body = _body_of(request)
        self.assertEqual(
            body,
            {
                "title": "Sept Value Estimates",
                "document_content": {"type": "markdown", "markdown": self.md_content},
                "channel_id": "C123",
            },
        )

    def test_chat_postmessage_text_contains_link(self):
        os.environ["SLACK_BOT_TOKEN"] = "xoxb-env-token"
        handlers = default_handlers(canvas_id="F999")
        result = self._run(self._argv(title="Sept Value Estimates", dry_run=False), handlers)
        self.assertIsNone(result["system_exit"], result["stderr"])

        post_calls = [c for c in result["calls"] if _endpoint_of(c) == "chat.postMessage"]
        self.assertEqual(len(post_calls), 1)
        body = _body_of(post_calls[0])
        self.assertEqual(body["channel"], "C123")
        expected_link = "https://acme.slack.com/docs/T123/F999"
        self.assertIn(expected_link, body["text"])
        self.assertIn("Sept Value Estimates", body["text"])

    def test_canvas_link_format_and_printed_as_last_stdout_line(self):
        os.environ["SLACK_BOT_TOKEN"] = "xoxb-env-token"
        handlers = default_handlers(canvas_id="F999")
        result = self._run(self._argv(dry_run=False), handlers)
        self.assertIsNone(result["system_exit"], result["stderr"])
        expected_link = "https://acme.slack.com/docs/T123/F999"
        lines = [line for line in result["stdout"].splitlines() if line.strip()]
        self.assertTrue(lines, "expected some stdout output")
        self.assertEqual(lines[-1].strip(), expected_link)

    # -- Error handling -------------------------------------------------

    def test_ok_false_raises_systemexit_with_method_and_error(self):
        os.environ["SLACK_BOT_TOKEN"] = "xoxb-env-token"
        handlers = default_handlers()
        handlers["canvases.create"] = {"ok": False, "error": "some_error"}
        self._assert_exits_nonzero_with_message(
            self._argv(dry_run=False), handlers, "canvases.create", "some_error"
        )

    def test_missing_scope_shows_needed_field(self):
        os.environ["SLACK_BOT_TOKEN"] = "xoxb-env-token"
        handlers = default_handlers()
        handlers["canvases.create"] = {
            "ok": False,
            "error": "missing_scope",
            "needed": "canvases:write",
        }
        self._assert_exits_nonzero_with_message(
            self._argv(dry_run=False), handlers, "missing_scope", "canvases:write"
        )

    # -- Dry run -------------------------------------------------

    def test_dry_run_issues_zero_posts(self):
        os.environ["SLACK_BOT_TOKEN"] = "xoxb-env-token"
        handlers = default_handlers()
        result = self._run(self._argv(dry_run=True), handlers)
        self.assertIsNone(result["system_exit"], result["stderr"])

        endpoints_called = {_endpoint_of(c) for c in result["calls"]}
        self.assertNotIn("canvases.create", endpoints_called)
        self.assertNotIn("chat.postMessage", endpoints_called)

        for request in result["calls"]:
            self.assertIsNone(
                request.data,
                "expected only GET/no-data requests in --dry-run, got data on %s"
                % _endpoint_of(request),
            )

        self.assertIn("Channel: #general", result["stdout"])

        self.assertNotIn("xoxb-env-token", result["stdout"])
        self.assertNotIn("xoxb-env-token", result["stderr"])
        for request in result["calls"]:
            url = request.full_url if hasattr(request, "full_url") else request.get_full_url()
            self.assertNotIn("xoxb-env-token", url)

    def test_no_token_leakage_in_real_run(self):
        os.environ["SLACK_BOT_TOKEN"] = "xoxb-env-token"
        handlers = default_handlers(canvas_id="F999")
        result = self._run(self._argv(dry_run=False), handlers)
        self.assertIsNone(result["system_exit"], result["stderr"])

        self.assertNotIn("xoxb-env-token", result["stdout"])
        self.assertNotIn("xoxb-env-token", result["stderr"])
        for request in result["calls"]:
            url = request.full_url if hasattr(request, "full_url") else request.get_full_url()
            self.assertNotIn("xoxb-env-token", url)

    # -- Canvas link survives a failed chat.postMessage --------------------

    def test_canvas_link_printed_to_stderr_before_post_message(self):
        os.environ["SLACK_BOT_TOKEN"] = "xoxb-env-token"
        handlers = default_handlers(canvas_id="F999", post_ok=False)
        handlers["chat.postMessage"] = {"ok": False, "error": "channel_not_found"}
        result = self._run(self._argv(dry_run=False), handlers)
        self.assertIsNotNone(result["system_exit"])
        expected_link = "https://acme.slack.com/docs/T123/F999"
        self.assertIn(expected_link, result["stderr"])

    # -- Token starting with '$' is treated as not found --------------------

    def test_env_token_starting_with_dollar_is_not_found(self):
        os.environ["SLACK_BOT_TOKEN"] = "$(op read op://vault/item/token)"
        handlers = default_handlers()
        result = self._assert_exits_nonzero_with_message(
            self._argv(dry_run=True), handlers, "SLACK_BOT_TOKEN", "~/.zshenv"
        )
        combined = result["stdout"] + result["stderr"]
        if isinstance(result["exit_code"], str):
            combined += result["exit_code"]
        self.assertIn("not evaluated", combined)

    def test_zshenv_token_starting_with_dollar_is_not_found(self):
        self._write_zshenv('export SLACK_BOT_TOKEN=$(op read op://vault/item/token)\n')
        handlers = default_handlers()
        result = self._assert_exits_nonzero_with_message(
            self._argv(dry_run=True), handlers, "SLACK_BOT_TOKEN", "~/.zshenv"
        )
        combined = result["stdout"] + result["stderr"]
        if isinstance(result["exit_code"], str):
            combined += result["exit_code"]
        self.assertIn("not evaluated", combined)

    # -- HTTP error handling -------------------------------------------------

    def test_429_then_success_retries_and_succeeds(self):
        import urllib.error

        os.environ["SLACK_BOT_TOKEN"] = "xoxb-env-token"
        handlers = default_handlers()

        attempts = {"n": 0}

        def flaky_auth(request):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise urllib.error.HTTPError(
                    "https://slack.com/api/auth.test", 429, "rate limited",
                    {"Retry-After": "1"}, None,
                )
            return dict(DEFAULT_AUTH)

        handlers["auth.test"] = flaky_auth

        with mock.patch("time.sleep") as mock_sleep:
            result = self._run(self._argv(dry_run=True), handlers)
        self.assertIsNone(result["system_exit"], result["stderr"])
        mock_sleep.assert_called_once_with(1)

    def test_second_429_exits_cleanly(self):
        import urllib.error

        os.environ["SLACK_BOT_TOKEN"] = "xoxb-env-token"
        handlers = default_handlers()

        def always_429(request):
            raise urllib.error.HTTPError(
                "https://slack.com/api/auth.test", 429, "rate limited",
                {"Retry-After": "1"}, None,
            )

        handlers["auth.test"] = always_429

        with mock.patch("time.sleep") as mock_sleep:
            result = self._assert_exits_nonzero_with_message(
                self._argv(dry_run=True), handlers, "auth.test", "HTTP 429"
            )
        mock_sleep.assert_called_once_with(1)
        self.assertNotIn("Traceback", result["stdout"] + result["stderr"])

    def test_non_429_http_error_exits_cleanly(self):
        import urllib.error

        os.environ["SLACK_BOT_TOKEN"] = "xoxb-env-token"
        handlers = default_handlers()

        def http_500(request):
            raise urllib.error.HTTPError(
                "https://slack.com/api/auth.test", 500, "server error", {}, None,
            )

        handlers["auth.test"] = http_500

        result = self._assert_exits_nonzero_with_message(
            self._argv(dry_run=True), handlers, "auth.test", "HTTP 500"
        )
        self.assertNotIn("Traceback", result["stdout"] + result["stderr"])

    def test_url_error_exits_cleanly(self):
        import urllib.error

        os.environ["SLACK_BOT_TOKEN"] = "xoxb-env-token"
        handlers = default_handlers()

        def unreachable(request):
            raise urllib.error.URLError("network is unreachable")

        handlers["auth.test"] = unreachable

        result = self._assert_exits_nonzero_with_message(
            self._argv(dry_run=True), handlers, "auth.test", "network is unreachable"
        )
        self.assertNotIn("Traceback", result["stdout"] + result["stderr"])

    # -- free_team_canvas_tab_already_exists hint ---------------------------

    def test_free_team_canvas_tab_already_exists_hint(self):
        os.environ["SLACK_BOT_TOKEN"] = "xoxb-env-token"
        handlers = default_handlers()
        handlers["canvases.create"] = {
            "ok": False,
            "error": "free_team_canvas_tab_already_exists",
        }
        self._assert_exits_nonzero_with_message(
            self._argv(dry_run=False), handlers,
            "free_team_canvas_tab_already_exists",
            "already has a canvas tab",
        )


if __name__ == "__main__":
    unittest.main()

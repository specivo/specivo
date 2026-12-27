"""``scripts/replay_github_issues.py`` against a fake GitHub and a fake Specivo, over real HTTP."""

from __future__ import annotations

import ast
import hashlib
import hmac
import json
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.fixtures.replay_script import REPO_ID, SCRIPT, load_script, rest_issue, rest_repository

pytestmark = pytest.mark.unit

KEY = "replay-key-0123456789abcdef"
TOKEN = "github-token-0123456789"
HOOK = "/hooks/github/3f2c1a52-7a34-4b0c-9a43-0d8f5a1f9f11/"
REPO = "example-org/widgets"


@dataclass
class Fake:
    """A server that answers from a queue, then the same way for ever, and keeps what it was asked."""

    answers: list[tuple[int, dict[str, str], bytes]] = field(default_factory=list)
    routes: dict[str, tuple[int, dict[str, str], bytes]] = field(default_factory=dict)
    requests: list[tuple[str, str, dict[str, str], bytes]] = field(default_factory=list)
    url: str = ""

    def answer(self, path: str) -> tuple[int, dict[str, str], bytes]:
        if self.answers:
            return self.answers.pop(0)
        return self.routes.get(path) or self.routes.get(urlsplit(path).path) or (404, {}, b"{}")


def _serve(fake: Fake) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def _handle(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            fake.requests.append((self.command, self.path, {k.lower(): v for k, v in self.headers.items()}, body))
            status, headers, answer = fake.answer(self.path)
            if status == 0:
                # No answer at all: the connection just ends.
                self.close_connection = True
                return
            self.send_response(status)
            for name, value in {"Content-Length": str(len(answer)), **headers}.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(answer)

        do_GET = do_POST = _handle  # noqa: N815 - names given by http.server

        def log_message(self, *_args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    fake.url = f"http://127.0.0.1:{server.server_port}"
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    return server


@dataclass
class World:
    github: Fake
    specivo: Fake
    capsys: Any
    script: Any
    slept: list[float] = field(default_factory=list)
    output: str = ""

    def run(self, *options: str, repository: str = REPO, **env: str) -> int:
        settings = {
            "SPECIVO_HOOK_URL": self.specivo.url + HOOK,
            "SPECIVO_REPLAY_KEY": KEY,
            "GITHUB_TOKEN": TOKEN,
            **env,
        }
        code = self.script.main([repository, *options], settings, api=self.github.url, sleep=self.slept.append)
        captured = self.capsys.readouterr()
        self.output = captured.out + captured.err
        # Whatever happened, neither is printed, and the token went to GitHub only.
        assert KEY not in self.output and TOKEN not in self.output
        assert TOKEN not in repr(self.specivo.requests)
        assert KEY not in repr(self.specivo.requests) and KEY not in repr(self.github.requests)
        return code

    def list_issues(self, *issues: dict[str, Any], link: str | None = None) -> None:
        headers = {"Link": link} if link else {}
        self.github.routes[f"/repos/{REPO}/issues"] = (200, headers, json.dumps(issues).encode())

    def sent(self) -> list[int]:
        return [json.loads(body)["issue"]["number"] for _, _, _, body in self.specivo.requests]


@pytest.fixture
def world(capsys, monkeypatch) -> Iterator[World]:
    # A proxy of the machine must not see requests to the fakes.
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    made = World(Fake(), Fake(), capsys, load_script())
    servers = [_serve(made.github), _serve(made.specivo)]
    made.github.routes[f"/repos/{REPO}"] = (200, {}, rest_repository())
    made.specivo.routes[HOOK] = (202, {}, b'{"status": "accepted"}')
    made.list_issues(rest_issue(1), rest_issue(2))
    yield made
    for server in servers:
        server.shutdown()
        server.server_close()


ACCEPTED = (202, {}, b'{"status": "accepted"}')
DUPLICATE = (200, {}, b'{"status": "duplicate"}')


def test_runs_on_python_310() -> None:
    ast.parse(SCRIPT.read_text(), feature_version=(3, 10))


def test_help_names_the_limits_and_what_replaces_it(world) -> None:
    with pytest.raises(SystemExit) as done:
        world.script.main(["--help"], {})
    assert done.value.code == 0
    text = world.capsys.readouterr().out
    assert "TEMPORARY" in text and "connector runner" in text and "Only open issues" in text


class TestSending:
    def test_a_signed_opened_event_per_issue(self, world):
        assert world.run() == 0
        assert world.sent() == [1, 2]
        method, path, headers, body = world.specivo.requests[0]
        assert (method, path) == ("POST", HOOK)
        assert headers["x-hub-signature-256"] == "sha256=" + hmac.new(KEY.encode(), body, hashlib.sha256).hexdigest()
        assert headers["x-github-event"] == "issues"
        assert headers["x-github-delivery"] == "replay-1-9001"
        assert json.loads(body) == {
            "action": "opened",
            "issue": rest_issue(1),
            "repository": {"id": REPO_ID, "full_name": REPO, "private": False},
        }
        assert "2 sent, 0 known already" in world.output

    def test_pull_requests_are_left_out(self, world):
        world.list_issues(rest_issue(1, pull_request={"url": "x"}), rest_issue(2))
        assert world.run() == 0
        assert world.sent() == [2]

    def test_known_issues_do_not_count_as_new(self, world):
        world.list_issues(*(rest_issue(n) for n in range(1, 6)))
        world.specivo.answers = [DUPLICATE, DUPLICATE]
        assert world.run("--max-new", "2") == 0
        assert world.sent() == [1, 2, 3, 4]
        assert "2 sent, 2 known already" in world.output and "in an hour" in world.output

    def test_pace_and_label(self, world):
        assert world.run("--per-minute", "30", "--label", "again") == 0
        assert world.slept == [2]
        assert world.specivo.requests[0][2]["x-github-delivery"] == "replay-again-9001"

    def test_dry_run_sends_nothing_and_needs_no_key(self, world):
        world.list_issues(rest_issue(1, title="Red \x1b[31mtext\nsecond line"))
        assert world.run("--dry-run", SPECIVO_HOOK_URL="", SPECIVO_REPLAY_KEY="") == 0
        assert world.specivo.requests == []
        assert f"{REPO}#1 Red  [31mtext second line" in world.output and "\x1b" not in world.output


class TestAnswersOfSpecivo:
    @pytest.mark.parametrize(
        ("answer", "advice"),
        [
            ((200, {}, b'{"status": "ignored"}'), "new --label"),
            ((401, {}, b"{}"), "SPECIVO_REPLAY_KEY"),
            ((404, {}, b"{}"), "SPECIVO_HOOK_URL"),
            ((301, {"Location": "https://other.example.com/x?y=1"}, b""), "redirect to https://other.example.com/x."),
            ((200, {}, b"<html>sign in</html>"), "does not know (200)"),
            ((400, {}, b'{"status": "failed"}'), "does not know (400)"),
        ],
    )
    def test_stops_after_one(self, world, answer, advice):
        world.specivo.answers = [answer]
        assert world.run() == 1
        assert world.sent() == [1]
        assert advice in world.output

    def test_waits_as_long_as_it_is_told(self, world):
        world.specivo.answers = [(429, {"Retry-After": "17"}, b"{}"), (429, {}, b"{}")]
        assert world.run() == 0
        assert world.sent() == [1, 1, 1, 2]
        assert world.slept[:2] == [17, 60]

    def test_gives_up_when_the_limit_never_opens(self, world):
        world.specivo.routes[HOOK] = (429, {"Retry-After": "99999"}, b"{}")
        assert world.run() == 1
        assert len(world.sent()) == 5 and world.slept == [300] * 4

    def test_tries_again_with_the_same_id(self, world):
        world.specivo.answers = [(502, {}, b""), (0, {}, b""), ACCEPTED]
        assert world.run() == 0
        ids = [headers["x-github-delivery"] for _, _, headers, _ in world.specivo.requests]
        assert ids == ["replay-1-9001"] * 3 + ["replay-1-9002"]

    def test_gives_up_on_a_dead_server(self, world):
        world.specivo.routes[HOOK] = (503, {}, b"")
        assert world.run() == 1
        assert len(world.sent()) == 4 and "answered 503" in world.output

    def test_says_what_is_wrong_with_the_connection(self, world):
        assert world.run(SPECIVO_HOOK_URL=f"http://127.0.0.1:1{HOOK}") == 1
        assert "refused" in world.output

    def test_a_timeout_is_tried_again(self, world, monkeypatch):
        real, calls = world.script.http, []

        def slow_once(url, headers, body=None):
            calls.append(url)
            if len(calls) == 1:
                raise TimeoutError("timed out")
            return real(url, headers, body)

        monkeypatch.setattr(world.script, "http", slow_once)
        assert world.run() == 0
        assert world.sent() == [1, 2]

    def test_too_large_is_reported_and_the_run_goes_on(self, world):
        world.specivo.answers = [(413, {}, b"{}")]
        assert world.run() == 0
        assert world.sent() == [1, 2]
        assert f"{REPO}#1 is too large" in world.output and "1 too large" in world.output


class TestReadingGitHub:
    def test_follows_the_pages(self, world):
        second = f"{world.github.url}/repos/{REPO}/issues?page=2"
        world.list_issues(rest_issue(1), link=f'<{second}>; rel="next", <{second}>; rel="last"')
        world.github.routes[f"/repos/{REPO}/issues?page=2"] = (
            200,
            {"Link": f'<{world.github.url}/x>; rel="first"'},
            json.dumps([rest_issue(2)]).encode(),
        )
        assert world.run() == 0
        assert world.sent() == [1, 2]
        query = parse_qs(urlsplit(world.github.requests[1][1]).query)
        assert query == {"state": ["open"], "sort": ["created"], "direction": ["asc"], "per_page": ["100"]}
        assert all(headers["authorization"] == f"Bearer {TOKEN}" for _, _, headers, _ in world.github.requests)

    def test_never_leaves_the_api(self, world):
        world.list_issues(rest_issue(1), link=f'<{world.specivo.url}/steal>; rel="next"')
        assert world.run() == 1
        assert world.specivo.requests == []

    def test_created_since(self, world):
        world.list_issues(rest_issue(1), rest_issue(2, created_at="2026-12-24T00:00:00Z"))
        assert world.run("--created-since", "2026-12-24") == 0
        assert world.sent() == [2]
        assert "since=2026-12-24T00%3A00%3A00Z" in world.github.requests[1][1]

    def test_a_renamed_repository_is_named(self, world):
        moved = f"{world.github.url}/repositories/{REPO_ID}"
        world.github.routes[f"/repos/{REPO}"] = (301, {"Location": moved}, b"{}")
        world.github.routes[f"/repositories/{REPO_ID}"] = (200, {}, rest_repository("example-org/gadgets"))
        assert world.run() == 1
        assert "is now called example-org/gadgets" in world.output and world.specivo.requests == []

    def test_a_redirect_elsewhere_is_not_followed(self, world):
        world.github.routes[f"/repos/{REPO}"] = (301, {"Location": world.specivo.url + "/x"}, b"{}")
        assert world.run() == 1
        assert "was renamed or moved" in world.output and world.specivo.requests == []

    @pytest.mark.parametrize(
        ("status", "headers", "advice"),
        [
            (401, {}, "refused GITHUB_TOKEN"),
            (404, {}, "read access"),
            (403, {}, "read access"),
            (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1798365600"}, "opens again at"),
            (429, {}, "request limit is reached"),
        ],
    )
    def test_says_why_it_cannot_read(self, world, status, headers, advice):
        world.github.routes[f"/repos/{REPO}"] = (status, headers, b"{}")
        assert world.run() == 1
        assert advice in world.output and world.specivo.requests == []

    def test_a_limit_named_only_in_the_text(self, world):
        text = b'{"message": "You have exceeded a secondary rate limit."}'
        world.github.routes[f"/repos/{REPO}"] = (403, {}, text)
        assert world.run() == 1
        assert "request limit is reached" in world.output

    def test_without_a_token(self, world):
        world.github.routes[f"/repos/{REPO}"] = (404, {}, b"{}")
        assert world.run(GITHUB_TOKEN="") == 1
        assert "set GITHUB_TOKEN" in world.output
        assert "authorization" not in world.github.requests[0][2]

    def test_a_short_outage_is_ridden_out(self, world):
        world.github.answers = [(502, {}, b""), (200, {}, rest_repository())]
        assert world.run() == 0
        assert world.sent() == [1, 2]


class TestSettings:
    @pytest.mark.parametrize(
        "env",
        [
            {"SPECIVO_REPLAY_KEY": ""},
            {"SPECIVO_HOOK_URL": ""},
            {"SPECIVO_HOOK_URL": "https://specivo.example.com/"},
            {"SPECIVO_HOOK_URL": f"https://user:pass@specivo.example.com{HOOK}"},
            {"SPECIVO_HOOK_URL": f"ftp://specivo.example.com{HOOK}"},
            {"SPECIVO_HOOK_URL": f"https://[broken{HOOK}"},
            {"GITHUB_TOKEN": f"{TOKEN}\r\nX-Other: 1"},
            {"SPECIVO_REPLAY_KEY": f"{KEY} {KEY}"},
        ],
    )
    def test_refused_before_any_request(self, world, env):
        assert world.run(**env) == 1
        assert world.github.requests == [] and world.specivo.requests == []

    @pytest.mark.parametrize(
        "options",
        [["--max-new", "0"], ["--per-minute", "x"], ["--label", "a b"], ["--created-since", "soon"]],
    )
    def test_bad_options(self, world, options):
        with pytest.raises(SystemExit) as done:
            world.run(*options)
        assert done.value.code == 2
        world.capsys.readouterr()

    def test_interrupted(self, world, monkeypatch):
        def stop(*_args):
            raise KeyboardInterrupt

        monkeypatch.setattr(world.script, "http", stop)
        assert world.run() == 130
        assert "again to go on" in world.output

    def test_ages(self, world):
        since = world.script._since("36h")
        assert (world.script.datetime.now(world.script.timezone.utc) - since).total_seconds() == pytest.approx(
            36 * 3600, abs=60
        )

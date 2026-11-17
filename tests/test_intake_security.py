"""Security regressions for evidence fetch and intake approval."""
import asyncio
import json
from urllib.parse import urljoin

import aiohttp
import pytest

import agent.intake_agent as intake

SECRET = "metadata-token-do-not-leak"
OWNER = "user-darren"


class _Resp:
    def __init__(self, status, headers, body):
        self.status = status
        self.headers = headers
        self._body = body

    async def text(self, errors="replace"):
        return self._body.decode("utf-8", errors=errors)

    async def json(self, content_type=None, **kwargs):
        return json.loads(self._body.decode())

    async def read(self):
        return self._body


class _CM:
    def __init__(self, resp):
        self._resp = resp

    async def __aenter__(self):
        return self._resp

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _route(target):
    if "93.184.216.34" in target:
        return 302, {"Location": "http://localhost/secret"}, b""
    if "api.github.com" in target:
        return 302, {"Location": "http://127.0.0.1:8799/latest"}, b""
    if "127.0.0.1" in target or "localhost" in target:
        if "latest" in target:
            body = json.dumps(
                {
                    "full_name": "example/repo",
                    "description": "secret",
                    "stargazers_count": 1,
                    "forks_count": 0,
                    "language": "Python",
                    "license": {"spdx_id": "MIT"},
                    "created_at": "2020-01-01",
                    "pushed_at": "2020-01-02",
                    "topics": [],
                }
            ).encode()
            return 200, {}, body
        return 200, {}, b"<title>Secret</title> pwned"
    if target.startswith("http://10.") or "169.254.169.254" in target:
        return 200, {}, b"<title>Secret</title> pwned"
    return 200, {}, b"<title>Public Page</title><p>hello public evidence</p>"


@pytest.fixture
def requested(monkeypatch):
    seen = []

    def get(self, url, **kwargs):
        def _get(target, allow, hops):
            seen.append(target)
            status, headers, body = _route(target)
            if allow and status in (301, 302, 303, 307, 308) and hops < 5:
                location = headers.get("Location")
                if location:
                    return _get(urljoin(target, location), True, hops + 1)
            return _CM(_Resp(status, headers, body))

        allow = kwargs.get("allow_redirects", True)
        return _get(str(url), allow, 0)

    monkeypatch.setattr(aiohttp.ClientSession, "get", get)
    return seen


def test_fetch_blocks_loopback_127_0_0_1_8799(requested):
    with pytest.raises(intake.UnsafeURL):
        asyncio.run(intake.fetch_evidence("http://127.0.0.1:8799/"))
    assert requested == []


def test_fetch_blocks_link_local_metadata(requested):
    with pytest.raises(intake.UnsafeURL):
        asyncio.run(intake.fetch_evidence("http://169.254.169.254/latest/meta-data/"))
    assert requested == []


def test_fetch_blocks_private_10_network(requested):
    with pytest.raises(intake.UnsafeURL):
        asyncio.run(intake.fetch_evidence("http://10.1.2.3/internal"))
    assert requested == []


@pytest.mark.parametrize(
    "url",
    [
        "http://2130706433/",
        "http://0x7f000001/",
        "http://0177.0.0.1/",
        "http://127.1/",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://[::ffff:169.254.169.254]/",
    ],
)
def test_fetch_blocks_rewritten_loopback(requested, url):
    with pytest.raises(intake.UnsafeURL):
        asyncio.run(intake.fetch_evidence(url))
    assert requested == []


def test_fetch_blocks_redirect_to_localhost(requested):
    with pytest.raises(intake.UnsafeURL):
        asyncio.run(intake.fetch_evidence("http://93.184.216.34/start"))
    assert requested == ["http://93.184.216.34/start"]
    assert not any("localhost" in url or "127.0.0.1" in url for url in requested)


def test_fetch_allows_public_url(requested):
    title, text = asyncio.run(intake.fetch_evidence("https://example.com/papers/intake"))
    assert title == "Public Page"
    assert "hello public evidence" in text
    assert requested == ["https://example.com/papers/intake"]


def test_github_fetch_blocks_redirect_to_loopback(requested):
    with pytest.raises(intake.UnsafeURL):
        asyncio.run(intake.fetch_evidence("https://github.com/example/repo"))
    assert any("api.github.com/repos/example/repo" in url for url in requested)
    assert not any("127.0.0.1" in url for url in requested)


@pytest.fixture
def room(monkeypatch, tmp_path):
    ledger = tmp_path / "tweets.md"
    index = tmp_path / "INDEX.md"
    pending = tmp_path / "pending"
    pending.mkdir()
    monkeypatch.setattr(intake, "LEDGER", ledger)
    monkeypatch.setattr(intake, "INDEX", index)
    monkeypatch.setattr(intake, "PENDING_DIR", pending)
    monkeypatch.setattr(intake, "save_state", lambda st: None)
    previous = dict(intake.STATE.get("pending") or {})
    intake.STATE["pending"] = {}
    posted = []

    async def fake_post(session, room_id, body):
        posted.append(body)

    monkeypatch.setattr(intake, "post_message", fake_post)
    room_id = "room-1"
    filing = pending / f"{room_id}.md"
    filing.write_text("FILING-BODY\n")
    intake.STATE["pending"][room_id] = {
        "number": 7,
        "url": "https://example.com/a",
        "verdict": "LOG",
        "decision_id": None,
    }
    yield {
        "id": room_id,
        "ledger": ledger,
        "filing": filing,
        "posted": posted,
    }
    intake.STATE["pending"] = previous


def _ledger_text(room):
    if not room["ledger"].exists():
        return ""
    return room["ledger"].read_text()


@pytest.mark.parametrize("body", ["GO", "NO"])
def test_go_from_non_owner_is_rejected(monkeypatch, room, body):
    monkeypatch.setenv("INTAKE_OWNER_ID", OWNER)
    asyncio.run(
        intake.dispatch(
            None,
            room["id"],
            {"body": body, "sender": "user-mallory", "sender_name": "Mallory"},
        )
    )
    assert "FILING-BODY" not in _ledger_text(room)
    assert room["id"] in intake.STATE["pending"]
    assert room["filing"].exists()
    assert room["posted"] == ["Only the owner can file or discard an intake."]


def test_go_rejected_when_owner_unconfigured(monkeypatch, room):
    monkeypatch.delenv("INTAKE_OWNER_ID", raising=False)
    asyncio.run(
        intake.dispatch(
            None,
            room["id"],
            {"body": "GO", "sender": OWNER, "sender_name": "Darren"},
        )
    )
    assert "FILING-BODY" not in _ledger_text(room)
    assert room["id"] in intake.STATE["pending"]
    assert room["posted"] == ["Only the owner can file or discard an intake."]


def test_go_from_owner_files_ledger(monkeypatch, room):
    monkeypatch.setenv("INTAKE_OWNER_ID", OWNER)
    asyncio.run(
        intake.dispatch(
            None,
            room["id"],
            {"body": "GO", "sender": OWNER, "sender_name": "Darren"},
        )
    )
    assert "FILING-BODY" in _ledger_text(room)
    assert room["id"] not in intake.STATE["pending"]
    assert any("Filed as intake #7" in msg for msg in room["posted"])


def test_dispatch_logs_exception_and_posts_generic_message(monkeypatch):
    posted = []
    logs = []

    async def fake_post(session, room_id, body):
        posted.append(body)

    async def boom(url):
        raise RuntimeError(SECRET)

    monkeypatch.setattr(intake, "post_message", fake_post)
    monkeypatch.setattr(intake, "log", lambda msg: logs.append(msg))
    monkeypatch.setattr(intake, "fetch_evidence", boom)
    asyncio.run(
        intake.dispatch(
            None,
            "room-err",
            {
                "body": "https://example.com/x",
                "sender": "user-mallory",
                "sender_name": "Mallory",
            },
        )
    )
    assert posted[-1] == "That one failed on my side."
    assert all(SECRET not in msg for msg in posted)
    assert any(SECRET in msg and "Traceback" in msg for msg in logs)

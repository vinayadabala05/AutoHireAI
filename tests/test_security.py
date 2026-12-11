"""Security: encrypted login storage and the local-only dashboard guard."""

import json
import sys
from pathlib import Path

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI

from app.browser_automation.board_sessions import BoardSessionManager
from app.browser_automation.flows.workday import WorkdayAccounts
from app.core import secure_store
from app.core.local_guard import LocalAccessGuard

SECRET_COOKIE = "AQEDATsecretLinkedInCookieValue"


# --------------------------------------------------------------------------- secure_store


@pytest.fixture(params=["native", "fernet"])
def scheme(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> str:
    if request.param == "fernet":
        monkeypatch.setenv("AUTOHIRE_SECRET_KEY", Fernet.generate_key().decode())
    else:
        monkeypatch.delenv("AUTOHIRE_SECRET_KEY", raising=False)
        monkeypatch.setenv("AUTOHIRE_KEY_FILE", str(tmp_path / "key" / "secret.key"))
    return request.param


def test_round_trip_and_no_plain_text_on_disk(tmp_path: Path, scheme: str) -> None:
    path = tmp_path / "storage_state.json"
    secure_store.write_json(path, {"cookies": [{"name": "li_at", "value": SECRET_COOKIE}]})
    raw = path.read_bytes()
    assert raw.startswith(secure_store.MAGIC)
    assert SECRET_COOKIE.encode() not in raw
    assert b"li_at" not in raw
    assert secure_store.read_json(path)["cookies"][0]["value"] == SECRET_COOKIE
    if scheme == "native" and sys.platform == "win32":
        assert raw[len(secure_store.MAGIC) : len(secure_store.MAGIC) + 1] == b"D"


def test_plain_text_files_are_migrated(tmp_path: Path, scheme: str) -> None:
    path = tmp_path / "sessions" / "naukri" / "storage_state.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"cookies": [{"value": SECRET_COOKIE}]}), encoding="utf-8")
    assert secure_store.encrypt_existing(tmp_path / "sessions") == 1
    assert SECRET_COOKIE.encode() not in path.read_bytes()
    assert secure_store.read_json(path)["cookies"][0]["value"] == SECRET_COOKIE
    assert secure_store.encrypt_existing(tmp_path / "sessions") == 0


def test_wrong_key_cannot_decrypt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUTOHIRE_SECRET_KEY", Fernet.generate_key().decode())
    path = tmp_path / "accounts.json"
    secure_store.write_json(path, {"acme": {"password": "x"}})
    monkeypatch.setenv("AUTOHIRE_SECRET_KEY", Fernet.generate_key().decode())
    with pytest.raises(secure_store.SecretStoreError):
        secure_store.read_json(path)


class _Context:
    async def storage_state(self, path: str | None = None) -> dict:
        assert path is None, "sessions must never be written by Playwright as plain text"
        return {
            "cookies": [
                {"name": "li_at", "value": SECRET_COOKIE, "domain": ".linkedin.com", "expires": -1}
            ],
            "origins": [],
        }


async def test_board_session_is_saved_encrypted(tmp_path: Path) -> None:
    manager = BoardSessionManager(tmp_path / "sessions")
    await manager._save("linkedin", _Context())
    path = manager.storage_state_path("linkedin")
    assert SECRET_COOKIE.encode() not in path.read_bytes()
    assert manager.load_state("linkedin")["cookies"][0]["value"] == SECRET_COOKIE
    info = manager.offline_check("linkedin")
    assert info.connected and info.valid is True


async def test_unreadable_session_counts_as_not_logged_in(tmp_path: Path) -> None:
    manager = BoardSessionManager(tmp_path / "sessions")
    path = manager.storage_state_path("naukri")
    path.parent.mkdir(parents=True)
    path.write_bytes(secure_store.MAGIC + b"Fgarbage")
    assert manager.load_state("naukri") is None
    assert manager.offline_check("naukri").valid is False


async def test_connect_removes_browser_profile(tmp_path: Path) -> None:
    from contextlib import asynccontextmanager

    class Page:
        url = "https://www.linkedin.com/feed/"

        async def goto(self, *_a: object, **_k: object) -> None: ...

        def locator(self, _s: str) -> "Page":
            return self

        async def count(self) -> int:
            return 1

    class Ctx(_Context):
        pages = [Page()]

    @asynccontextmanager
    async def launcher(profile: Path, _headless: bool):  # type: ignore[no-untyped-def]
        (profile / "Cookies").write_text("chromium cookie db", encoding="utf-8")
        yield Ctx()

    manager = BoardSessionManager(tmp_path / "sessions", launcher=launcher, poll_seconds=0)
    status = await manager.connect("linkedin", timeout_seconds=5)
    assert status.state == "connected"
    assert not (manager.board_dir("linkedin") / "profile").exists()
    assert manager.has_session("linkedin")


def test_workday_passwords_are_encrypted(tmp_path: Path) -> None:
    accounts = WorkdayAccounts(tmp_path / "workday" / "accounts.json")
    created = accounts.create("acme.wd5", "me@example.com")
    raw = accounts.path.read_bytes()
    assert created["password"].encode() not in raw
    assert b"me@example.com" not in raw
    assert accounts.get("acme.wd5")["password"] == created["password"]


# --------------------------------------------------------------------------- guard


def _app(**guard: object) -> LocalAccessGuard:
    app = FastAPI()

    @app.get("/health")
    async def health() -> dict:
        return {"ok": True}

    @app.get("/api/v1/profile")
    async def profile() -> dict:
        return {"name": "me"}

    @app.post("/api/v1/jobs/apply-all")
    async def apply_all() -> dict:
        return {"queued": 3}

    @app.get("/app/")
    async def dashboard() -> dict:
        return {"page": "dashboard"}

    @app.get("/api/v1/jobs/x/resume.html")
    async def resume() -> dict:
        return {}

    return LocalAccessGuard(app, **guard)  # type: ignore[arg-type]


def _client(app: LocalAccessGuard, ip: str = "127.0.0.1", host: str = "127.0.0.1:8000"):
    transport = httpx.ASGITransport(app=app, client=(ip, 5000))
    return httpx.AsyncClient(transport=transport, base_url=f"http://{host}")


async def test_local_requests_work() -> None:
    async with _client(_app()) as c:
        assert (await c.get("/api/v1/profile")).status_code == 200
        assert (await c.post("/api/v1/jobs/apply-all")).status_code == 200
    async with _client(_app(), host="localhost:8000") as c:
        assert (await c.get("/api/v1/profile")).status_code == 200


async def test_other_computers_are_refused() -> None:
    async with _client(_app(), ip="192.168.1.20") as c:
        assert (await c.get("/api/v1/profile")).status_code == 403
        assert (await c.get("/app/")).status_code == 403
    # remote access needs both the switch and a token
    async with _client(_app(allow_remote=True), ip="192.168.1.20") as c:
        assert (await c.get("/api/v1/profile")).status_code == 403


async def test_dns_rebinding_host_is_refused() -> None:
    async with _client(_app(), host="evil.example:8000") as c:
        assert (await c.get("/api/v1/profile")).status_code == 403
    async with _client(_app(allowed_hosts=["autohire.local"]), host="autohire.local:8000") as c:
        assert (await c.get("/api/v1/profile")).status_code == 200


async def test_other_websites_cannot_use_the_api() -> None:
    async with _client(_app()) as c:
        r = await c.post("/api/v1/jobs/apply-all", headers={"Origin": "https://evil.example"})
        assert r.status_code == 403
        r = await c.post("/api/v1/jobs/apply-all", headers={"Sec-Fetch-Site": "cross-site"})
        assert r.status_code == 403
        r = await c.post("/api/v1/jobs/apply-all", headers={"Origin": "null"})
        assert r.status_code == 403
        r = await c.get("/api/v1/profile", headers={"Origin": "https://evil.example"})
        assert r.status_code == 403
        # a link from another site may open the dashboard page, but not call the API
        nav = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"}
        assert (await c.get("/app/", headers=nav)).status_code == 200
        assert (await c.get("/api/v1/profile", headers=nav)).status_code == 403
        # the dashboard itself
        same = {"Origin": "http://127.0.0.1:8000", "Sec-Fetch-Site": "same-origin"}
        assert (await c.post("/api/v1/jobs/apply-all", headers=same)).status_code == 200


async def test_token_mode() -> None:
    token = "s3cret-token-value"
    app = _app(token=token, allow_remote=True)
    async with _client(app, ip="10.0.0.9") as c:
        assert (await c.get("/api/v1/profile")).status_code == 401
        assert (await c.get("/health")).status_code == 200
        r = await c.get("/api/v1/profile", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200
        assert (
            await c.get("/api/v1/profile", headers={"Authorization": "Bearer nope"})
        ).status_code == 401
        r = await c.get(f"/app/?token={token}")
        assert r.status_code == 303 and r.headers["location"] == "/app/"
        assert (
            "HttpOnly" in r.headers["set-cookie"] and "SameSite=Strict" in r.headers["set-cookie"]
        )
        c.cookies.set("autohire_token", token)
        assert (await c.get("/api/v1/profile")).status_code == 200


async def test_security_headers() -> None:
    async with _client(_app()) as c:
        page = await c.get("/app/")
        assert "frame-ancestors 'self'" in page.headers["content-security-policy"]
        assert "connect-src 'self'" in page.headers["content-security-policy"]
        assert page.headers["x-content-type-options"] == "nosniff"
        assert page.headers["x-frame-options"] == "SAMEORIGIN"
        doc = await c.get("/api/v1/jobs/x/resume.html")
        assert doc.headers["content-security-policy"].startswith("default-src 'none'")


async def test_real_app_is_guarded() -> None:
    from app.main import create_app

    async with _client(create_app(), ip="192.168.1.20") as c:  # type: ignore[arg-type]
        assert (await c.get("/api/v1/jobs")).status_code == 403

"""Keep the dashboard and its API private to this computer.

The API can read your profile, change settings, start applications and open
job-board logins, so it must only answer you. This middleware enforces:

1. **This computer only.** Requests from other machines (same Wi-Fi, LAN,
   internet) are refused unless `DASHBOARD_ALLOW_REMOTE=true` *and*
   `DASHBOARD_TOKEN` is set, in which case every remote request needs the token.
2. **No DNS rebinding.** The `Host` header must be `localhost`, `127.0.0.1`,
   `[::1]` or a name in `DASHBOARD_ALLOWED_HOSTS`, so a malicious website
   cannot point its own domain at 127.0.0.1 and read the API.
3. **No cross-site requests.** A page on another website cannot make your
   browser call the API (`Sec-Fetch-Site` / `Origin` checks), so visiting a
   bad site cannot press "Apply to all" or change your settings.
4. **Optional token** (`DASHBOARD_TOKEN`) for every request, sent as
   `Authorization: Bearer <token>`, an `autohire_token` cookie, or once as
   `/app/?token=<token>` (which sets the cookie).
5. **Browser hardening headers**: no framing by other sites, a strict
   Content-Security-Policy on the dashboard, no MIME sniffing, no referrer.

Command-line tools on this computer (curl, the CLI, tests) send no `Origin`
or `Sec-Fetch-Site` header and are unaffected by rule 3.
"""

from __future__ import annotations

import hmac
import json
from collections.abc import Awaitable, Callable, MutableMapping
from http.cookies import SimpleCookie
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

LOOPBACK_IPS = {"127.0.0.1", "::1", "::ffff:127.0.0.1"}
LOCAL_NAMES = {"localhost", "127.0.0.1", "::1"}
TEST_CLIENT = "testclient"  # Starlette TestClient; never a real socket address
COOKIE = "autohire_token"
UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}

DASHBOARD_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
    "font-src 'self' https://fonts.gstatic.com; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "frame-src 'self'; "
    "frame-ancestors 'self'; "
    "form-action 'self'; "
    "base-uri 'none'; "
    "object-src 'none'"
)
# Generated resume / cover-letter pages: no scripts at all.
DOCUMENT_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; img-src data:; frame-ancestors 'self'"
)


def _hostname(host_header: str) -> str:
    host = host_header.strip().lower()
    if host.startswith("["):  # [::1]:8000
        return host[1 : host.find("]")] if "]" in host else host
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


class LocalAccessGuard:
    def __init__(
        self,
        app: ASGIApp,
        *,
        token: str = "",
        allow_remote: bool = False,
        allowed_hosts: list[str] | None = None,
        exempt_paths: tuple[str, ...] = ("/health",),
    ) -> None:
        self.app = app
        self.token = token.strip()
        self.allow_remote = allow_remote
        self.allowed_hosts = {h.strip().lower() for h in (allowed_hosts or []) if h.strip()}
        self.exempt_paths = exempt_paths

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        path: str = scope.get("path", "")
        method: str = scope.get("method", "GET").upper()
        client = (scope.get("client") or ("", 0))[0]
        is_test = client == TEST_CLIENT
        is_local = client in LOOPBACK_IPS or is_test

        # 1. this computer only
        if not is_local and not (self.allow_remote and self.token):
            await _deny(send, 403, "Auto Apply only accepts connections from this computer.")
            return

        # 2. DNS rebinding
        hostname = _hostname(headers.get("host", ""))
        host_ok = (
            hostname in LOCAL_NAMES
            or hostname in self.allowed_hosts
            or (is_test and hostname == "testserver")
        )
        if not host_ok:
            await _deny(
                send, 403, "Unexpected Host header. Open the dashboard at http://127.0.0.1."
            )
            return

        # 3. cross-site requests
        fetch_site = headers.get("sec-fetch-site", "")
        navigation = (
            method == "GET"
            and headers.get("sec-fetch-mode") == "navigate"
            and not path.startswith("/api/")
        )
        if not navigation:
            if fetch_site in ("cross-site", "same-site"):
                await _deny(send, 403, "Requests from other websites are blocked.")
                return
            origin = headers.get("origin")
            foreign = origin is not None and (
                origin == "null"
                or urlsplit(origin).netloc.lower() != headers.get("host", "").lower()
            )
            if foreign and (method in UNSAFE or path.startswith("/api/")):
                await _deny(send, 403, "Requests from other websites are blocked.")
                return

        # 4. token
        if self.token and not path.startswith(self.exempt_paths):
            query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
            from_query = (query.get("token") or [""])[0]
            if from_query and hmac.compare_digest(from_query, self.token) and method == "GET":
                rest = {k: v for k, v in query.items() if k != "token"}
                location = path + ("?" + urlencode(rest, doseq=True) if rest else "")
                await _redirect(send, location, _cookie_header(self.token))
                return
            if not self._has_token(headers):
                await _deny(
                    send, 401, "Open the dashboard with /app/?token=<your DASHBOARD_TOKEN>."
                )
                return

        await self.app(scope, receive, _with_headers(send, path))

    def _has_token(self, headers: dict[str, str]) -> bool:
        auth = headers.get("authorization", "")
        if auth.lower().startswith("bearer ") and hmac.compare_digest(auth[7:].strip(), self.token):
            return True
        cookie = SimpleCookie()
        try:
            cookie.load(headers.get("cookie", ""))
        except Exception:
            return False
        morsel = cookie.get(COOKIE)
        return bool(morsel and hmac.compare_digest(morsel.value, self.token))


def _cookie_header(token: str) -> str:
    return f"{COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age=2592000"


def _security_headers(path: str) -> list[tuple[bytes, bytes]]:
    base = [
        (b"x-content-type-options", b"nosniff"),
        (b"referrer-policy", b"no-referrer"),
        (b"x-frame-options", b"SAMEORIGIN"),
        (b"cross-origin-opener-policy", b"same-origin"),
        (b"cross-origin-resource-policy", b"same-origin"),
    ]
    if path.endswith(("/resume.html", "/cover_letter.html")):
        base.append((b"content-security-policy", DOCUMENT_CSP.encode()))
    elif path == "/" or path.startswith("/app"):
        base.append((b"content-security-policy", DASHBOARD_CSP.encode()))
    return base


def _with_headers(send: Send, path: str) -> Send:
    extra = _security_headers(path)

    async def wrapped(message: Message) -> None:
        if message["type"] == "http.response.start":
            existing = {k.lower() for k, _ in message.get("headers", [])}
            message["headers"] = list(message.get("headers", [])) + [
                (k, v) for k, v in extra if k not in existing
            ]
        await send(message)

    return wrapped


async def _deny(send: Send, status: int, detail: str) -> None:
    body = json.dumps({"detail": detail}).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                *_security_headers(""),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


async def _redirect(send: Send, location: str, cookie: str) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": 303,
            "headers": [
                (b"location", location.encode()),
                (b"set-cookie", cookie.encode()),
                (b"content-length", b"0"),
                *_security_headers(""),
            ],
        }
    )
    await send({"type": "http.response.body", "body": b""})

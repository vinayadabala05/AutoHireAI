"""Helpers for job-board provider tests: an in-process `httpx.MockTransport`.

No test using these helpers can reach the network: every request is answered
by the handler (unmatched requests raise), and the transport is injected
straight into the provider.
"""

import json
from collections.abc import Callable
from typing import Any

import httpx

from app.job_discovery.providers.search_base import BOARD_NAMES

Route = Callable[[httpx.Request], httpx.Response]


class RecordingTransport(httpx.MockTransport):
    """A `MockTransport` that remembers every request it answered."""

    def __init__(self, handler: Route) -> None:
        self.requests: list[httpx.Request] = []

        def _record(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return handler(request)

        super().__init__(_record)


def json_response(payload: Any, status: int = 200) -> httpx.Response:
    return httpx.Response(
        status, content=json.dumps(payload).encode(), headers={"content-type": "application/json"}
    )


def html_response(body: str, status: int = 200) -> httpx.Response:
    return httpx.Response(status, text=body, headers={"content-type": "text/html"})


def static(response: httpx.Response) -> RecordingTransport:
    return RecordingTransport(lambda request: response)


def raising(exc: Exception) -> RecordingTransport:
    def _raise(request: httpx.Request) -> httpx.Response:
        raise exc

    return RecordingTransport(_raise)


def assert_contract(job: Any) -> None:
    """Every discovered job honours the board/apply_url/easy_apply metadata contract."""
    assert job.metadata["board"] in BOARD_NAMES
    assert isinstance(job.metadata["apply_url"], str) and job.metadata["apply_url"]
    assert isinstance(job.metadata["easy_apply"], bool)

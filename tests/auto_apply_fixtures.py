"""Fake Playwright page for the multi-step auto-apply flows.

No browser and no network: a `FlowFakePage` holds which selectors are
"present", the form fields the in-page scanner would return, and the
visible body text; clicks can run hooks that change that state (e.g.
clicking "Next" shows the next step, clicking Submit shows a confirmation).
"""

from collections.abc import Callable
from pathlib import Path
from typing import Any

from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from app.browser_automation.smart_filler import SCAN_FIELDS_JS


def field(
    label: str,
    selector: str,
    *,
    input_type: str = "text",
    required: bool = False,
    options: list[str] | None = None,
    option_selectors: list[str] | None = None,
    value: str = "",
    name: str = "",
) -> dict[str, Any]:
    return {
        "label": label,
        "name": name,
        "id": "",
        "placeholder": "",
        "aria_label": "",
        "input_type": input_type,
        "options": options or [],
        "option_selectors": option_selectors or [],
        "required": required,
        "selector": selector,
        "value": value,
    }


class _Ctx:
    async def __aenter__(self) -> "_Ctx":
        return self

    async def __aexit__(self, *args: object) -> bool:
        return False


class _PopupCtx:
    async def __aenter__(self) -> "_PopupCtx":
        return self

    async def __aexit__(self, *args: object) -> bool:
        raise PlaywrightTimeoutError("no popup")


class FlowFakeLocator:
    def __init__(self, page: "FlowFakePage", selector: str) -> None:
        self._page = page
        self.selector = selector

    @property
    def first(self) -> "FlowFakeLocator":
        return self

    async def count(self) -> int:
        return 1 if self.selector in self._page.present else 0

    async def is_visible(self) -> bool:
        return True

    async def click(self, **kwargs: object) -> None:
        await self._page.click(self.selector)

    async def fill(self, value: str, **kwargs: object) -> None:
        self._page.filled[self.selector] = value

    async def select_option(self, label: str) -> None:
        self._page.filled[self.selector] = label

    async def check(self) -> None:
        self._page.checked.add(self.selector)

    async def uncheck(self) -> None:
        self._page.checked.discard(self.selector)

    async def set_input_files(self, path: str) -> None:
        self._page.uploads[self.selector] = path

    async def get_attribute(self, name: str) -> str | None:
        return self._page.attributes.get((self.selector, name))

    async def input_value(self) -> str:
        return self._page.filled.get(self.selector, "")


class FlowFakeContext:
    def __init__(self) -> None:
        self.storage_calls: list[str] = []

    async def storage_state(self, path: str | None = None) -> dict:
        state: dict = {"cookies": [], "origins": []}
        self.storage_calls.append(path or "<memory>")
        if path:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_text('{"cookies": []}', encoding="utf-8")
        return state


class FlowFakePage:
    def __init__(self, url: str = "about:blank") -> None:
        self.url = url
        self.present: set[str] = set()
        self.fields: list[dict[str, Any]] = []
        self.body_text = ""
        self.chat_state: dict[str, Any] = {}
        self.attributes: dict[tuple[str, str], str] = {}
        self.filled: dict[str, str] = {}
        self.checked: set[str] = set()
        self.uploads: dict[str, str] = {}
        self.clicked: list[str] = []
        self.goto_calls: list[str] = []
        self.on_click: dict[str, Callable[[FlowFakePage], None]] = {}
        self.on_goto: Callable[[FlowFakePage, str], None] | None = None
        self.closed = False
        self.context = FlowFakeContext()

    def locator(self, selector: str) -> FlowFakeLocator:
        return FlowFakeLocator(self, selector)

    async def goto(self, url: str, **kwargs: object) -> None:
        self.goto_calls.append(url)
        self.url = url
        if self.on_goto is not None:
            self.on_goto(self, url)

    async def click(self, selector: str, **kwargs: object) -> None:
        self.clicked.append(selector)
        hook = self.on_click.get(selector)
        if hook is not None:
            hook(self)

    async def evaluate(self, script: str, arg: Any = None) -> Any:
        if script == SCAN_FIELDS_JS:
            return [dict(f) for f in self.fields]
        if "innerText" in script and "slice(0, 4000)" in script:
            return self.body_text
        if "sel.question" in script:
            return dict(self.chat_state)
        return None

    async def title(self) -> str:
        return ""

    def expect_navigation(self, **kwargs: object) -> _Ctx:
        return _Ctx()

    def expect_popup(self, **kwargs: object) -> _PopupCtx:
        return _PopupCtx()

    async def wait_for_selector(self, selector: str, **kwargs: object) -> None:
        return None

    async def wait_for_load_state(self, *args: object, **kwargs: object) -> None:
        return None

    async def screenshot(self, path: str, **kwargs: object) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_bytes(b"png")

    async def close(self) -> None:
        self.closed = True


class FakePagePool:
    """`PagePool` handing out one prepared page; records how it was asked for."""

    def __init__(self, page: FlowFakePage) -> None:
        self.page = page
        self.requests: list[tuple[str | None, bool]] = []
        self.saved: list[str] = []

    async def new_page(self, session_key: str | None, headless: bool) -> FlowFakePage:
        self.requests.append((session_key, headless))
        return self.page

    async def save_session(self, session_key: str, page: FlowFakePage) -> None:
        self.saved.append(session_key)

    async def close(self) -> None:
        return None

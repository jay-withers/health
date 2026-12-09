"""Browser tests: the real app under uvicorn, driven by Chromium.

They catch what only a browser sees, such as a CSP-blocked script. Skipped
locally without Chromium (`make e2e` installs it); CI fails rather than skips.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterator

import pytest
from appkit import testing
from playwright.sync_api import BrowserType, Page

PASSCODE = "e2e-passcode"


@pytest.fixture(scope="session")
def browser_type(browser_type: BrowserType) -> BrowserType:
    """pytest-playwright's, checked before its `browser` fixture launches."""
    testing.require_browser(browser_type)
    return browser_type


@pytest.fixture(scope="session")
def base_url(browser_type: BrowserType, tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """pytest-playwright's base URL: health serving a freshly seeded log."""
    env: dict[str, str | None] = {
        "APP_PASSCODE": PASSCODE,
        "REQUIRE_PASSCODE": "true",
        "LOCAL_STATE_PATH": str(tmp_path_factory.mktemp("e2e") / "log.json"),
        # Set here: the server starts before `fake_secrets`. Empty, not removed,
        # or Settings would read a developer's `.env`.
        "STATE_CONTAINER_URL": "",
        "KEY_VAULT_URI": "",
        "AZURE_CLIENT_ID": "",
        "APPLICATIONINSIGHTS_CONNECTION_STRING": "",
        "CSP_FORM_ACTION": "",
        # Shown beside the app's name, so the header is as wide as when deployed.
        "IMAGE_TAG": "v0.100.0",
    }
    health = testing.console_script("health")
    seeded = subprocess.run(
        [health, "seed", "--force"],
        env={k: v for k, v in {**os.environ, **env}.items() if v is not None},
        capture_output=True,
        text=True,
    )
    if seeded.returncode != 0:
        pytest.fail(f"health seed failed:\n{seeded.stdout}{seeded.stderr}", pytrace=False)
    with testing.live_server(
        [health, "serve", "--host", "{host}", "--port", "{port}"], env=env
    ) as url:
        yield url


@pytest.fixture(autouse=True)
def console_errors(page: Page) -> Iterator[list[str]]:
    """Every journey ends with no console error: a CSP block is one."""
    errors = testing.watch_console(page)
    yield errors
    assert errors == [], errors


@pytest.fixture
def signed_in(page: Page) -> Page:
    testing.log_in(page, PASSCODE)
    return page

"""Browser tests: the real app under uvicorn, driven by Chromium.

They catch what only a browser sees, such as a CSP-blocked script. Skipped
locally without Chromium (`make e2e` installs it); CI fails rather than skips.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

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
def server_env(
    browser_type: BrowserType, no_dotenv: None, tmp_path_factory: pytest.TempPathFactory
) -> dict[str, str]:
    """The environment of a server with a freshly seeded log."""
    env = {
        "APP_PASSCODE": PASSCODE,
        "REQUIRE_PASSCODE": "true",
        "LOCAL_STATE_PATH": str(tmp_path_factory.mktemp("e2e") / "log.json"),
        # Set here: the server starts before `fake_secrets`.
        "STATE_BUCKET": "",
        "GCP_PROJECT": "",
        "K_SERVICE": "",
        "CLOUD_RUN_JOB": "",
        "CONTAINER_APP_NAME": "",
        "LOG_CONTAINER_URL": "",
        "AZURE_CLIENT_ID": "",
        "KEY_VAULT_URI": "",
        "MICROSOFT_CLIENT_ID": "",
        "MICROSOFT_TENANT_ID": "",
        "MICROSOFT_ALLOWED_OBJECT_IDS": "",
        "MICROSOFT_SIGN_IN_KEY": "",
        "REPLICA_CONTAINER_URL": "",
        "REPLICA_TENANT_ID": "",
        "REPLICA_CLIENT_ID": "",
        "FAILOVER_URL": "",
        "FAILOVER_ADMIN_TOKEN": "",
        "CSP_FORM_ACTION": "",
        "PUBLIC_URL": "",
        "GOOGLE_SIGN_IN": "",
        "SENTRY_DSN": "",
        # Shown beside the app's name, so the header is as wide as when deployed.
        "IMAGE_TAG": "v0.100.0",
    }
    seeded = subprocess.run(
        [testing.console_script("health"), "seed", "--force"],
        env={**os.environ, **env},
        capture_output=True,
        text=True,
    )
    if seeded.returncode != 0:
        pytest.fail(f"health seed failed:\n{seeded.stdout}{seeded.stderr}", pytrace=False)
    return env


@pytest.fixture(scope="session")
def base_url(server_env: dict[str, str]) -> Iterator[str]:
    """pytest-playwright's base URL: health serving the seeded log."""
    argv = [testing.console_script("health"), "serve", "--host", "{host}", "--port", "{port}"]
    with testing.live_server(argv, env=server_env) as url:
        yield url


@pytest.fixture(scope="session")
def google_url(server_env: dict[str, str]) -> Iterator[str]:
    """The app again, with Google sign-in set up."""
    argv = [sys.executable, "-m", "tests.e2e.google_app", "{port}"]
    root = str(Path(__file__).resolve().parents[2])
    with testing.live_server(argv, env={**server_env, "PYTHONPATH": root}) as url:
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

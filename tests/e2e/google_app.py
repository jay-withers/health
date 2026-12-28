"""The app with Google sign-in set up and a fake Google beside it: `google_app.py <port>`."""

import os
import sys

from appkit import googlesignin
from fastapi import Request
from fastapi.responses import RedirectResponse

from health.api.main import app
from health.cli import main
from tests import fake_google


@app.get("/fake-google")
def approve(request: Request) -> RedirectResponse:
    return RedirectResponse(fake_google.approve(str(request.url)), 302)


port = sys.argv[1]
os.environ["PUBLIC_URL"] = f"http://127.0.0.1:{port}"
os.environ["GOOGLE_SIGN_IN"] = fake_google.config(fake_google.PERSON)
googlesignin.AUTHORIZE_URL = f"http://127.0.0.1:{port}/fake-google"
googlesignin.urlopen = fake_google.urlopen  # type: ignore[assignment]
# Importing the app has already read the settings.
fake_google.forget_settings()
sys.exit(main(["serve", "--host", "127.0.0.1", "--port", port]))

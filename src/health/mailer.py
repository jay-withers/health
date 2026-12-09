"""Email the weekly insight through Resend; only the scheduled run sends."""

from __future__ import annotations

import json
import urllib.request

from .model import Insight
from .settings import secret, settings

RESEND_URL = "https://api.resend.com/emails"


def send_insight(insight: Insight) -> None:
    """Email `insight` to INSIGHT-EMAIL-TO. Raises if it can't be sent."""
    cfg = settings()
    if not cfg.insight_email_from:
        raise RuntimeError("--email needs INSIGHT_EMAIL_FROM set")

    text = insight.summary
    if cfg.public_url:
        text += f"\n\n{cfg.public_url.rstrip('/')}/insights/ai"

    body = json.dumps(
        {
            "from": cfg.insight_email_from,
            # A secret, so a personal address stays out of the repo and Terraform state.
            "to": [secret("INSIGHT-EMAIL-TO")],
            "subject": f"Training insight, week of {insight.week_of}",
            "text": text,
        }
    ).encode("utf-8")

    request = urllib.request.Request(
        RESEND_URL,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {secret('RESEND-API-KEY')}",
            # Cloudflare in front of Resend 403s urllib's default User-Agent.
            "User-Agent": "health",
            # So a rerun of the same insight can't send it twice.
            "Idempotency-Key": f"insight-{insight.id}",
        },
    )
    # S310: a fixed https:// URL, not caller-supplied.
    with urllib.request.urlopen(request, timeout=30):  # noqa: S310
        pass

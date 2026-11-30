"""Send a finished report to Slack and email, as configured on the Settings page."""

from __future__ import annotations

import os
import smtplib
import ssl
from email.message import EmailMessage

import httpx

from watch.db import Settings
from watch.render import render_markdown


def deliver(cfg: Settings, run_id: int, report: str, sources: int, new_sources: int) -> list[str]:
    """Returns a list of delivery errors; an empty list means everything configured was sent."""
    errors = []
    link = f"{cfg.app_base_url.rstrip('/')}/runs/{run_id}"
    summary = _summary(report)

    if cfg.slack_webhook_url.strip():
        try:
            text = (
                f"*Competitor watch report #{run_id}* — {sources} sources, {new_sources} new\n\n"
                f"{summary}\n\n<{link}|Open the full report>"
            )
            httpx.post(cfg.slack_webhook_url.strip(), json={"text": text}, timeout=20).raise_for_status()
        except httpx.HTTPError as e:
            errors.append(f"Slack: {e}")

    recipients = [a.strip() for a in cfg.email_to.replace(";", ",").replace("\n", ",").split(",") if a.strip()]
    if recipients and cfg.smtp_host.strip():
        try:
            msg = EmailMessage()
            msg["Subject"] = f"Competitor watch report #{run_id}: {new_sources} new findings"
            msg["From"] = cfg.email_from or cfg.smtp_username
            msg["To"] = ", ".join(recipients)
            msg.set_content(f"{report}\n\nOpen in the app: {link}")
            html = render_markdown(report)
            msg.add_alternative(f'{html}<p><a href="{link}">Open in the app</a></p>', subtype="html")
            with smtplib.SMTP(cfg.smtp_host.strip(), cfg.smtp_port, timeout=30) as smtp:
                # Verify the server's certificate and hostname; without a context, starttls() checks neither.
                smtp.starttls(context=ssl.create_default_context())
                if cfg.smtp_username:
                    smtp.login(cfg.smtp_username, os.environ.get("SMTP_PASSWORD", ""))
                smtp.send_message(msg)
        except (smtplib.SMTPException, OSError) as e:
            errors.append(f"Email: {e}")

    return errors


def _summary(report: str) -> str:
    """The executive summary section, or the start of the report."""
    lines = report.splitlines()
    for i, line in enumerate(lines):
        if line.strip().lower().startswith("## executive summary"):
            body = []
            for nxt in lines[i + 1 :]:
                if nxt.startswith("## "):
                    break
                body.append(nxt)
            return "\n".join(body).strip()[:2500]
    return report[:1500]

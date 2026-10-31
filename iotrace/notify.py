"""Alert delivery: admins always (log / webhook / SMTP), job owners optionally.

Each (job, rule) pair is notified once per `renotify_s`, so a long-running bad job
does not flood inboxes.
"""

from __future__ import annotations

import logging
import smtplib
import time
from email.message import EmailMessage

import httpx

from .config import Settings
from .rules import Finding

log = logging.getLogger("iotrace.notify")


def owner_email_text(f: Finding) -> tuple[str, str]:
    subject = f"[IOTrace] A tip to speed up your job {f.job_id}"
    body = (
        f"Hi {f.user},\n\n"
        f"This is an automatic note from the storage team's monitoring. Your job {f.job_id} "
        f"is doing something that slows the shared file system down for you and other users:\n\n"
        f"  {f.title}: {f.explanation}\n\n"
        f"What usually fixes it:\n  {f.suggestion}\n\n"
        f"Nothing is wrong with your account and your job has not been touched. If you'd like "
        f"help, just reply to this email.\n\n-- HPC storage team (IOTrace)\n"
    )
    return subject, body


def admin_text(findings: list[Finding]) -> tuple[str, str]:
    crit = sum(f.severity == "critical" for f in findings)
    subject = f"[IOTrace] {len(findings)} new storage alert(s), {crit} critical"
    lines = [f"- [{f.severity.upper()}] {f.title} - job {f.job_id} ({f.user}/{f.account})\n"
             f"  {f.explanation}\n  Suggested fix: {f.suggestion}" for f in findings]
    return subject, "\n\n".join(lines) + "\n"


class Notifier:
    def __init__(self, s: Settings, renotify_s: int = 6 * 3600):
        self.s = s
        self.renotify_s = renotify_s
        self.sent: dict[tuple[str, str], float] = {}
        self.history: list[dict] = []

    def _new(self, findings: list[Finding], now: float) -> list[Finding]:
        fresh = [f for f in findings if (f.job_id, f.rule) not in self.sent
                 or now - self.sent[(f.job_id, f.rule)] >= self.renotify_s]
        for f in fresh:
            self.sent[(f.job_id, f.rule)] = now
        return fresh

    def _email(self, to: list[str], subject: str, body: str) -> None:
        if not self.s.smtp_host or not to:
            log.info("email (not sent, SMTP not configured) to=%s subject=%s", to, subject)
            return
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = self.s.smtp_from, ", ".join(to), subject
        msg.set_content(body)
        with smtplib.SMTP(self.s.smtp_host, self.s.smtp_port, timeout=20) as smtp:
            smtp.starttls()
            if self.s.smtp_user:
                smtp.login(self.s.smtp_user, self.s.smtp_password)
            smtp.send_message(msg)

    def handle(self, findings: list[Finding], now: float | None = None) -> list[Finding]:
        now = time.time() if now is None else now
        fresh = self._new(findings, now)
        if not fresh:
            return []
        subject, body = admin_text(fresh)
        ch = self.s.notify_channel
        try:
            if ch == "webhook" and self.s.notify_webhook_url:
                httpx.post(self.s.notify_webhook_url, timeout=15,
                           json={"text": subject, "alerts": [f.to_dict() for f in fresh]})
            elif ch == "smtp":
                self._email([a.strip() for a in self.s.admin_emails.split(",") if a.strip()], subject, body)
            else:
                for f in fresh:
                    log.warning("ALERT %s %s job=%s user=%s value=%.0f",
                                f.severity, f.rule, f.job_id, f.user, f.value)
            if self.s.notify_owners and self.s.user_email_domain:
                for f in fresh:
                    self._email([f"{f.user}@{self.s.user_email_domain}"], *owner_email_text(f))
        except Exception:
            log.exception("notification via %s failed", ch)
        self.history.extend({"time": now, **f.to_dict()} for f in fresh)
        del self.history[:-500]
        return fresh

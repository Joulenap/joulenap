"""Deliver notifications through Apprise.

Apprise's own ``notify()`` fans out to every URL and collapses the outcome into a single
bool, discarding each channel's exception. We instead drive one engine per channel and
capture Apprise's log records for the duration of that send, so a failure can name itself
("DNS did not resolve", "401 Unauthorized") instead of just "delivery failed". Engines are
built per-send from the live config, so a config change takes effect on the next
notification with no re-arming. The engine factory is injectable so tests can assert what
would be sent without hitting any real service.
"""

from __future__ import annotations

import ipaddress
import logging
import re
import socket
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import apprise

from ..config import Config, NotificationsConfig, Route
from ..db.models import RunStatus
from .apprise_urls import Channel, build_channels
from .messages import (
    RunContext,
    build_missed_backup_message,
    build_run_message,
    build_test_message,
)

if TYPE_CHECKING:
    from datetime import datetime

logger = logging.getLogger(__name__)

#: Apprise messages can be long and end in a stack-trace-ish tail; keep the UI readable.
_MAX_ERROR_LEN = 300


@dataclass
class ChannelResult:
    """How one channel fared. ``error`` is absent when Apprise gave no reason."""

    channel: str
    ok: bool
    error: str | None = None


@dataclass
class NotifyReport:
    """Outcome of a delivery attempt — drives the test endpoint's HTTP response."""

    sent: bool
    channels: int
    skipped: bool = False
    reason: str | None = None
    error: str | None = None
    results: list[ChannelResult] = field(default_factory=list)


class _LogCapture(logging.Handler):
    """Collects the WARNING/ERROR records Apprise emits while one send is in flight.

    The scheduler runs backup-cycle jobs on a worker thread, so a scheduled
    ``send_run_result()`` can overlap a manual ``send_test()`` from the web UI. The
    underlying "apprise" logger is process-global, so while both sends are in flight both
    handlers are attached at once and would each see the other's records. Recording the
    creating thread's ident and dropping any record emitted from a different thread keeps
    one send's failure reason from being attributed to the other's channel — do not remove
    this check as an unneeded "simplification", it is the only thing making capture
    thread-safe.

    This relies on the plugin logging from the calling thread, which holds only because we
    give each engine exactly one URL: Apprise dispatches a single server sequentially and
    only reaches for its thread pool with two or more. Batch several URLs into one engine
    and the reason would be logged off-thread, get dropped here, and every failure would
    report no reason at all.
    """

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.messages: list[str] = []
        self._owner_thread = threading.get_ident()

    def emit(self, record: logging.LogRecord) -> None:
        if record.thread != self._owner_thread:
            return
        self.messages.append(record.getMessage())


@contextmanager
def _captured_apprise_logs() -> Iterator[_LogCapture]:
    handler = _LogCapture()
    apprise_logger = logging.getLogger("apprise")
    apprise_logger.addHandler(handler)
    try:
        yield handler
    finally:
        apprise_logger.removeHandler(handler)


def _secrets(n: NotificationsConfig) -> list[str]:
    """Every configured secret, longest first so the longest match is scrubbed first."""
    values = [
        n.telegram.bot_token,
        n.email.smtp_password,
        n.email.smtp_user,
        n.discord.webhook_url,
        *n.custom_urls,
    ]
    return sorted((v for v in values if v), key=len, reverse=True)


def _scrub(message: str, secrets: list[str]) -> str:
    """Strip credentials out of an Apprise message before it reaches the UI or the log."""
    from urllib.parse import quote

    for secret in secrets:
        # ``_telegram_url`` builds tokens with ``quote(token, safe=':')`` (the colon is
        # structural), so a token containing ``/`` shows up percent-encoded but with the
        # colon intact — a form neither the raw secret nor a fully-escaped quote() matches.
        for form in (secret, quote(secret, safe=""), quote(secret, safe=":")):
            if form:
                message = message.replace(form, "***")
    # Catch anything left in ``//user:pass@host`` form (e.g. a secret we do not know about).
    message = re.sub(r"//[^/\s:@]+:[^/\s@]+@", "//***@", message)
    if len(message) > _MAX_ERROR_LEN:
        message = message[: _MAX_ERROR_LEN - 1] + "…"
    return message


def _dns_hint(channel: Channel) -> str | None:
    """Name the cause when a failed ntfy send was the container failing to resolve the host.

    Apprise reports a DNS failure and a refused port with the same "Connection error"
    wording. A self-hosted ntfy is often published only in a LAN resolver (Pi-hole, a
    router's local DNS) that the container does not use, or that a router's DNS-rebind
    protection filters, so the name resolves on the user's PC but not in here. Checked only
    after a failure, so a working channel pays nothing.
    """
    if channel.name != "ntfy":
        return None
    host = urlparse(channel.url).hostname
    if not host:
        return None
    try:
        ipaddress.ip_address(host)
        return None  # an IP address needs no lookup
    except ValueError:
        pass
    try:
        socket.getaddrinfo(host, None)
    except OSError:
        return (
            f"cannot resolve '{host}' from the Joulenap container: use the ntfy server's "
            "IP address, or give the container a DNS server that knows this name"
        )
    return None


class NotificationService:
    def __init__(self, apprise_factory: Callable[[], Any] = apprise.Apprise):
        self._apprise_factory = apprise_factory

    def send_run_result(self, ctx: RunContext) -> NotifyReport:
        """Notify the run outcome, honouring the per-route filter and the routing toggles."""
        config, run = ctx.config, ctx.run
        n = config.notifications
        # The per-route filter comes first so the skip reason names the actual cause: a user
        # who muted one noisy route hasn't disabled success notifications globally.
        if ctx.route is not None and not ctx.route.notify:
            return NotifyReport(
                sent=False, channels=0, skipped=True, reason=f"route '{ctx.route.id}' notify off"
            )
        # A success that left a PBS burning power is also news of a failure kind: nobody else
        # will switch that box off, so "only when something goes wrong" must still hear it.
        left_on_alert = bool(ctx.left_on) and n.on_failure
        if run.status == RunStatus.SUCCESS and not n.on_success and not left_on_alert:
            return NotifyReport(sent=False, channels=0, skipped=True, reason="on_success disabled")
        if run.status in (RunStatus.FAILURE, RunStatus.ABORTED) and not n.on_failure:
            return NotifyReport(sent=False, channels=0, skipped=True, reason="on_failure disabled")
        title, body = build_run_message(ctx)
        report = self._dispatch(build_channels(n), title, body, n)
        # A run notification has no UI: without this, a channel that silently stopped working
        # would never surface anywhere.
        for result in report.results:
            if not result.ok:
                logger.warning(
                    "notification channel %s failed: %s",
                    result.channel,
                    result.error or "no reason reported",
                )
        return report

    def send_alert(self, config: Config, title: str, body: str) -> NotifyReport:
        """Dispatch a pre-built ``(title, body)`` through the ``on_failure`` routing toggle.

        For failure-class startup alerts not tied to a completed Run — a scheduled backup
        missed while the process was down (BE-R1) or a run a restart interrupted (BE-R2). A
        user who muted failure alerts shouldn't be woken by these either."""
        n = config.notifications
        if not n.on_failure:
            return NotifyReport(sent=False, channels=0, skipped=True, reason="on_failure disabled")
        report = self._dispatch(build_channels(n), title, body, n)
        for result in report.results:
            if not result.ok:
                logger.warning(
                    "alert channel %s failed: %s",
                    result.channel,
                    result.error or "no reason reported",
                )
        return report

    def send_missed_backup(
        self,
        config: Config,
        route: Route,
        missed_at: datetime,
        last_run_at: datetime | None,
        next_at: datetime | None,
    ) -> NotifyReport:
        """Alert that a scheduled route was skipped while the process was down (BE-R1).

        Honours the route's own ``notify`` filter: a muted route stays muted even when the
        news is that it didn't run.
        """
        if not route.notify:
            return NotifyReport(
                sent=False, channels=0, skipped=True, reason=f"route '{route.id}' notify off"
            )
        title, body = build_missed_backup_message(config, route, missed_at, last_run_at, next_at)
        return self.send_alert(config, title, body)

    def send_test(self, config: Config) -> NotifyReport:
        """Send a test message to every configured channel, ignoring the routing toggles."""
        title, body = build_test_message(config)
        n = config.notifications
        return self._dispatch(build_channels(n), title, body, n)

    def _dispatch(
        self, channels: list[Channel], title: str, body: str, n: NotificationsConfig
    ) -> NotifyReport:
        if not channels:
            return NotifyReport(sent=False, channels=0, reason="no_channels")
        secrets = _secrets(n)
        results = [self._send_one(ch, title, body, secrets) for ch in channels]
        sent = all(r.ok for r in results)
        return NotifyReport(
            sent=sent,
            channels=len(results),
            error=None if sent else "delivery failed",
            results=results,
        )

    def _send_one(
        self, channel: Channel, title: str, body: str, secrets: list[str]
    ) -> ChannelResult:
        # ntfy (and any free-form custom URL) has no credential field, so the known-secret
        # list alone would not catch it if Apprise logged the full target URL. Scrubbing the
        # channel's own URL first closes that gap for every channel, not just ntfy.
        channel_secrets = [channel.url, *secrets]
        engine = self._apprise_factory()
        try:
            # ``add`` is inside the try as well: it is handed the URL, so an exception raised
            # from it is the one most likely to carry a secret in its message.
            if not engine.add(channel.url):
                return ChannelResult(channel=channel.name, ok=False, error="invalid URL")
            with _captured_apprise_logs() as captured:
                # Declare the body as plain text. Without this Apprise leaves it unconverted,
                # so an HTML-format channel (email, Telegram) renders our "\n" separators as
                # spaces and the whole body collapses onto one line. With it, Apprise turns
                # them into <br/> for HTML channels and leaves text/markdown ones untouched.
                ok = bool(
                    engine.notify(title=title, body=body, body_format=apprise.NotifyFormat.TEXT)
                )
        except Exception as exc:  # a broken channel must not stop the others
            return ChannelResult(
                channel=channel.name, ok=False, error=_scrub(str(exc), channel_secrets)
            )
        if ok:
            return ChannelResult(channel=channel.name, ok=True)
        reason = captured.messages[-1] if captured.messages else None
        return ChannelResult(
            channel=channel.name,
            ok=False,
            error=_dns_hint(channel) or (_scrub(reason, channel_secrets) if reason else None),
        )

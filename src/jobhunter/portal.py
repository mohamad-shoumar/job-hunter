"""Job-site accounts (Workday, SuccessFactors, Taleo, iCIMS...): the email half.

Many employers' application sites want an account first, one per employer. The browser half is the
Chrome extension in `extension/portal-signin/`: on a supported site it fills the email and the portal
password (kept in the extension, never in this project) into the sign-up or sign-in form, so neither
the model nor this code ever sees the password. After "Create Account" the site usually sends an
email: a link to open (Workday: `.../activate/<token>/`) or a short code to type (SuccessFactors:
"Your passcode for account verification is 123456"). `find_verification` reads Gmail for it, read-only
(`mailer.GmailInbox`), and counts an email only when it
  - arrived after the sign-up began (`since`),
  - comes from the portal's own sender (`Portal.sender`; for a site with no entry: the job host's own
    domain), and
  - for a link: points at the job's own host, so no other link in any email is ever opened.

Each site type is one `Portal` in `PORTALS`, tried in order; adding one is an entry here (its emails)
and one in the extension's `sites.js` (its form). The last entry is the generic rule for any other site.

Settings: `config/portals.json` (`auto_create`, `max_new_per_day`, `verify_wait_seconds`). Each
account step is an `events` row on the job (kind `portal_account`), so `status` lists them and counts
the accounts made in the last 24 hours against `max_new_per_day`.
"""

from __future__ import annotations

import html
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.message import Message
from email.utils import parseaddr, parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit

from .config import load_json

EVENT = "portal_account"
STATES = ("created", "verified", "signed_in", "needs_user")

_URL = r"https?://[^\s\"'<>]+"


@dataclass(frozen=True)
class Portal:
    name: str
    host: re.Pattern           # the job's application host this entry covers
    sender: re.Pattern | None  # the address its emails come from; None: the job host's own domain
    link: re.Pattern | None    # the verification link in the email
    code: re.Pattern | None    # the one-time code in the email (group 1)
    gmail: str = ""            # narrows the Gmail search ("from:workday.com")


PORTALS: list[Portal] = [
    Portal(
        "workday",
        host=re.compile(r"\.myworkday(?:jobs|site)\.com$", re.I),
        sender=re.compile(r"@(?:[\w-]+\.)*(?:my)?workday\.com$", re.I),
        link=re.compile(_URL + r"/activate/[^\s\"'<>]+", re.I),
        code=None,
        gmail="from:workday.com",
    ),
    Portal(
        "successfactors",
        host=re.compile(r"(?:^|\.)successfactors\.(?:com|eu)$|^jobs\.sap\.com$", re.I),
        sender=re.compile(r"@(?:[\w-]+\.)*(?:successfactors\.(?:com|eu)|sap\.com)$", re.I),
        # Older career sites (career2...) send an activation link back to the same site, with a hash.
        link=re.compile(r"https?://[^\s\"'<>]*?[?&]hash=[^\s\"'<>]+", re.I),
        code=re.compile(r"(?:passcode|verification code|one-time password)\D{0,60}?\b(\d{4,8})\b", re.I),
        gmail="from:(successfactors.com OR successfactors.eu OR sap.com)",
    ),
    Portal(
        "other",
        host=re.compile(r"."),
        sender=None,
        link=re.compile(_URL + r"(?:verif|activat|confirm|validat)[^\s\"'<>]*", re.I),
        code=re.compile(r"(?:passcode|verification code|security code|one-time (?:password|code)|\bOTP\b)"
                        r"\D{0,60}?\b(\d{4,8})\b", re.I),
    ),
]


def host_of(url: str) -> str:
    return (urlsplit(url if "//" in url else f"https://{url}").hostname or "").lower()


def portal_for(url: str) -> Portal:
    host = host_of(url)
    return next(p for p in PORTALS if p.host.search(host))


def site_domain(host: str) -> str:
    """The last two labels ("acme.taleo.net" -> "taleo.net"), or three for "co.uk"-style endings."""
    parts = host.split(".")
    keep = 3 if len(parts) >= 3 and len(parts[-2]) <= 3 and len(parts[-1]) == 2 else 2
    return ".".join(parts[-keep:])


@dataclass(frozen=True)
class Verification:
    kind: str     # "link" or "code"
    value: str
    sender: str
    subject: str
    at: datetime

    def line(self) -> str:
        return f"{self.kind} {self.value}"


def _body(msg: Message) -> str:
    """Every text part, HTML unescaped (links keep their &amp;-free form)."""
    texts = []
    for part in msg.walk() if msg.is_multipart() else [msg]:
        if part.get_content_maintype() != "text":
            continue
        try:
            texts.append(part.get_content())
        except (LookupError, ValueError):
            payload = part.get_payload(decode=True) or b""
            texts.append(payload.decode("utf-8", "replace"))
    return html.unescape("\n".join(texts))


def _received(msg: Message) -> datetime | None:
    try:
        when = parsedate_to_datetime(str(msg.get("Date") or ""))
    except (TypeError, ValueError):
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def _sender_ok(portal: Portal, sender: str, job_host: str) -> bool:
    if portal.sender is not None:
        return bool(portal.sender.search(sender))
    domain = sender.rpartition("@")[2].lower()
    return bool(domain) and site_domain(domain) == site_domain(job_host)


def verification_in(msg: Message, url: str, since: datetime) -> Verification | None:
    """The link or code in one email, when it passes every check in the module docstring."""
    portal, job_host = portal_for(url), host_of(url)
    at = _received(msg)
    if at is None or at < since:
        return None
    sender = parseaddr(str(msg.get("From") or ""))[1].lower()
    if not _sender_ok(portal, sender, job_host):
        return None
    subject = str(msg.get("Subject") or "")
    body = _body(msg)
    if portal.link is not None:
        for match in portal.link.finditer(body):
            link = match.group(0).rstrip(".,;)")
            if host_of(link) == job_host:
                return Verification("link", link, sender, subject, at)
    if portal.code is not None:
        match = portal.code.search(f"{subject}\n{re.sub(r'<[^>]+>', ' ', body)}")
        if match:
            return Verification("code", match.group(1), sender, subject, at)
    return None


def newest_verification(messages: Iterable[Message], url: str, since: datetime) -> Verification | None:
    found = [v for v in (verification_in(m, url, since) for m in messages) if v]
    return max(found, key=lambda v: v.at) if found else None


def gmail_query(url: str, since: datetime, now: datetime) -> str:
    days = max(1, -(-(now - since) // timedelta(days=1)))  # whole days, rounded up
    return f"newer_than:{days}d {portal_for(url).gmail}".strip()


def find_verification(inbox, url: str, since: datetime, wait: float = 0, poll: float = 2,
                      sleep: Callable[[float], None] = time.sleep,
                      clock: Callable[[], float] = time.monotonic,
                      now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> Verification | None:
    """Look in Gmail until the email comes or `wait` seconds pass. `inbox` is a `mailer.GmailInbox`
    (already logged in): only its read-only search and fetch are used, and nothing is marked read.
    One look takes about 2 s and sites send within seconds, so it looks every `poll` (2) seconds,
    fetching each email once."""
    inbox.open_all_mail()
    deadline = clock() + wait
    fetched: dict[int, Message | None] = {}
    while True:
        uids = inbox.search_raw(gmail_query(url, since, now()))[-30:]
        for uid in uids:
            if uid not in fetched:
                fetched[uid] = inbox.full(uid)
        messages = [m for m in (fetched[uid] for uid in reversed(uids)) if m is not None]
        found = newest_verification(messages, url, since)
        if found or clock() >= deadline:
            return found
        sleep(min(poll, max(0.0, deadline - clock())))
        inbox.open_all_mail()  # select again so the server shows mail that came in meanwhile


# --- settings and the account record ------------------------------------------------------


@dataclass(frozen=True)
class Settings:
    auto_create: bool = False
    max_new_per_day: int = 5
    verify_wait_seconds: int = 180

    @classmethod
    def load(cls, path: Path) -> Settings:
        if not path.exists():
            return cls()
        raw = load_json(path)
        return cls(auto_create=bool(raw.get("auto_create", False)),
                   max_new_per_day=int(raw.get("max_new_per_day", 5)),
                   verify_wait_seconds=int(raw.get("verify_wait_seconds", 180)))


def settings_file(root: Path) -> Path:
    return root / "config" / "portals.json"


def event_detail(state: str, url: str, note: str = "") -> str:
    if state not in STATES:
        raise ValueError(f"state must be one of {', '.join(STATES)}")
    return f"{state} {host_of(url)}" + (f": {note.strip()}" if note.strip() else "")


def parse_detail(detail: str) -> tuple[str, str, str]:
    """(state, host, note) from an event's detail."""
    head, _, note = detail.partition(": ")
    state, _, host = head.partition(" ")
    return state, host, note


def created_since(events: Iterable, since: datetime) -> int:
    """Accounts made since `since` (events rows: `at`, `detail`)."""
    count = 0
    for row in events:
        at = datetime.fromisoformat(row["at"])
        at = at if at.tzinfo else at.replace(tzinfo=UTC)
        if at >= since and parse_detail(row["detail"])[0] == "created":
            count += 1
    return count


def left_today(events: Iterable, settings: Settings, now: datetime) -> int:
    if not settings.auto_create:
        return 0
    return max(0, settings.max_new_per_day - created_since(events, now - timedelta(days=1)))


def latest_by_host(events: Iterable) -> dict[str, tuple[str, str, int, str]]:
    """host -> (state, at, job id, note) of its newest event."""
    latest: dict[str, tuple[str, str, int, str]] = {}
    for row in events:
        state, host, note = parse_detail(row["detail"])
        if host not in latest or row["at"] >= latest[host][1]:
            latest[host] = (state, row["at"], row["job_id"], note)
    return latest

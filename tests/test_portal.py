"""portal.py: which email counts as a job site's verify email, the account settings and record, and
`jobhunter portal`. The emails are made up in the shape of real ones (Workday's activation link,
SuccessFactors' passcode); no test reaches Gmail."""

import json
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.utils import format_datetime
from pathlib import Path

import pytest

from jobhunter import cli, portal
from jobhunter.store import JobStore

from .conftest import NOW, copy_config, store_job

JOB = "https://acme.wd5.myworkdayjobs.com/en-US/Careers/job/Dubai/Backend-Engineer_R123/apply/applyManually"
SINCE = NOW - timedelta(minutes=5)


def mail(sender: str, subject: str, body: str, at: datetime = NOW, html: bool = False) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = "jane@example.com"
    msg["Subject"] = subject
    msg["Date"] = format_datetime(at)
    msg.set_content(body, subtype="html" if html else "plain")
    return msg


def workday_mail(host: str = "acme.wd5.myworkdayjobs.com", sender: str = "acme@otp.workday.com", **kw) -> EmailMessage:
    link = (f"https://{host}/Careers/activate/abc123def456/?redirect=%2Fen-US%2FCareers%2Fjob%2FDubai"
            "%2FBackend-Engineer_R123%2Fapply%2FapplyManually")
    body = (f"<div>Click this link to confirm your email address and complete setup for your candidate account<br>"
            f"{link}<br>The link will expire after 24 hours.</div>")
    return mail(f"Acme - Workday <{sender}>", "Verify your candidate account", body, html=True, **kw)


def test_workday_link_to_the_jobs_own_host():
    found = portal.verification_in(workday_mail(), JOB, SINCE)
    assert found.kind == "link"
    assert found.value.startswith("https://acme.wd5.myworkdayjobs.com/Careers/activate/abc123def456/?redirect=")
    assert found.line() == f"link {found.value}"


def test_a_link_to_another_host_never_counts():
    assert portal.verification_in(workday_mail(host="other.wd1.myworkdayjobs.com"), JOB, SINCE) is None


def test_a_workday_email_from_anyone_else_never_counts():
    assert portal.verification_in(workday_mail(sender="hr@acme-careers.example"), JOB, SINCE) is None


def test_mail_from_before_the_sign_up_never_counts():
    assert portal.verification_in(workday_mail(at=NOW - timedelta(hours=1)), JOB, SINCE) is None


def test_successfactors_activation_link():
    link = ("https://career2.successfactors.eu/career?company=acmecons&amp;email=x%40example.com&amp;hash=AbC123"
            "&amp;career_job_req_id=10&amp;career_email_url=true")
    msg = mail("Acme Careers <system@successfactors.eu>", "Creación de cuenta en Portal de Empleo",
               f'<p>Active su cuenta: <a href="{link}">aquí</a></p>', html=True)
    found = portal.verification_in(msg, "https://career2.successfactors.eu/career?company=acmecons", SINCE)
    assert found.kind == "link" and "hash=AbC123" in found.value and "&amp;" not in found.value
    # the same link sent for another host is not ours
    assert portal.verification_in(msg, "https://career5.successfactors.eu/career?company=acmecons", SINCE) is None


def test_successfactors_passcode():
    msg = mail("Acme Careers <system@successfactors.com>", "One-Time Password for Candidate Account Verification",
               "Hello, Your passcode for account verification is 482913 Enter this passcode on the Career "
               "Opportunities Create Account page to verify your account. This passcode is valid for 10 minutes.")
    found = portal.verification_in(msg, "https://career5.successfactors.eu/careers?company=acme", SINCE)
    assert (found.kind, found.value) == ("code", "482913")


def test_other_sites_need_mail_from_the_sites_own_domain():
    url = "https://acme.taleo.net/careersection/2/jobapply.ftl?job=123"
    good = mail("no-reply@taleo.net", "Your verification code", "Your verification code is 7731 for Acme.")
    assert portal.verification_in(good, url, SINCE).value == "7731"
    bank = mail("alerts@mybank.example", "Your verification code", "Your verification code is 5555.")
    assert portal.verification_in(bank, url, SINCE) is None


def test_other_sites_link_must_point_at_the_job_host():
    url = "https://jobs.acme.example/apply/42"
    msg = mail("noreply@acme.example", "Confirm your email",
               "Open https://tracker.example/verify?u=1 or https://jobs.acme.example/account/verify?t=xyz.")
    assert portal.verification_in(msg, url, SINCE).value == "https://jobs.acme.example/account/verify?t=xyz"


def test_the_newest_of_several_wins():
    older = workday_mail(at=NOW - timedelta(minutes=2))
    newer = mail("acme@otp.workday.com", "Verify your candidate account",
                 "https://acme.wd5.myworkdayjobs.com/Careers/activate/NEWER/", at=NOW)
    assert "NEWER" in portal.newest_verification([older, newer], JOB, SINCE).value


class FakeInbox:
    """Answers like mailer.GmailInbox: empty until the email arrives on the given poll."""

    def __init__(self, arrives_on: int):
        self.arrives_on, self.polls, self.queries, self.fetches = arrives_on, 0, [], 0

    def open_all_mail(self):
        return "[Gmail]/All Mail"

    def search_raw(self, query):
        self.queries.append(query)
        self.polls += 1
        return [7] if self.polls >= self.arrives_on else []

    def full(self, uid):
        self.fetches += 1
        return workday_mail()


def test_find_waits_for_the_email():
    inbox, clock = FakeInbox(arrives_on=3), [0.0]
    found = portal.find_verification(inbox, JOB, SINCE, wait=60, poll=10,
                                     sleep=lambda s: clock.__setitem__(0, clock[0] + s), clock=lambda: clock[0],
                                     now=lambda: NOW)
    assert found.kind == "link" and inbox.polls == 3
    assert inbox.queries[0] == "newer_than:1d from:workday.com"


def test_find_gives_up_after_the_wait():
    inbox, clock = FakeInbox(arrives_on=99), [0.0]
    assert portal.find_verification(inbox, JOB, SINCE, wait=30, poll=10,
                                    sleep=lambda s: clock.__setitem__(0, clock[0] + s), clock=lambda: clock[0],
                                    now=lambda: NOW) is None
    assert inbox.polls == 4  # at 0, 10, 20 and 30 s


class StaleInbox(FakeInbox):
    """An older, unrelated email from the same sender is there from the start."""

    def search_raw(self, query):
        self.polls += 1
        return [5, 7] if self.polls >= self.arrives_on else [5]

    def full(self, uid):
        self.fetches += 1
        return workday_mail() if uid == 7 else None


def test_find_looks_every_2_seconds_and_fetches_each_email_once():
    inbox, clock, waits = StaleInbox(arrives_on=4), [0.0], []

    def sleep(s):
        waits.append(s)
        clock[0] += s

    found = portal.find_verification(inbox, JOB, SINCE, wait=60, sleep=sleep, clock=lambda: clock[0],
                                     now=lambda: NOW)
    assert found.kind == "link" and waits == [2, 2, 2]
    assert inbox.fetches == 2  # uid 5 once (not on every look), uid 7 once


def test_the_gmail_search_covers_the_whole_window():
    assert portal.gmail_query(JOB, NOW - timedelta(minutes=15), NOW) == "newer_than:1d from:workday.com"
    assert portal.gmail_query(JOB, NOW - timedelta(days=20, hours=1), NOW) == "newer_than:21d from:workday.com"


def test_portal_for_picks_the_site_type():
    assert portal.portal_for(JOB).name == "workday"
    assert portal.portal_for("https://acme.wd3.myworkdaysite.com/recruiting/acme/x").name == "workday"
    assert portal.portal_for("career2.successfactors.com/career?company=x").name == "successfactors"
    assert portal.portal_for("https://acme.taleo.net/careersection").name == "other"


def test_settings_default_to_off_without_the_file(tmp_path):
    assert portal.Settings.load(tmp_path / "portals.json").auto_create is False


def test_the_shipped_settings_load():
    settings = portal.Settings.load(portal.settings_file(cli.resolve_root(None)))
    assert settings.max_new_per_day > 0 and settings.verify_wait_seconds > 0


def test_left_today_counts_the_last_24_hours():
    def row(state, hours_ago, host="a.wd1.myworkdayjobs.com"):
        return {"at": (NOW - timedelta(hours=hours_ago)).isoformat(), "detail": f"{state} {host}", "job_id": 1}

    events = [row("created", 30), row("created", 5), row("verified", 5), row("created", 1, "b.taleo.net")]
    on = portal.Settings(auto_create=True, max_new_per_day=3)
    assert portal.left_today(events, on, NOW) == 1
    assert portal.left_today(events, portal.Settings(auto_create=False), NOW) == 0
    assert portal.latest_by_host(events)["a.wd1.myworkdayjobs.com"][0] == "verified"


def test_event_detail_round_trip():
    detail = portal.event_detail("needs_user", JOB, "account exists with another password")
    assert detail == "needs_user acme.wd5.myworkdayjobs.com: account exists with another password"
    assert portal.parse_detail(detail) == ("needs_user", "acme.wd5.myworkdayjobs.com",
                                           "account exists with another password")
    with pytest.raises(ValueError):
        portal.event_detail("deleted", JOB)


@pytest.fixture
def home(tmp_path, filters, monkeypatch):
    monkeypatch.setattr(cli, "utcnow", lambda: NOW)
    copy_config(tmp_path)
    (tmp_path / "config" / "portals.json").write_text('{"auto_create": true, "max_new_per_day": 2}')
    store = JobStore(tmp_path / "data" / "jobs.sqlite")
    store_job(store, filters)
    store.conn.commit()
    store.close()
    return tmp_path


def test_cli_marks_steps_and_counts_what_is_left(home, capsys):
    assert cli.main(["--home", str(home), "portal", "mark", "1", "created", JOB]) == 0
    assert cli.main(["--home", str(home), "portal", "mark", "1", "verified", JOB, "--note", "link opened"]) == 0
    assert cli.main(["--home", str(home), "portal", "status"]) == 0
    out = capsys.readouterr().out
    assert "#1 created acme.wd5.myworkdayjobs.com" in out
    assert "new accounts in the last 24 h: 1 of 2; may create now: yes, 1 left" in out
    assert "acme.wd5.myworkdayjobs.com: verified" in out and "link opened" in out


def test_cli_mark_needs_a_known_job(home, capsys):
    assert cli.main(["--home", str(home), "portal", "mark", "99", "created", JOB]) == 1


def test_cli_verify_without_gmail_says_so(home, capsys):
    assert cli.main(["--home", str(home), "portal", "verify", JOB, "--wait", "0"]) == 1
    assert capsys.readouterr().out.startswith("none: set GMAIL_ADDRESS")


def test_cli_verify_prints_the_link(home, capsys, monkeypatch):
    monkeypatch.setenv("GMAIL_ADDRESS", "jane@example.com")
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "x")
    monkeypatch.setattr("jobhunter.mailer.GmailInbox", lambda account: type("I", (FakeInbox,), {"close": lambda s: None})(1))
    assert cli.main(["--home", str(home), "portal", "verify", JOB, "--wait", "0"]) == 0
    assert capsys.readouterr().out.startswith("link https://acme.wd5.myworkdayjobs.com/Careers/activate/abc123def456/")


def test_naive_dates_read_as_utc():
    msg = workday_mail()
    del msg["Date"]
    msg["Date"] = NOW.astimezone(UTC).strftime("%a, %d %b %Y %H:%M:%S")  # no zone
    assert portal.verification_in(msg, JOB, SINCE) is not None


EXTENSION = Path(__file__).resolve().parents[1] / "extension" / "portal-signin"


def test_the_extension_lists_only_files_it_has():
    manifest = json.loads((EXTENSION / "manifest.json").read_text())
    scripts = manifest["content_scripts"][0]["js"]
    assert scripts == ["sites.js", "content.js"]  # SITES must be defined before content.js runs
    for name in [*scripts, manifest["options_page"]]:
        assert (EXTENSION / name).exists()
    assert manifest["permissions"] == ["storage"]  # nothing more: no tabs, no history, no host access beyond matches
    assert all(m.startswith("https://") for m in manifest["content_scripts"][0]["matches"])


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_extension_scripts_parse():
    for name in ("sites.js", "content.js", "options.js"):
        subprocess.run(["node", "--check", str(EXTENSION / name)], check=True)


# The sign-in and sign-up pages each site's Apply led to in the live check of 2026-12-04 (made-up job paths).
SIGN_IN_PAGES = {
    "https://circles.wd103.myworkdayjobs.com/en-US/Circles/login": "Workday",
    "https://career2.successfactors.eu/career": "SuccessFactors",
    "https://drhorton.taleo.net/careersection/iam/accessmanagement/login.jsf": "Taleo",
    "https://emeacareers-example.icims.com/jobs/123/engineer/login": "iCIMS",
    "https://careers.avature.net/en_US/main/Login": "Avature",
    "https://gmv.csod.com/ats/careersite/createprofile.aspx": "Cornerstone",
    "https://signin-us.ultipro.com/u/signup": "UKG",
    "https://sjobs.brassring.com/TGnewUI/Search/home/HomeWithPreLoad": "BrassRing",
    "https://dfid.dayforcehcm.com/globalidentity/account/login": "Dayforce",
}


def _match_patterns(pattern: str, url: str) -> bool:
    """Chrome's match pattern rule for the https://*.host/path* shapes the manifest uses."""
    import fnmatch

    scheme_host, _, path = pattern.partition("://")[2].partition("/")
    host = url.split("://")[1].split("/")[0]
    rest = "/" + url.split("://")[1].partition("/")[2]
    host_ok = host == scheme_host or (scheme_host.startswith("*.") and host.endswith(scheme_host[1:]))
    return host_ok and fnmatch.fnmatchcase(rest, "/" + path)


@pytest.mark.parametrize("url,name", SIGN_IN_PAGES.items())
def test_each_sites_sign_in_page_is_covered_by_the_manifest(url, name):
    matches = json.loads((EXTENSION / "manifest.json").read_text())["content_scripts"][0]["matches"]
    assert any(_match_patterns(m, url) for m in matches), url


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_each_sites_sign_in_page_is_in_sites_js():
    script = (EXTENSION / "sites.js").read_text() + """
const pages = JSON.parse(process.argv[1]);
const out = {};
for (const url of Object.keys(pages)) {
  const u = new URL(url);
  const site = SITES.find((s) => s.host.test(u.hostname) && (!s.path || s.path.test(u.pathname)));
  out[url] = site ? site.name : null;
}
console.log(JSON.stringify(out));
"""
    found = subprocess.run(["node", "-e", script, json.dumps(SIGN_IN_PAGES)], check=True,
                           capture_output=True, text=True).stdout
    assert json.loads(found) == SIGN_IN_PAGES

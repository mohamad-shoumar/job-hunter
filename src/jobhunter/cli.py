"""Command line: `jobhunter run | serve | contacts | tailor | rebuild-cv | cover | inbox | check | dates | grade |
digest | report | reclassify | show | stats | boards | sources | sponsors | timing | portal`. docs/usage.md has the manual."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

from . import interviews, pipeline
from .rubric import CULTURE_LABELS
from .ai_check import build_checker, check_jobs
from .posted_date import build_finder, find_dates
from .classify import classify, recheck_age
from .config import Filters, Paths, load_dotenv, load_json, resolve_root
from .duplicates import fold
from .extract import enrich
from .fitgrade import build_grader, grade_jobs, to_grade
from .report import write_report
from .sources import build_sources
from .models import DUPLICATE_ROLE, REVIEW_CLEARED, UNCLEAR
from .store import JobStore, row_to_job
from .store.lists import roles_with_copies
from .text import utcnow


def _load(args) -> tuple[Paths, dict, Filters]:
    paths = Paths(resolve_root(args.home))
    if not paths.sources_file.exists():
        raise SystemExit(f"no config at {paths.sources_file} (run from the project folder or pass --home)")
    load_dotenv(paths.env_file)
    if not paths.profile_file.exists():
        # Your profile is not in git: a fresh copy of the project starts from the example.
        print(f"No {paths.profile_file.relative_to(paths.root)} yet, so no CVs, cover letters or emails: copy "
              "profile/master_profile.example.md there and fill it in.", file=sys.stderr)
    filters = Filters.load(paths.filters_file)
    if filters.visa:
        from .sponsor_sites import SponsorSites
        from .sponsors import Registers

        filters.visa.registers = Registers.load(paths.sponsors_dir)
        filters.visa.sites = SponsorSites.load(paths.sponsors_dir)
    return paths, load_json(paths.sources_file), filters


def _date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a date, expected YYYY-MM-DD: {value}") from None


def _date_range(args) -> tuple[date, date] | None:
    today = pipeline.local_day(utcnow())
    if args.days:
        if args.from_date or args.to_date:
            raise SystemExit("use --days or --from/--to, not both")
        return today - timedelta(days=args.days - 1), today
    if args.to_date and not args.from_date:
        raise SystemExit("--to needs --from")
    if not args.from_date:
        return None
    end = min(args.to_date or today, today)  # nothing is posted in the future
    if end < args.from_date:
        raise SystemExit("--to is before --from")
    return args.from_date, end


def _print_report_counts(store: JobStore, report_paths: list[Path]) -> None:
    for path in report_paths:
        c = Counter(row["status"] for row in store.jobs_for_report(path.stem))
        print(f"{path}   {c['shortlisted']} shortlisted, {c['visa_list']} on the visa list, "
              f"{c['rejected']} rejected")


def cmd_run(args) -> int:
    paths, sources_config, filters = _load(args)
    only = {s.strip() for s in args.sources.split(",")} if args.sources else None
    skip = {s.strip() for s in args.skip.split(",")} if args.skip else None
    date_range = _date_range(args)
    options = pipeline.RunOptions(only=only, skip=skip, report=not args.no_report, date_range=date_range,
                                  ai=not args.no_ai, outreach=not args.no_outreach)
    summary, report_paths = pipeline.run(paths, sources_config, filters, options)
    for name, stats in sorted(summary.sources.items()):
        flag = f"  ({len(stats.errors)} errors)" if stats.errors else ""
        print(f"{name:16} {stats.fetched:5} listings  {stats.new:4} new{flag}")
    breakdown = ", ".join(f"{v} {k}" for k, v in summary.new_by_status.most_common())
    print(f"\n{summary.new} new jobs" + (f": {breakdown}" if breakdown else "") + "\n")
    if summary.date_check:
        dc = summary.date_check
        found = ", ".join(f"{n} {v}" for v, n in dc.found.items()) or "none"
        print(f"Posting dates: {dc.checked} undated jobs looked up ({found})")
        for line in dc.notes + dc.errors:
            print(f"  {line}")
        print()
    if summary.ai_check:
        ai = summary.ai_check
        verdicts = ", ".join(f"{n} {v}" for v, n in ai.verdicts.items()) or "none"
        print(f"AI check: {ai.checked} jobs ({verdicts}), about ${ai.cost_usd:.2f}")
        for line in ai.notes + ai.errors:
            print(f"  {line}")
        print()
    if summary.outreach:
        o = summary.outreach
        if o["contacts"]:
            c = o["contacts"]
            print(f"Contacts: {c['found']} found for {c['looked_up']} companies, {c['credits']:g} Hunter credits, "
                  f"about ${c['cost_usd']:.2f}")
        if o["drafts"]:
            print(f"Drafts: {len(o['drafts'])}")
        if o.get("cvs"):
            print(f"CVs tailored: {', '.join(o['cvs'])}")
        if o["inbox"]:
            i = o["inbox"]
            print(f"Inbox: {i['replies']} replies, {i['probable']} probable, {i['bounces']} bounces, "
                  f"{len(i['rejected'])} closed as rejected")
            for line in i["rejected"]:
                print(f"  closed: {line}")
        for line in o["notes"] + o["errors"]:
            print(f"  {line}")
        print("Open `jobhunter serve` to see contacts and send emails.\n")
    if summary.boards and (summary.boards.added or summary.boards.errors):
        print(f"Boards now watched: {len(summary.boards.added)}")
        for added in summary.boards.added:
            print(f"  {added['board']} ({added['company']}): {added['reason']}")
        for line in summary.boards.errors:
            print(f"  {line}")
        print()
    if summary.discovery and (summary.discovery.added or summary.discovery.errors):
        _print_discovery(summary.discovery)
    if not date_range:
        _run_links_step(paths)
    store = JobStore(paths.db_file)
    try:
        _print_report_counts(store, report_paths)
    finally:
        store.close()
    if args.digest:
        _run_digest_step(paths, args.no_ai)
    return 0


def _run_links_step(paths: Paths) -> None:
    """The To apply jobs' real application pages (links.py), so apply-job opens the employer's form, not a
    board's. Closed postings are listed, never moved: apply-job's `links --skip-closed` does that. A failure
    is printed and logged, never the run's."""
    from . import links
    from .http import Http

    store = JobStore(paths.db_file)
    try:
        now = utcnow()
        rows = [r for r in links.to_apply(store, now) if links.wanted(r)]
        with Http() as http:
            found = [links.resolve(http, row) for row in rows]
        links.save(store, found, now)
        store.commit()
        closed = [f"#{f.job_id}: {f.closed}" for f in found if f.closed]
        print(f"Application links: {sum(1 for f in found if f.url)} found for {len(rows)} To apply jobs"
              + (f"; closed: {', '.join(closed)}" if closed else "") + "\n")
    except Exception as exc:
        logging.getLogger(__name__).exception("links failed")
        print(f"Application links failed: {' '.join(str(exc).split())[:300]}\n")
    finally:
        store.close()


def _run_digest_step(paths: Paths, no_ai: bool) -> None:
    """The evening run's digest of the day's final list. A failure is printed and logged, never the run's."""
    day = pipeline.local_day(utcnow()).isoformat()
    try:
        _digest(paths, day, None, ideas=not no_ai)
    except Exception as exc:  # the run's work is done and saved; the digest must not undo its exit code
        logging.getLogger(__name__).exception("digest failed")
        print(f"Digest failed: {' '.join(str(exc).split())[:300]}")


def _digest(paths: Paths, day: str, top: int | None, ideas: bool = True) -> int:
    from .digest import DigestConfig, build_writer, run_digest

    config = DigestConfig.load(paths.digest_file)
    writer, note = build_writer(config) if ideas else (None, "no model calls (--no-ai)")
    store = JobStore(paths.db_file)
    try:
        result = run_digest(store, writer, config, paths.profile_file, paths.reports_dir, day, utcnow(), top)
    finally:
        store.close()
    print(f"Digest {day}: {len(result.picks)} of {result.candidates} open jobs picked, {result.added} new ideas"
          + (f", {result.unscored} with no fit score yet" if result.unscored else "")
          + (f", about ${result.cost_usd:.2f}" if result.cost_usd else ""))
    for pick in result.picks:
        title = pick.idea["title"] if pick.idea else "-"
        print(f"  #{pick.row['id']:<6} {pick.score:>3}/100  {pick.row['company']} — {pick.row['title']}")
        print(f"          idea: {title}" + (f"  ({pick.note})" if pick.note else ""))
    for line in ([note] if note else []) + result.notes + result.errors:
        print(f"  {line}")
    print(f"{result.path}")
    return 1 if result.errors and not result.added and not any(p.idea for p in result.picks) else 0


def cmd_digest(args) -> int:
    """The day's top jobs (one per company, by fit score) and one project idea each: reports/digest_<date>.md."""
    paths, _, _ = _load(args)
    day = (args.date or pipeline.local_day(utcnow())).isoformat()
    return _digest(paths, day, args.top)


def _print_discovery(found) -> None:
    from .discovery import site_line

    print(f"Boards found on visa job sites: {len(found.added)} "
          f"({found.wanted} target-role listings of {found.listed} in your visa-list countries)")
    if found.by_site:
        print(f"  per site: {site_line(found.by_site)}")
    for added in found.added:
        print(f"  {added['board']} ({added['company']}): {added['reason']}")
    if found.unreadable:
        kinds = ", ".join(f"{kind} {n}" for kind, n in found.unreadable.most_common())
        print(f"  not readable by the app (counted, not followed): {kinds}")
    for line in found.notes + found.errors:
        print(f"  {line}")
    print()


def cmd_discover(args) -> int:
    """Board discovery now (discovery.py): the boards EuropeVisaJobs and The Stack point to."""
    from . import discovery
    from .boards import WatchConfig
    from .config import OutreachConfig
    from .http import Http

    paths, sources_config, filters = _load(args)
    config = discovery.DiscoverConfig.from_sources(sources_config)
    config.enabled = True
    store = JobStore(paths.db_file)
    try:
        with Http() as http:
            found = discovery.discover(store, http, sources_config, filters, OutreachConfig.load(paths.outreach_file),
                                       utcnow(), config, WatchConfig.from_sources(sources_config), dry_run=args.dry_run)
    finally:
        store.close()
    if args.dry_run:
        print("Dry run: nothing was written.")
    _print_discovery(found)
    return 0


def cmd_boards(args) -> int:
    """The company boards watched (boards.py): a shortlisted job's, a visa job site's (discovery.py), or yours."""
    from . import boards
    from .http import Http
    from .store.watched import watched_boards

    paths, _, _ = _load(args)
    store = JobStore(paths.db_file)
    try:
        if args.add:
            with Http() as http:
                print(boards.add_by_hand(store, http, args.add, args.company or "", utcnow()))
            return 0
        if args.remove:
            if not boards.remove(store, args.remove, utcnow()):
                raise SystemExit(f"not watched: {args.remove} (write it as kind:slug, e.g. ashby:dualentry)")
            print(f"stopped watching {args.remove}; it will not be added again")
            return 0
        rows = watched_boards(store, include_removed=args.all)
    finally:
        store.close()
    if not rows:
        print("no watched boards yet: one is added when a job at a company with a public board is shortlisted, "
              "when a visa job site links to one (`jobhunter discover`), or with --add")
    for row in rows:
        removed = f"  (removed {row['removed_at'][:10]})" if row["removed_at"] else ""
        print(f"{row['kind'] + ':' + row['slug']:32} {row['company']}  added {row['added_at'][:10]}{removed}")
        print(f"{'':32} {row['reason']}")
    return 0


def cmd_sponsors(args) -> int:
    """The government lists of visa sponsors the visa list checks companies against (sponsors.py)."""
    from . import sponsors
    from .http import Http
    from .sponsor_sites import import_csv

    paths, _, filters = _load(args)
    if args.update:
        with Http(timeout=120) as http:
            done, errors = sponsors.update(http, paths.sponsors_dir, utcnow())
        for line in done + errors:
            print(line)
        print("run `jobhunter reclassify` to re-check stored jobs against them")
        return 1 if errors and not done else 0
    if args.import_sites:
        if not filters.visa or filters.visa.sites is None:
            raise SystemExit("no visa_list countries in config/filters.json")
        # "Germany", "United Kingdom" -> the visa list's code, through the same place words as the jobs.
        codes = {}
        for name in ("Netherlands", "Germany", "Finland", "United Kingdom", "Ireland", "Spain", "Italy", "Denmark",
                     "Sweden", "France", "Belgium", "Poland", "Portugal", "Canada", "Australia", "New Zealand"):
            found = filters.visa.place_in([name])
            if found:
                codes[name.lower()] = found[1].code
        added, unknown = import_csv(filters.visa.sites, Path(args.import_sites), args.site, codes, utcnow())
        filters.visa.sites.save()
        print(f"{added} new {args.site} entries in {filters.visa.sites.path}")
        if unknown:
            print(f"not on the visa list, left out: {', '.join(unknown)}")
        print("run `jobhunter reclassify` to re-check stored jobs against them")
        return 0
    registers = filters.visa.registers if filters.visa else None
    if args.company:
        if not registers or not registers.index:
            raise SystemExit("no lists downloaded yet: run `jobhunter sponsors --update`")
        for country, name in sponsors.LISTS.items():
            row = registers.find(country, args.company, [args.place or ""])
            print(f"{country}: {row.quote() if row else 'not found'}  ({name})")
        return 0
    for country, name in sponsors.LISTS.items():
        meta = registers.meta.get(country) if registers else None
        if meta:
            print(f"{country}: {meta['rows']:,} employers, {name}; updated {meta.get('updated') or '?'}, "
                  f"fetched {(meta.get('fetched_at') or '?')[:10]}")
        else:
            print(f"{country}: not downloaded ({name}); run `jobhunter sponsors --update`")
    return 0


def cmd_report(args) -> int:
    """Rebuild one day's file, or (no --date) put never-reported relevant jobs into today's."""
    paths, _, filters = _load(args)
    now = utcnow()
    store = JobStore(paths.db_file)
    try:
        if args.date:
            day = args.date.isoformat()
        else:
            day = pipeline.local_day(now).isoformat()
            store.set_report_date([row["id"] for row in store.unreported()], day)
            store.commit()
        path = write_report(store, paths.reports_dir, day, store.last_run_stats(), now, filters.max_posting_age_days)
        _print_report_counts(store, [path])
    finally:
        store.close()
    return 0


def _rescore(args, paths, filters) -> int:
    """`jobhunter grade --rescore`: the code parts again (salary floors, visa, years), no model call."""
    from .fitgrade import FitGradeConfig, grade_of, rescore

    config = FitGradeConfig.load(paths.fit_grade_file)
    now = utcnow()
    store = JobStore(paths.db_file)
    try:
        if args.job_ids:
            rows = [row for row in (store.get(i) for i in args.job_ids) if row]
        else:
            rows = to_grade(store, now, args.days or config.lookback_days, regrade=True)
        rows = [row for row in rows if grade_of(row)]
        changed = rescore(store, rows, paths.profile_file, filters)
        store.commit()
        for day in sorted(changed):
            write_report(store, paths.reports_dir, day, store.last_run_stats(), now, filters.max_posting_age_days)
    finally:
        store.close()
    print(f"{len(rows)} scored jobs looked at again; report days rewritten: {', '.join(sorted(changed)) or 'none'}")
    return 0


def cmd_grade(args) -> int:
    """Fit score for shown jobs: given ids, or the open (New or Saved) unscored ones from the last days."""
    paths, _, filters = _load(args)
    if args.rescore:
        return _rescore(args, paths, filters)
    grader, note = build_grader(paths.fit_grade_file, require_enabled=False)
    if grader is None:
        raise SystemExit(note or "fit grades are off")
    now = utcnow()
    store = JobStore(paths.db_file)
    try:
        if args.job_ids:
            rows = [row for row in (store.get(i) for i in args.job_ids) if row]
        else:
            rows = to_grade(store, now, args.days or grader.config.lookback_days, regrade=args.regrade)
        waiting = len(rows)
        rows = rows[: args.limit or None] if not args.job_ids else rows
        if not rows:
            print("nothing to grade")
            return 0
        print(f"grading {len(rows)} of {waiting} jobs with {grader.label}\n")

        def show(row, grade):
            print(f"#{row['id']:<5} {grade['score']:>3}/100  {row['company']} — {row['title']}")
            print(f"       {grade['reason']}")
            if grade.get("culture"):
                print(f"       AI culture: {CULTURE_LABELS[grade['culture']['tag']]} — {grade['culture']['why']}")

        result = grade_jobs(store, grader, rows, paths.profile_file, now, filters, on_result=show)
        if not args.no_interviews:
            finder, note = interviews.build_finder(grader.config)
            if finder:
                print(f"\nlooking up companies' AI culture with {finder.label}")
                found = interviews.look_up_interviews(store, finder, grader.config, paths.profile_file, now, filters)
                print(f"  {found.looked_up} companies looked up, {found.found} found")
                result.errors += found.errors
                result.changed_days |= found.changed_days
            elif note:
                print(f"  AI culture lookup off: {note}")
        rebuilt = [write_report(store, paths.reports_dir, day, store.last_run_stats(), now, filters.max_posting_age_days)
                   for day in sorted(result.changed_days)]
    finally:
        store.close()
    print(f"\n{result.graded} scored, about ${result.cost_usd:.3f}")
    for line in result.notes + result.errors:
        print(f"  {line}")
    for path in rebuilt:
        print(f"rebuilt {path}")
    return 1 if result.errors and not result.graded else 0


def cmd_check(args) -> int:
    """AI web check for shortlisted jobs with an unclear location: given ids, or the unchecked ones newest first."""
    paths, _, filters = _load(args)
    checker, note = build_checker(paths.ai_check_file, require_enabled=False)
    if checker is None:
        raise SystemExit(note)
    now = utcnow()
    store = JobStore(paths.db_file)
    try:
        if args.job_ids:
            rows = []
            for job_id in args.job_ids:
                row = store.get(job_id)
                if row is None:
                    print(f"#{job_id}: no such job")
                elif row["eligibility"] != UNCLEAR and not row["ai_check_json"]:  # AI-decided jobs may be re-checked
                    print(f"#{job_id}: skipped, the rules say {row['eligibility']} (only unclear jobs are AI-checked)")
                else:
                    rows.append(row)
            waiting = len(rows)
        else:
            rows = store.needs_ai_check(recheck=args.recheck)
            waiting = len(rows)
            rows = rows[: args.limit or checker.config.max_jobs_per_run]
        if not rows:
            print("nothing to check")
            return 0
        print(f"checking {len(rows)} of {waiting} jobs with {checker.label}\n")

        def show(row, check, cls):
            found = "" if check.verified or check.verdict == "unknown" else " (quote not found, not used)"
            print(f"#{row['id']:<5} {row['company']} — {row['title']}")
            print(f"       {check.verdict}{found} -> {cls.status}: {check.reason}")
            if check.quote:
                print(f'       "{check.quote}" ({check.source_url})')

        result = check_jobs(store, checker, rows, filters, now, on_result=show)
        rebuilt = [write_report(store, paths.reports_dir, day, store.last_run_stats(), now, filters.max_posting_age_days)
                   for day in sorted(result.changed_days)]
    finally:
        store.close()
    print(f"\n{result.checked} checked, about ${result.cost_usd:.2f}")
    for change, count in result.status_changes.most_common():
        print(f"{count:5}  {change}")
    for line in result.notes + result.errors:
        print(f"  {line}")
    if waiting > len(rows):
        print(f"{waiting - len(rows)} more waiting: run it again, or pass --limit")
    for path in rebuilt:
        print(f"rebuilt {path}")
    return 1 if result.errors and not result.checked else 0


def cmd_links(args) -> int:
    """The real application page of each To apply job a board listed, and which postings are closed (links.py)."""
    from . import links
    from .http import Http

    paths, _, _ = _load(args)
    now = utcnow()
    store = JobStore(paths.db_file)
    try:
        rows = [store.get(i) for i in args.job_ids] if args.job_ids else links.to_apply(store, now)
        rows = [r for r in rows if r is not None and (args.job_ids or links.wanted(r))]
        if not rows:
            print("nothing to look up")
            return 0
        print(f"looking up {len(rows)} jobs\n")
        found = []
        with Http() as http:
            for row in rows:
                link = links.resolve(http, row, args.pause)
                found.append(link)
                if link.url or link.closed or link.note:
                    print(links.line(row, link))
        if not args.dry_run:
            links.save(store, found, now, skip_closed=args.skip_closed)
            store.commit()
    finally:
        store.close()
    new = sum(1 for f in found if f.url)
    closed = sum(1 for f in found if f.closed)
    print(f"\n{new} application pages found, {closed} closed" + (" (moved to Closed as skipped)"
          if args.skip_closed and closed and not args.dry_run else "") + (". Dry run: nothing was written."
          if args.dry_run else ""))
    return 0


def cmd_dates(args) -> int:
    """Posting dates for undated shortlisted jobs: given ids, or the ones not looked up yet, newest first."""
    paths, _, filters = _load(args)
    finder, note = build_finder(paths.ai_check_file, require_enabled=False)
    if note:
        print(note)
    now = utcnow()
    store = JobStore(paths.db_file)
    try:
        if args.job_ids:
            rows = []
            for job_id in args.job_ids:
                row = store.get(job_id)
                if row is None:
                    print(f"#{job_id}: no such job")
                elif row["posted_at"] and (not row["date_check_json"]
                                           or json.loads(row["date_check_json"])["found_by"] == "himalayas"):
                    print(f"#{job_id}: skipped, its source gave a date ({row['posted_at'][:10]})")
                else:
                    rows.append(row)
            waiting = len(rows)
        else:
            rows = store.needs_date_check(recheck=args.recheck)
            waiting = len(rows)
            rows = rows[: args.limit or finder.config.max_dates_per_run]
        if not rows:
            print("nothing to look up")
            return 0
        how = "job pages" + ("" if finder.model is None else f", then {finder.label}")
        print(f"looking up {len(rows)} of {waiting} undated jobs ({how})\n")

        def show(row, check, cls):
            print(f"#{row['id']:<5} {row['company']} — {row['title']}")
            print(f"       {check.posted_at[:10] if check.posted_at else 'no date'} -> {cls.status}: {check.reason}")
            if check.quote:
                print(f'       "{check.quote}" ({check.source_url})')

        result = find_dates(store, finder, rows, filters, now, on_result=show)
        rebuilt = [write_report(store, paths.reports_dir, day, store.last_run_stats(), now, filters.max_posting_age_days)
                   for day in sorted(result.changed_days)]
    finally:
        store.close()
    print(f"\n{result.checked} looked up")
    for change, count in result.status_changes.most_common():
        print(f"{count:5}  {change}")
    for line in result.notes + result.errors:
        print(f"  {line}")
    if waiting > len(rows):
        print(f"{waiting - len(rows)} more waiting: run it again, or pass --limit")
    for path in rebuilt:
        print(f"rebuilt {path}")
    return 1 if result.errors and not result.checked else 0


def cmd_reclassify(args) -> int:
    paths, _, filters = _load(args)
    store = JobStore(paths.db_file)
    changes: Counter = Counter()
    changed_days: set[str] = set()
    now = utcnow()
    pending: list = []
    folded: list = []
    was_duplicate: dict[int, tuple] = {}  # copies already rejected `duplicate_role` when this run started

    def save() -> None:
        # A run takes minutes: the jobs are judged with no write lock held and
        # saved 100 at a time, so the web app's saves never wait long.
        for job_id, job, cls in pending:
            store.update_extracted(job_id, job)
            store.update_classification(job_id, cls)
        store.commit()
        pending.clear()

    try:
        for row in store.all_jobs():
            if row["reject_code"] == REVIEW_CLEARED:
                continue  # the old review list, cleared on the user's call (2026-10-29): never judged again
            job = row_to_job(row)
            job.required_yoe = None  # no source sets it: it is always read from the text
            job = enrich(job)  # re-extract too, so extraction changes apply
            cls = classify(job, filters, now, check_age=recheck_age(row))
            # The rules judge one posting alone, so a copy rejected `duplicate_role` gets its own
            # status back here and the pass below takes it away again: its day and its verdict are
            # settled there, not counted as a change twice over.
            if row["reject_code"] == DUPLICATE_ROLE:
                was_duplicate[row["id"]] = (row["status"], row["report_date"])
            elif cls.status != row["status"] or cls.eligibility.verdict != row["eligibility"]:
                changes[f"{row['status']} -> {cls.status}"] += 1
                if row["report_date"]:
                    changed_days.add(row["report_date"])
            pending.append((row["id"], job, cls))
            if len(pending) == 100:
                save()
        save()
        # Work the duplicates out again from the stored jobs (duplicates.py): the same rule the
        # daily run uses, so a second run leaves the database exactly as it found it.
        for role in roles_with_copies(store):
            for copy in fold(store, role):
                if was_duplicate.pop(copy.job_id, None):
                    continue  # already a rejected copy, and still is: nothing changed
                changes["duplicate copies rejected"] += 1
                folded.append(copy)
                day = store.get(copy.job_id)["report_date"]  # its day's report now shows it as rejected
                if day:
                    changed_days.add(day)
        # A copy the rule no longer folds keeps the status the rules just gave it back.
        for job_id, (status, day) in was_duplicate.items():
            changes[f"{status} -> {store.get(job_id)['status']}"] += 1
            if day:
                changed_days.add(day)
        store.commit()
        summary = store.last_run_stats()
        rebuilt = [write_report(store, paths.reports_dir, day, summary, now, filters.max_posting_age_days)
                   for day in sorted(changed_days)]
    finally:
        store.close()
    if not changes:
        print("no changes")
    for change, count in changes.most_common():
        print(f"{count:5}  {change}")
    for copy in folded:
        print(f"  #{copy.job_id} {copy.company} - {copy.title}: {copy.reason}")
    for path in rebuilt:
        print(f"rebuilt {path}")
    print("jobs that became shortlisted/visa_list and were never reported go into the next daily report")
    return 0


def cmd_show(args) -> int:
    paths, _, _ = _load(args)
    store = JobStore(paths.db_file)
    try:
        row = store.get(args.job_id)
        if not row:
            print(f"no job #{args.job_id}", file=sys.stderr)
            return 1
        sightings = store.sightings_for([row["id"]])[row["id"]]
    finally:
        store.close()
    print(f"#{row['id']}  {row['title']} — {row['company']}")
    print(f"status: {row['status']}" + (f"  ({row['reject_reason']})" if row["reject_reason"] else ""))
    print(f"eligibility: {row['eligibility']}")
    for reason in json.loads(row["eligibility_reasons_json"]):
        print(f"  - {reason}")
    if row["ai_check_json"]:
        ai = json.loads(row["ai_check_json"])
        cost = f", about ${ai['cost_usd']:.2f}" if ai.get("cost_usd") is not None else ""
        print(f"ai check: {ai['verdict']}" + ("" if ai["verified"] else " (quote not verified)")
              + f"  [{ai['model']}, {ai['checked_at'][:10]}, {ai['searches']} searches{cost}]")
        print(f"  - {ai['reason']}")
        if ai["quote"]:
            print(f'  - "{ai["quote"]}" ({ai["source_url"]})')
    if row["date_check_json"]:
        dc = json.loads(row["date_check_json"])
        print(f"posting date: {dc['posted_at'][:10] if dc['posted_at'] else 'not found'}"
              f"  [{dc['found_by']}, {dc['checked_at'][:10]}]")
        print(f"  - {dc['reason']}")
        if dc["quote"]:
            print(f'  - "{dc["quote"]}" ({dc["source_url"]})')
    print(f"relevance: {row['relevance']}  fit {row['fit_score']}")
    for reason in json.loads(row["relevance_reasons_json"]):
        print(f"  - {reason}")
    print(f"remote: {row['remote_status']}   location: {row['location_raw']}")
    print(f"allowed locations: {', '.join(json.loads(row['allowed_locations_json'])) or '-'}")
    print(f"employment: {row['employment_type']}   yoe: {row['required_yoe']}   salary: {row['salary_raw'] or row['salary_min']}")
    print(f"skills: {', '.join(json.loads(row['skills_json']))}")
    print(f"posted: {row['posted_at']}   first seen: {row['first_seen']}   last seen: {row['last_seen']}")
    print(f"apply: {row['application_url']}")
    for s in sightings:
        print(f"seen on {s['source']}: {s['source_url']}")
    if args.description:
        print("\n" + row["description"])
    return 0


def cmd_serve(args) -> int:
    """The local web app: jobs, contacts, email drafts, sending, tracking."""
    import secrets
    import threading
    import webbrowser

    paths, _, _ = _load(args)
    try:
        import uvicorn

        from .web.app import create_app
    except ImportError:
        raise SystemExit("the web app needs FastAPI: .venv/bin/pip install -e '.[web]'") from None
    port = args.port
    token = secrets.token_urlsafe(24)
    app = create_app(paths, token, allowed_hosts=[f"127.0.0.1:{port}", f"localhost:{port}"])
    url = f"http://127.0.0.1:{port}/"
    print(f"jobhunter on {url}  (Ctrl+C to stop)")
    if not args.no_open:
        threading.Timer(1.0, webbrowser.open, [url]).start()
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
    return 0


def cmd_tailor(args) -> int:
    """A CV tailored to each job: versions/<name>.md and its PDF in the resume folder, attached to the job."""
    from .config import OutreachConfig
    from .cv import build_cv_writer, tailor_for_job

    paths, _, _ = _load(args)
    config = OutreachConfig.load(paths.outreach_file)
    writer, note = build_cv_writer(config)
    if writer is None:
        raise SystemExit(note)
    store = JobStore(paths.db_file)
    try:
        for job_id in args.job_ids:
            meta = tailor_for_job(store, job_id, writer, paths.profile_file, config, utcnow(),
                                  replace_edits=args.replace_edits)
            print(f"#{job_id}: {Path(config.cv_dir).expanduser() / meta['file']} ({meta['pages']} page"
                  f"{'s' if meta['pages'] != 1 else ''}, {meta['model']}, about ${meta['cost_usd']:.3f})")
            print(f"  headline: {meta['headline']}")
            for line in meta["changes"]:
                print(f"  - {line}")
            for line in meta["notes"]:
                print(f"  ! {line}")
            if meta["gaps"]:
                print(f"  the posting asks for, not in your profile: {', '.join(meta['gaps'])}")
    finally:
        store.close()
    return 0


def cmd_rebuild_cv(args) -> int:
    """After you edit a job's CV text by hand: rebuild its PDF (no model) and list lines to look at."""
    from .config import OutreachConfig
    from .cv import TailorError, save_version

    paths, _, _ = _load(args)
    config = OutreachConfig.load(paths.outreach_file)
    store = JobStore(paths.db_file)
    try:
        for job_id in args.job_ids:
            try:
                result = save_version(store, job_id, config, paths.profile_file, utcnow())
            except TailorError as exc:
                print(f"#{job_id}: {exc}")
                continue
            folder = Path(config.resume_dir).expanduser()
            print(f"#{job_id}: {folder / result['source']} -> {Path(config.cv_dir).expanduser() / result['file']} "
                  f"({result['pages']} page{'s' if result['pages'] != 1 else ''})")
            for line in result["notes"]:
                print(f"  ! {line}")
            if result["checks"]:
                print("  These lines say more than your profile; look at them:")
            for line in result["checks"]:
                print(f"  - {line}")
    finally:
        store.close()
    return 0


def cmd_contacts(args) -> int:
    """Find who to email for given jobs, or for shortlisted jobs that have no contact yet (best fit first)."""
    from .config import OutreachConfig
    from .contacts import build_finder, find_contacts

    paths, _, _ = _load(args)
    config = OutreachConfig.load(paths.outreach_file)
    finder, note = build_finder(config)
    if finder is None:
        raise SystemExit(note)
    if note:
        print(note)
    now = utcnow()
    store = JobStore(paths.db_file)
    try:
        if args.job_ids:
            rows = [r for r in (store.get(i) for i in args.job_ids) if r]
        else:
            rows = store.reported_shortlisted()
        account = finder.account()
        if account and account.remaining is not None:
            print(f"Hunter: {account.remaining:g} credits left, reset {account.reset_date}")

        def show(job, lookup):
            from .contacts import chosen_contact

            contact = chosen_contact(store, job, config)
            who = (f"{contact['full_name']} ({contact['position'] or contact['role']}) "
                   f"<{contact['email'] or '?'}> [{contact['email_status'] or 'no email'}]") if contact else "-"
            print(f"#{job['id']:<5} {lookup.company[:28]:28} {lookup.status:9} {who}")
            if lookup.note:
                print(f"       {lookup.note}")

        run = find_contacts(store, finder, rows, now, args.limit, use_claude=not args.no_claude, on_result=show)
    finally:
        store.close()
    print(f"\n{run.looked_up} looked up, {run.found} found, {run.skipped} job boards, "
          f"{run.credits:g} credits, about ${run.cost_usd:.2f}")
    for line in run.notes + run.errors:
        print(f"  {line}")
    return 0


def cmd_linkedin(args) -> int:
    """The one LinkedIn person for a job and the note to send them, shown on the job's card in the app.
    Nothing is ever sent: the user presses Connect themselves (the user's call, 2026-11-05)."""
    from . import tracking
    from .tracking import local_day
    from .contacts import LINKEDIN_NOTE_LIMIT, clean_linkedin
    from .errors import BadRequest
    from .store.applications import (
        LINKEDIN_STEPS, add_event, get_application, set_linkedin, set_linkedin_followup, set_linkedin_step,
    )
    from .text import parse_datetime

    paths, _, _ = _load(args)
    now = utcnow()
    store = JobStore(paths.db_file)
    try:
        row = store.get(args.job_id)
        if not row:
            print(f"no job #{args.job_id}", file=sys.stderr)
            return 1
        steps = {step: getattr(args, f"{step}_at") for step in LINKEDIN_STEPS}
        if all(v is None for v in (args.url, args.note, args.followup, *steps.values())):
            app = get_application(store, args.job_id)  # nothing given: only show what the job has
        else:
            app = tracking.ensure_application(store, args.job_id, now)
            try:
                url = clean_linkedin(args.url) if args.url is not None else app["linkedin_url"]
            except BadRequest as exc:
                print(str(exc), file=sys.stderr)
                return 1
            note = args.note if args.note is not None else app["linkedin_note"]
            set_linkedin(store, args.job_id, url, (note or "").strip() or None, now)
            if args.url is not None and url != app["linkedin_url"]:
                add_event(store, args.job_id, "linkedin",
                          f"LinkedIn contact: {url}" if url else "LinkedIn contact cleared", now)
            if args.followup is not None:
                set_linkedin_followup(store, args.job_id, args.followup.strip() or None, now)
            for step, given in steps.items():  # a date to backfill, or "" to clear the step
                if given is None:
                    continue
                when = parse_datetime(given) if given.strip() else None
                if given.strip() and when is None:
                    print(f"--{step}-at: not a date: {given}", file=sys.stderr)
                    return 1
                set_linkedin_step(store, args.job_id, step, when, now)
                add_event(store, args.job_id, "linkedin",
                          f"LinkedIn {step}: {local_day(when)}" if when else f"LinkedIn {step} cleared", now)
            store.commit()
            app = get_application(store, args.job_id)
    finally:
        store.close()
    print(f"#{row['id']}  {row['title']} — {row['company']}")
    print(f"LinkedIn: {(app['linkedin_url'] if app else None) or '-'}")
    text = (app["linkedin_note"] if app else None) or ""
    over = f", over the {LINKEDIN_NOTE_LIMIT} LinkedIn allows" if len(text) > LINKEDIN_NOTE_LIMIT else ""
    print(f"Note ({len(text)} characters{over}): {text or '-'}")
    print(f"Follow-up: {(app['linkedin_followup'] if app else None) or '-'}")
    where = " ".join(f"{step}={(app[column] if app else None) or '-'}"
                     for step, column in LINKEDIN_STEPS.items())
    print(f"Where: {where}")
    return 0


def _job_ref(value: str) -> int | None:
    if value == "-":
        return None
    try:
        return int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"a job id, or - for none: {value}") from None


def cmd_timing(args) -> int:
    """How long each apply-job step took and what slowed it (timing.py). It reads no config or
    registers (`_load`): the skill calls it about eight times a job, so it must start fast."""
    from . import timing

    root = resolve_root(args.home)
    path = timing.log_file(root)
    now = utcnow()
    try:
        if args.action == "start":
            print(f"timing run {timing.start(path, now)}")
        elif args.action == "mark":
            timing.mark(path, args.job, args.step, now, site=args.site)
            site = timing.site_name(args.site)
            print(f"{'#' + str(args.job) if args.job is not None else '-'} {args.step}"
                  f"{' (' + site + ')' if site else ''} {now:%H:%M:%S}Z")
        elif args.action == "snag":
            timing.snag(path, args.job, args.text, args.fix, now)
            print(f"snag noted {now:%H:%M:%S}Z: mark the step again once it is sorted")
        elif args.action == "note":
            timing.note(path, args.job, args.text, now)
            print(f"note noted {now:%H:%M:%S}Z")
        elif args.action == "mirror":
            return _timing_mirror(args, root, path, now)
        else:
            _timing_report(args, root, path, now)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


def _timing_mirror(args, root: Path, path: Path, now) -> int:
    """Score the job's CV against the posting's must-haves (skimzone.py) and keep it in the open run."""
    from . import skimzone, timing
    from .config import OutreachConfig
    from .contacts import clean_company_name
    from .cv import version_of
    from .store.applications import get_application

    must = skimzone.terms(args.must)
    if not must:
        raise ValueError('--must needs the posting\'s must-have terms: "Python; PostgreSQL; AWS Lambda"')
    store = JobStore(Paths(root).db_file)
    try:
        job = store.get(args.job)
        if job is None:
            raise ValueError(f"no job #{args.job}")
        source = version_of(OutreachConfig.load(Paths(root).outreach_file), clean_company_name(job["company"])[0],
                            get_application(store, args.job))
    finally:
        store.close()
    if source is None:
        raise ValueError(f"#{args.job} has no tailored CV in versions/ (press Tailor CV first)")
    sc = skimzone.score(must, source.read_text())
    run = timing.mirror(path, args.job, args.stage, sc.terms, sc.top, sc.on_cv, now)
    print(f"#{args.job} {args.stage}: {len(sc.top)} of {len(sc.terms)} must-haves in the top part, "
          f"{len(sc.on_cv)} on the CV ({source.name})")
    for term in sc.terms:
        where = "top part" if term in sc.top else "on the CV" if term in sc.on_cv else "not on the CV"
        print(f"  {term}: {where}")
    if run is None:
        print("  (no apply-job run open: shown, not recorded)")
    return 0


def _timing_report(args, root: Path, path: Path, now) -> None:
    """The report, with the app's skips (the database) and the run's cost (Claude Code's session log)."""
    from . import sessionlog, timing
    from .store.applications import skipped_between
    from .tracking import SKIP_REASONS

    records = timing.read(path)
    all_runs = timing.runs(records)
    shown = list(dict.fromkeys([*all_runs[-5:], *([args.run] if args.run in all_runs else [])]))
    windows = {r: timing.window(records, r, now) for r in shown}
    labels: dict[int, str] = {}
    skips: dict[str, dict[int, tuple[str, str]]] = {}
    db = Paths(root).db_file
    if db.exists() and records:
        store = JobStore(db)
        try:
            for r, (start, end) in windows.items():
                skips[r] = {row["job_id"]: (SKIP_REASONS.get(row["skip_reason"] or "", row["skip_reason"]),
                                            row["company"]) for row in skipped_between(store, start, end, "skipped")}
            for job_id in {x["job"] for x in records if x.get("job") is not None}:
                row = store.get(job_id)
                if row:
                    labels[job_id] = f"#{job_id} {row['company']}"
        finally:
            store.close()
    costs = timing.load_costs(timing.costs_file(root))
    run = args.run or (all_runs[-1] if all_runs else None)  # the logs are GBs: read only what isn't saved
    turns = sessionlog.turns_for({r: w for r, w in windows.items() if r == run or r not in costs})
    fresh = {r: timing.cost(timing.run_segments(records, r, now), turns[r]) for r in turns}
    if fresh:
        costs.update(fresh)
        timing.save_costs(timing.costs_file(root), costs)
    print(timing.report(records, now, run=args.run, labels=labels, skips=skips, turns=turns, costs=costs), end="")


def cmd_portal(args) -> int:
    """Job-site accounts (portal.py): what a run may create, the account steps, and the verify email.
    No password ever passes through here: the Chrome extension fills it on the page."""
    from . import portal
    from .store.applications import add_event, events_of_kind

    root = resolve_root(args.home)
    paths = Paths(root)
    settings = portal.Settings.load(portal.settings_file(root))
    now = utcnow()
    if args.action == "verify":
        from .mailer import GmailInbox, mail_account

        load_dotenv(paths.env_file)
        account = mail_account()
        if account is None:
            print("none: set GMAIL_ADDRESS and GMAIL_APP_PASSWORD in .env so the verify email can be read")
            return 1
        since = now - timedelta(minutes=args.since)
        wait = settings.verify_wait_seconds if args.wait is None else args.wait
        inbox = GmailInbox(account)
        try:
            found = portal.find_verification(inbox, args.url, since, wait=wait)
        finally:
            inbox.close()
        if found is None:
            print(f"none: no {portal.portal_for(args.url).name} verify email for {portal.host_of(args.url)} "
                  f"since {since:%Y-%m-%d %H:%M}Z (waited {wait:.0f} s)")
            return 1
        print(found.line())
        return 0
    store = JobStore(paths.db_file)
    try:
        if args.action == "mark":
            if store.get(args.job) is None:
                print(f"no job #{args.job}", file=sys.stderr)
                return 1
            try:
                detail = portal.event_detail(args.state, args.url, args.note or "")
            except ValueError as exc:
                print(str(exc), file=sys.stderr)
                return 1
            add_event(store, args.job, portal.EVENT, detail, now)
            store.conn.commit()
            print(f"#{args.job} {detail}")
            return 0
        events = events_of_kind(store, portal.EVENT)
    finally:
        store.close()
    left = portal.left_today(events, settings, now)
    print(f"auto_create: {'on' if settings.auto_create else 'off'}; new accounts in the last 24 h: "
          f"{portal.created_since(events, now - timedelta(days=1))} of {settings.max_new_per_day}; "
          f"may create now: {'yes, ' + str(left) + ' left' if left else 'no'}")
    for host, (state, at, job_id, note) in sorted(portal.latest_by_host(events).items()):
        print(f"  {host}: {state} {at[:16]} (#{job_id}){': ' + note if note else ''}")
    return 0


def cmd_inbox(args) -> int:
    """Check Gmail for replies and bounces to the emails sent from the app."""
    from .config import OutreachConfig
    from .mailer import check_inbox, mail_account

    paths, _, _ = _load(args)
    account = mail_account()
    if account is None:
        raise SystemExit("set GMAIL_ADDRESS and GMAIL_APP_PASSWORD in .env")
    store = JobStore(paths.db_file)
    try:
        result = check_inbox(store, account, OutreachConfig.load(paths.outreach_file), utcnow(), dry_run=args.dry_run)
    finally:
        store.close()
    if args.dry_run:
        print(f"Dry run, nothing changed. Rejection emails that would close {len(result.rejected)} jobs:")
    else:
        print(f"{result.scanned} new messages: {result.replies} replies, {result.probable} probable, "
              f"{result.auto_replies} auto-replies, {result.bounces} bounces, {len(result.rejected)} closed as rejected")
    for line in result.rejected:
        print(f"  closed: {line}" if not args.dry_run else f"  {line}")
    for line in result.resolved + result.notes:
        print(f"  {line}")
    return 0


def cmd_stats(args) -> int:
    paths, _, _ = _load(args)
    store = JobStore(paths.db_file)
    try:
        print(json.dumps(store.counts(), indent=2))
    finally:
        store.close()
    return 0


def cmd_sources(args) -> int:
    _, sources_config, _ = _load(args)
    sources, notes = build_sources(sources_config)
    for source in sources:
        print(f"enabled   {source.name}")
    for note in notes:
        print(f"skipped   {note}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="jobhunter", description=__doc__)
    parser.add_argument("--home", help="project folder (default: $JOBHUNTER_HOME, else the folder holding config/)")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser(
        "run",
        help="fetch every source, store, classify new jobs, write reports/<date>.md",
        description="Without dates: new jobs go into today's report. With --from/--to or --days: "
        "the sources are fetched once and every job posted in the range goes into the report "
        "for the day it was posted (one file per day).",
    )
    p.add_argument("--sources", help="comma-separated source names, e.g. himalayas,lever")
    p.add_argument("--skip", help="comma-separated source names to leave out, e.g. serpapi")
    p.add_argument("--from", dest="from_date", type=_date, metavar="YYYY-MM-DD", help="first day of a date range")
    p.add_argument("--to", dest="to_date", type=_date, metavar="YYYY-MM-DD", help="last day of the range (default: today)")
    p.add_argument("--days", type=int, metavar="N", help="the last N days, today included (--days 7 = this week)")
    p.add_argument("--no-report", action="store_true", help="store and classify only")
    p.add_argument("--no-ai", action="store_true",
                   help="no model calls: skip posting dates, the AI check, the fit grade, CVs, cover letters and "
                   "AI-written email lines")
    p.add_argument("--no-outreach", action="store_true",
                   help="skip contact lookups, drafts, CVs, cover letters and the inbox check")
    p.add_argument("--digest", action="store_true",
                   help="at the end, write today's digest (`jobhunter digest`); a digest failure never fails the run")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser(
        "digest",
        help="the day's top 3-5 jobs and one small project idea each: reports/digest_<date>.md",
        description="Code picks the jobs filed that day (shortlisted or visa list, still New), one per company, "
        "by fit score, only scores of min_score or more (config/digest.json). The model writes one idea per job "
        "from the posting and your Skills section; code drops an idea whose quote is not in the posting or that "
        "claims experience. Each kept idea is a suggested project. Re-running a day asks nothing new for a job "
        "that already has a project. Nothing is built.",
    )
    p.add_argument("--date", type=_date, metavar="YYYY-MM-DD", help="the report day (default: today)")
    p.add_argument("--top", type=int, metavar="N", help="at most N jobs (default: top in config/digest.json; max 5)")
    p.set_defaults(func=cmd_digest)

    p = sub.add_parser("serve", help="the local web app: jobs, who to contact, email drafts, sending, tracking")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--no-open", action="store_true", help="do not open the browser")
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser(
        "contacts",
        help="find who to email (Hunter, then Claude) for jobs, or for shortlisted jobs without a contact",
        description="Per company, once. Without ids: shortlisted jobs that are in a report, best fit first.",
    )
    p.add_argument("job_ids", type=int, nargs="*")
    p.add_argument("--limit", type=int, metavar="N", help="look up at most N new companies")
    p.add_argument("--no-claude", action="store_true", help="Hunter only, no Claude web search")
    p.set_defaults(func=cmd_contacts)

    p = sub.add_parser(
        "tailor",
        help="tailor your CV to jobs (resume.md layout, profile facts) and attach it to them",
        description="The model picks, orders and rewords your profile's bullets and skills for the posting; code "
        "checks every line against profile/master_profile.md. Writes versions/<name>.md and its PDF in "
        "resume_dir (config/outreach.json), and makes the PDF the job's email attachment.",
    )
    p.add_argument("job_ids", type=int, nargs="+")
    p.add_argument("--replace-edits", action="store_true", help="tailor again even if you edited the CV by hand")
    p.set_defaults(func=cmd_tailor)

    p = sub.add_parser(
        "rebuild-cv",
        help="rebuild a job's CV PDF after you edited its text, and list lines that say more than your profile",
        description="Edit resume/versions/<name>.md in any editor (delete a line, or put // in front of it), then "
        "run this: build.py rebuilds the PDF with no model, so what you wrote is what prints. Works for tailored "
        "CVs and ones you made by hand. The Edit CV text button in `jobhunter serve` does the same.",
    )
    p.add_argument("job_ids", type=int, nargs="+")
    p.set_defaults(func=cmd_rebuild_cv)

    p = sub.add_parser(
        "linkedin",
        help="set the one LinkedIn person for a job and the note to send them (shown on the job's card)",
        description="Outreach is one LinkedIn note per job (the user's call, 2026-11-05). Code never sends it: "
        "you press Connect yourself. Without --url or --note, prints what the job has.",
    )
    p.add_argument("job_id", type=int)
    p.add_argument("--url", help="the person's LinkedIn profile link (empty string clears it)")
    p.add_argument("--note", help="the connection note, at most 300 characters")
    p.add_argument("--followup", help="the message to send once they accept (one closed question, no second pitch)")
    for step in ("sent", "accepted", "replied"):
        p.add_argument(f"--{step}-at", help=f"the day the invite was {step} (a date, or an empty string to clear)")
    p.set_defaults(func=cmd_linkedin)

    p = sub.add_parser("inbox", help="check Gmail for replies, bounces and rejections (also runs in the daily run)")
    p.add_argument("--dry-run", action="store_true", help="only list the jobs rejection emails would close")
    p.set_defaults(func=cmd_inbox)

    p = sub.add_parser(
        "check",
        help="AI web check: can the company hire from Lebanon? (shortlisted jobs the rules left unclear; "
        "models in config/ai_check.json)",
        description="The model in config/ai_check.json reads the job's pages (DeepSeek), then searches the web for "
        "the ones it could not settle (web_model, e.g. Claude Code), and returns a verdict with a quote. The quote must be "
        "found word for word on the page before it changes a job's status. Without ids: the unchecked "
        "shortlisted jobs the rules left unclear, newest first, up to max_jobs_per_run from config/ai_check.json.",
    )
    p.add_argument("job_ids", type=int, nargs="*", help="check these jobs (again, if already checked)")
    p.add_argument("--limit", type=int, metavar="N", help="check at most N jobs (default: max_jobs_per_run)")
    p.add_argument("--recheck", action="store_true", help="include jobs already checked (unknown or unverified)")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser(
        "links",
        help="find the real application page of To apply jobs a board listed, and which are closed (links.py)",
        description="freehire's Apply redirect and Arbeitnow's /apply are followed to the employer's own form, which "
        "becomes the job's application link; freehire's closed_at and LinkedIn's 'No longer accepting applications' "
        "say a posting is closed. Without ids: the To apply column's freehire, Arbeitnow and LinkedIn jobs.",
    )
    p.add_argument("job_ids", type=int, nargs="*", help="look up these jobs")
    p.add_argument("--skip-closed", action="store_true",
                   help="move closed postings to Closed as skipped (reason: Not open to me), quoting why")
    p.add_argument("--dry-run", action="store_true", help="print what was found, write nothing")
    p.add_argument("--pause", type=float, default=1.0, help="seconds to wait before each request (default 1)")
    p.set_defaults(func=cmd_links)

    p = sub.add_parser(
        "dates",
        help="find when undated shortlisted jobs were posted (job pages, then web search; config/ai_check.json)",
        description="Code reads the schema.org datePosted on the job's own pages; when none has one, web_model "
        "(Claude Code) searches the web and quotes the words that state the date. Code finds the quote on the page "
        "and reads the date from it, then the age rule judges the job. Without ids: the undated shortlisted jobs "
        "not looked up yet, newest first, up to max_dates_per_run.",
    )
    p.add_argument("job_ids", type=int, nargs="*", help="look up these jobs (again, if already looked up)")
    p.add_argument("--limit", type=int, metavar="N", help="look up at most N jobs (default: max_dates_per_run)")
    p.add_argument("--recheck", action="store_true", help="include jobs looked up before without finding a date")
    p.set_defaults(func=cmd_dates)

    p = sub.add_parser(
        "grade",
        help="Fit score 0-100 for shown jobs, by your rubric (sorting only)",
        description="The model reads each posting for seniority, required skills, domain, benefits, equity and "
        "the AI engineering culture (each quoted); code scores those, years, visa and location, and salary, and "
        "adds them up (rubric.py). Then companies whose postings do not show their AI culture are looked up. It only "
        "sorts: it never changes a job's status. Without ids: the open (New or Saved) shortlisted and "
        "visa-list jobs from the last lookback_days that have no score yet.",
    )
    p.add_argument("job_ids", type=int, nargs="*", help="grade these jobs (again, if already graded)")
    p.add_argument("--regrade", action="store_true", help="score open jobs again")
    p.add_argument("--no-interviews", action="store_true", help="skip the company AI culture lookup")
    p.add_argument("--rescore", action="store_true",
                   help="no model: score the open scored jobs again from their stored answers (after changing "
                   "FIT_SALARY_FLOORS or the rubric)")
    p.add_argument("--days", type=int, metavar="N", help="look back N report days (default: lookback_days)")
    p.add_argument("--limit", type=int, metavar="N", help="grade at most N jobs")
    p.set_defaults(func=cmd_grade)

    p = sub.add_parser("report", help="rebuild reports/<date>.md from the database")
    p.add_argument("--date", type=_date, metavar="YYYY-MM-DD",
                   help="the day to rebuild (default: today, adding relevant jobs never reported)")
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("reclassify", help="re-apply the filters to every stored job (after editing them); "
                       "jobs cleared from the old review list are skipped")
    p.set_defaults(func=cmd_reclassify)

    p = sub.add_parser("show", help="everything stored about one job, and why it got its status")
    p.add_argument("job_id", type=int)
    p.add_argument("-d", "--description", action="store_true", help="print the full description too")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("stats", help="counts by status and source")
    p.set_defaults(func=cmd_stats)

    p = sub.add_parser("boards", help="company job boards watched: a shortlisted job's, one a visa job site "
                                      "links to (discover), or one you added")
    p.add_argument("--add", metavar="KIND:SLUG", help="watch a board by hand, e.g. ashby:manex (checked first)")
    p.add_argument("--company", help="with --add: the company's name (default: the slug)")
    p.add_argument("--remove", metavar="KIND:SLUG", help="stop watching one, e.g. ashby:dualentry (never re-added)")
    p.add_argument("--all", action="store_true", help="include removed boards")
    p.set_defaults(func=cmd_boards)

    p = sub.add_parser("discover", help="watch the company boards EuropeVisaJobs and The Stack point to")
    p.add_argument("--dry-run", action="store_true", help="show what would be added; write nothing")
    p.set_defaults(func=cmd_discover)

    p = sub.add_parser("sources", help="which sources are enabled")
    p.set_defaults(func=cmd_sources)

    p = sub.add_parser("sponsors", help="government lists of visa sponsors (UK, NL, IE) for the visa list",
                       description="Without options: what is downloaded. The daily run refreshes them every "
                                   "refresh_days (visa_list in config/filters.json).")
    p.add_argument("--update", action="store_true", help="download the lists now")
    p.add_argument("--company", help="look a company up in each list")
    p.add_argument("--place", help="with --company: the job's town, for one-word names (e.g. London)")
    p.add_argument("--import-sites", metavar="CSV",
                   help="a Company,Country CSV of employers a visa-sponsorship site lists (sponsor_sites.py)")
    p.add_argument("--site", default="JobDelulu", help="with --import-sites: the site's name")
    p.set_defaults(func=cmd_sponsors)

    p = sub.add_parser("timing", help="how long each apply-job step took and what slowed it (the skill marks "
                       "each step; `report` adds it up)")
    tsub = p.add_subparsers(dest="action", required=True)
    tsub.add_parser("start", help="begin a new run (a mark with no open run begins one too)")
    t = tsub.add_parser("mark", help="a step begins now; it lasts until the next mark")
    t.add_argument("job", type=_job_ref, help="the job id, or - for setup, report and waiting")
    t.add_argument("step", help="setup, posting, tailor, cv, mirror, form, linkedin, cover, report or waiting")
    t.add_argument("--site", help="on a form mark: the form page's URL (or host), for the minutes per form site")
    t = tsub.add_parser("snag", help="something went wrong: the time until the next mark counts as lost")
    t.add_argument("job", type=_job_ref)
    t.add_argument("text", help="what happened")
    t.add_argument("--fix", help="what would avoid it next time: a skill line, a code change, a profile answer")
    t = tsub.add_parser("note", help="a puzzle or a guess, no time counted")
    t.add_argument("job", type=_job_ref)
    t.add_argument("text")
    t = tsub.add_parser("mirror", help="score the job's CV for the posting's must-haves (before the mirror "
                        "edit, and after the rebuild) and keep it in the open run")
    t.add_argument("job", type=int)
    t.add_argument("stage", choices=("before", "after"))
    t.add_argument("--must", required=True, help='the posting\'s must-have terms, in its words: "Python; PostgreSQL"')
    t = tsub.add_parser("report", help="the run's minutes per job and step, its cost, skips, form sites, "
                        "mirroring, snags and notes, past runs")
    t.add_argument("--run", help="a run id (default: the latest)")
    p.set_defaults(func=cmd_timing)

    p = sub.add_parser("portal", help="job-site accounts (Workday, SuccessFactors...): may a run create one, "
                       "record a step, read the verify email (the Chrome extension fills the password)")
    psub = p.add_subparsers(dest="action", required=True)
    psub.add_parser("status", help="auto_create, how many new accounts are left today, every site's last step")
    t = psub.add_parser("mark", help="record an account step on a job")
    t.add_argument("job", type=int)
    t.add_argument("state", choices=("created", "verified", "signed_in", "needs_user"))
    t.add_argument("url", help="the sign-up or application page (its host names the account)")
    t.add_argument("--note", help="what happened, in a few words (needs_user: why)")
    t = psub.add_parser("verify", help="the link or code the site emailed after sign-up: prints 'link <url>', "
                        "'code <digits>' or 'none: ...' (exit 1)")
    t.add_argument("url", help="the application page: only a link to this host, or mail from its sender, counts")
    t.add_argument("--since", type=int, default=15, metavar="MINUTES",
                   help="only mail newer than this many minutes (default 15: when the sign-up began)")
    t.add_argument("--wait", type=float, help="seconds to keep looking (default: verify_wait_seconds)")
    p.set_defaults(func=cmd_portal)

    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # httpx logs full request URLs at INFO, which would put the SerpApi key in logs.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    return args.func(args)

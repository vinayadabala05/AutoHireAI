"""Command line for the job-search autopilot.

python -m app.autopilot init                # create config/autohire.yaml + config/profile.yaml
python -m app.autopilot preview             # list matching jobs + scores, change nothing
python -m app.autopilot run --once          # one run in the configured mode
python -m app.autopilot run                 # keep running every polling_interval_minutes
python -m app.autopilot run --mode review   # override the mode for this invocation
python -m app.autopilot history             # what has been processed so far

python -m app.autopilot connect linkedin    # log in yourself in a visible browser; session saved
python -m app.autopilot connect workday --url https://acme.wd5.myworkdayjobs.com/...
python -m app.autopilot disconnect linkedin # delete the saved session
python -m app.autopilot sessions [--check]  # list sessions (--check verifies them online)
python -m app.autopilot pending             # jobs waiting on you + unanswered questions
python -m app.autopilot answer              # answer pending questions (remembered for later)
python -m app.autopilot retry               # re-apply pending jobs whose blocker is cleared
python -m app.autopilot activity            # recent live-activity events
"""

import argparse
import asyncio
import shutil
import sys
from pathlib import Path

from app.autopilot.config import DEFAULT_CONFIG_PATH, AutopilotConfig, RunMode
from app.autopilot.service import AutopilotService
from app.browser_automation.boards import Board
from app.browser_automation.service import BrowserAutomationService
from app.core.logging import configure_logging
from app.core.settings import settings
from app.job_monitoring.models import ProcessedJob, ProcessingOutcome

_EXAMPLES_DIR = Path(__file__).parent / "examples"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.autopilot", description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument("-v", "--verbose", action="store_true", help="Show per-job log lines.")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="Create example config and profile files.")
    sub.add_parser("preview", help="Show matching jobs and scores without applying.")
    run = sub.add_parser("run", help="Search and apply.")
    run.add_argument("--once", action="store_true", help="Run a single pass and exit.")
    run.add_argument("--mode", type=RunMode, choices=list(RunMode), default=None)
    history = sub.add_parser("history", help="Show processed jobs.")
    history.add_argument("--limit", type=int, default=30)

    boards = [b.value for b in Board]
    connect = sub.add_parser("connect", help="Log in to a job board and save the session.")
    connect.add_argument("board", choices=boards)
    connect.add_argument("--url", help="Workday: a job URL on the company's Workday site.")
    connect.add_argument("--timeout", type=int, default=None, help="Seconds to wait for login.")
    disconnect = sub.add_parser("disconnect", help="Delete a saved board session.")
    disconnect.add_argument("board", choices=boards)
    disconnect.add_argument("--url", help="Workday: a job URL on the company's Workday site.")
    sessions = sub.add_parser("sessions", help="List saved board sessions.")
    sessions.add_argument("--check", action="store_true", help="Verify each session online.")
    sub.add_parser("pending", help="Jobs waiting on you, with unanswered questions.")
    sub.add_parser("answer", help="Answer pending screening questions interactively.")
    retry = sub.add_parser("retry", help="Re-apply pending jobs whose blocker is cleared.")
    retry.add_argument("--force", action="store_true", help="Retry even if not cleared.")
    retry.add_argument("--mode", type=RunMode, choices=list(RunMode), default=None)
    activity = sub.add_parser("activity", help="Recent auto-apply activity.")
    activity.add_argument("--limit", type=int, default=40)

    args = parser.parse_args(argv)
    if args.command == "init":
        return _init(args.config)
    if args.command in ("connect", "disconnect", "sessions", "pending", "answer", "activity"):
        configure_logging()
        try:
            config = AutopilotConfig.load(args.config)
        except FileNotFoundError as exc:
            print(exc, file=sys.stderr)
            return 1
        return _boards_command(
            args, BrowserAutomationService.for_boards(config.boards, config.data_dir)
        )

    if args.command in ("preview", "history") and not args.verbose:
        settings.LOG_LEVEL = "WARNING"  # keep the job list readable
    configure_logging()
    try:
        service = AutopilotService.from_config_file(args.config, mode=getattr(args, "mode", None))
    except FileNotFoundError as exc:
        print(exc, file=sys.stderr)
        return 1

    if args.command == "preview":
        return asyncio.run(_preview(service))
    if args.command == "history":
        for item in service.history(args.limit):
            print(
                f"{item.processed_at:%Y-%m-%d %H:%M}  {_label(item):<9}  "
                f"{item.company} - {item.title}\n    {item.source_url}\n    {item.detail or ''}"
            )
        return 0
    if args.command == "retry":
        return asyncio.run(_retry(service, force=args.force))
    return asyncio.run(_run(service, once=args.once))


def _label(item: ProcessedJob) -> str:
    if item.outcome is ProcessingOutcome.SKIPPED and (item.detail or "").startswith("Dry run"):
        return "prepared"
    if item.submission_status is not None and item.outcome is not ProcessingOutcome.SUBMITTED:
        return item.submission_status.value
    return item.outcome.value


def _boards_command(args: argparse.Namespace, browser: BrowserAutomationService) -> int:
    if args.command == "connect":
        print(
            f"Opening a browser for {args.board}. Log in yourself; the window closes once you are "
            "logged in. Your password is never stored.\n"
            "Note: job boards' terms prohibit automation and accounts can be restricted."
        )
        status = asyncio.run(
            browser.connect_board(args.board, url=args.url, timeout_seconds=args.timeout)
        )
        print(f"{status.board}: {status.state.value} - {status.message}")
        return 0 if status.state.value == "connected" else 1
    if args.command == "disconnect":
        removed = browser.disconnect_board(args.board, url=args.url)
        print(f"{args.board}: {'session deleted' if removed else 'no saved session'}")
        return 0
    if args.command == "sessions":
        for info in asyncio.run(browser.list_sessions(check_online=args.check)):
            valid = {True: "valid", False: "EXPIRED", None: "unknown"}[info.valid]
            state = valid if info.connected else "not connected"
            print(f"{info.board:<22} {state:<14} {info.reason}")
        for board, usage in browser.board_usage().items():
            if usage["daily_cap"] or usage["blocked_until"]:
                print(
                    f"  {board}: {usage['used_today']}/{usage['daily_cap'] or 'inf'} today, "
                    f"mode {usage['mode']}"
                    + (
                        f", backing off until {usage['blocked_until']}"
                        if usage["blocked_until"]
                        else ""
                    )
                )
        return 0
    if args.command == "pending":
        jobs = browser.pending_jobs()
        if not jobs:
            print("Nothing pending.")
        for entry in jobs:
            print(f"[{entry.status}] {entry.company} - {entry.title}  ({entry.job_id[:12]})")
            print(f"    {entry.reason}")
            for question in entry.questions:
                options = f"  options: {' | '.join(question.options)}" if question.options else ""
                print(f"    ? {question.label}{options}")
        return 0
    if args.command == "answer":
        return _answer_interactively(browser)
    for event in browser.recent_activity(args.limit):
        shot = f"  [{event.screenshot_path}]" if event.screenshot_path else ""
        print(
            f"{event.timestamp:%m-%d %H:%M:%S} {(event.job_id or '')[:10]:<10} "
            f"{event.step:<12} {event.message}{shot}"
        )
    return 0


def _answer_interactively(browser: BrowserAutomationService) -> int:
    pending = browser.pending_questions()
    if not pending:
        print("No unanswered questions.")
        return 0
    print("Answer each question (empty = skip). Answers are remembered for every later form.")
    asked: set[str] = set()
    for entry in pending:
        answers: dict[str, str] = {}
        for question in entry.questions:
            if question.key in asked:
                continue
            asked.add(question.key)
            options = f" [{' / '.join(question.options)}]" if question.options else ""
            reply = input(f"{entry.company}: {question.label}{options}\n> ").strip()
            if reply:
                answers[question.label] = reply
        if answers:
            browser.submit_answers(entry.job_id, answers)
    print("Saved. Run `python -m app.autopilot retry` to apply to the jobs that are now ready.")
    return 0


async def _retry(service: AutopilotService, *, force: bool) -> int:
    try:
        dispatcher = service._dispatcher  # noqa: SLF001
        results = await dispatcher.retry_pending(service.profile, force=force)
        if not results:
            print("Nothing ready to retry (see `pending`).")
        for entry, outcome in results:
            status = (
                outcome.submission_status.value
                if outcome.submission_status
                else outcome.outcome.value
            )
            print(f"{status:<16} {entry.company} - {entry.title}: {'; '.join(outcome.reasons[:2])}")
        return 0
    finally:
        await service.close()


def _init(config_path: Path) -> int:
    targets = {
        config_path: _EXAMPLES_DIR / "autohire.yaml",
        config_path.parent / "profile.yaml": _EXAMPLES_DIR / "profile.yaml",
    }
    for target, source in targets.items():
        if target.exists():
            print(f"exists, left unchanged: {target}")
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        print(f"created: {target}")
    print(
        "\nNext: fill in config/profile.yaml with your details, list the companies to watch in "
        "config/autohire.yaml, then run `python -m app.autopilot preview`."
    )
    return 0


async def _preview(service: AutopilotService) -> int:
    previews = await service.preview()
    if not previews:
        print("No new jobs matched your filters.")
    for p in previews:
        print(f"[{p.decision.value.upper():<5}] {p.score:5.1f}  {p.company} - {p.title}")
        print(f"         {p.location or 'location n/a'}  {p.url}")
    return 0


async def _run(service: AutopilotService, *, once: bool) -> int:
    try:
        if once:
            report = await service.run_once()
            for item in report.results:
                print(f"{_label(item):<9} {item.company} - {item.title}: {item.detail or ''}")
            return 1 if report.errors else 0
        await service.start()
        print(
            f"Autopilot running in '{service.config.mode.value}' mode every "
            f"{service.config.polling_interval_minutes:g} min. Press Ctrl+C to stop."
        )
        await asyncio.Event().wait()
        return 0
    finally:
        await service.close()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130) from None

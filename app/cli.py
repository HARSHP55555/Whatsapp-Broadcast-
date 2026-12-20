"""
Command line interface: ``python -m app.cli <command>``.

Commands: preflight, templates, send-test, contacts, campaign, worker.
Settings load with defaults, so the CLI starts without credentials and
``preflight`` can report them as FAIL. Log lines go to stderr, so stdout holds
only the command output (plain or JSON).
"""
import argparse
import asyncio
import json
import logging
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

import aiohttp

from app.config import settings
from app.models.schemas import COL_TEMPLATES
from app.services import admin_actions, campaigns, contacts, reporting, templates
from app.services.database import Database
from app.services.preflight import run_preflight
from app.services.templates import TemplateValidationError
from app.services.whatsapp import WhatsAppAPIError
from app.utils.logger import logger


def _emit(value: Any) -> None:
    """Print a value as indented JSON (ObjectId and datetime become strings)."""
    print(json.dumps(value, indent=2, default=str))


def _load_json_file(path: str) -> Dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except OSError as exc:
        raise ValueError(f"Cannot read {path}: {exc.strerror or type(exc).__name__}")
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path} is not valid JSON: {exc.msg} (line {exc.lineno})")
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return data


@asynccontextmanager
async def _database():
    """Connect for commands that read or write MongoDB, close afterwards."""
    database = Database()
    await database.connect()
    try:
        yield
    finally:
        await database.close()


# Commands --------------------------------------------------------------
async def cmd_preflight(args) -> int:
    report = await run_preflight()
    if args.json:
        _emit(report.to_dict())
    else:
        print(report.format())
    return report.exit_code


async def cmd_templates_sync(args) -> int:
    async with _database():
        _emit(await templates.sync_templates())
    return 0


async def cmd_templates_list(args) -> int:
    async with _database():
        cursor = Database.collection(COL_TEMPLATES).find({}).sort(
            [("name", 1), ("language", 1)]
        )
        for doc in [d async for d in cursor]:
            quality = doc.get("quality_score", doc.get("quality"))
            if isinstance(quality, dict):
                quality = quality.get("score")
            print(
                f"{doc.get('name')}\t{doc.get('language')}\t{doc.get('status')}"
                f"\t{doc.get('category')}\t{quality or '-'}"
            )
    return 0


async def cmd_templates_create(args) -> int:
    spec = _load_json_file(args.file)
    async with _database():
        _emit(await templates.create_template(spec))
    return 0


async def cmd_templates_upload_header(args) -> int:
    handle = await templates.upload_header_media(args.file)
    _emit({"handle": handle})
    return 0


async def cmd_send_test(args) -> int:
    result = await admin_actions.send_test_template(
        args.to, args.template, args.language, args.param
    )
    _emit(result)
    return 0


async def cmd_contacts_import(args) -> int:
    path = Path(args.file)
    if not path.is_file():
        raise ValueError(f"Cannot read {args.file}: not a file")
    async with _database():
        result = await contacts.import_csv(path, source_hint=path.name)
    _emit({"accepted": result.accepted, "rejected": result.rejected})
    return 0


async def cmd_campaign_create(args) -> int:
    spec = _load_json_file(args.file)
    async with _database():
        campaign = await admin_actions.create_campaign_from_spec(spec, "cli")
    _emit({"campaign_id": str(campaign["_id"]), "status": campaign["status"]})
    return 0


async def cmd_campaign_dry_run(args) -> int:
    async with _database():
        _emit(await campaigns.dry_run(args.campaign_id))
    return 0


async def cmd_campaign_start(args) -> int:
    async with _database():
        _emit(await admin_actions.launch_campaign(args.campaign_id))
    return 0


async def cmd_campaign_pause(args) -> int:
    async with _database():
        await campaigns.pause_campaign(args.campaign_id)
    _emit({"status": campaigns.CAMPAIGN_PAUSED})
    return 0


async def cmd_campaign_cancel(args) -> int:
    async with _database():
        cancelled = await campaigns.cancel_campaign(args.campaign_id)
    _emit({"status": campaigns.CAMPAIGN_CANCELLED, "cancelled_recipients": cancelled})
    return 0


async def cmd_campaign_report(args) -> int:
    async with _database():
        campaign = await campaigns.get_campaign(args.campaign_id)
        if campaign is None:
            raise ValueError("Campaign not found")
        report = await reporting.campaign_report(campaign["_id"])
    _emit({**report, "status": campaign["status"]})
    return 0


def cmd_worker(args) -> int:
    """Run the campaign worker in this process (blocks until stopped)."""
    from app.workers import campaign_worker

    campaign_worker.main()
    return 0


# Parser ----------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli", description="WhatsApp outbound operator tools"
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="command")

    preflight = commands.add_parser("preflight", help="check the Meta account (read-only)")
    preflight.add_argument("--json", action="store_true", help="print JSON")
    preflight.set_defaults(func=cmd_preflight)

    tpl = commands.add_parser("templates", help="manage message templates")
    tpl_cmds = tpl.add_subparsers(dest="action", required=True, metavar="action")
    tpl_cmds.add_parser("sync", help="pull templates from Meta").set_defaults(
        func=cmd_templates_sync
    )
    tpl_cmds.add_parser("list", help="list stored templates").set_defaults(
        func=cmd_templates_list
    )
    create = tpl_cmds.add_parser("create", help="submit a template spec (JSON file)")
    create.add_argument("--file", required=True)
    create.set_defaults(func=cmd_templates_create)
    upload = tpl_cmds.add_parser(
        "upload-header", help="upload a header image and print its handle"
    )
    upload.add_argument("--file", required=True)
    upload.set_defaults(func=cmd_templates_upload_header)

    send = commands.add_parser(
        "send-test",
        help="send one template to an allowlisted number (needs OUTBOUND_ENABLED=true)",
    )
    send.add_argument("--to", required=True)
    send.add_argument("--template", required=True)
    send.add_argument("--language", default=settings.DEFAULT_TEMPLATE_LANGUAGE)
    send.add_argument(
        "--param", action="append", default=[], help="body variable, repeat in order"
    )
    send.set_defaults(func=cmd_send_test)

    con = commands.add_parser("contacts", help="manage contacts")
    con_cmds = con.add_subparsers(dest="action", required=True, metavar="action")
    imp = con_cmds.add_parser("import", help="import a CSV with opt-in evidence")
    imp.add_argument("--file", required=True)
    imp.set_defaults(func=cmd_contacts_import)

    camp = commands.add_parser("campaign", help="manage campaigns")
    camp_cmds = camp.add_subparsers(dest="action", required=True, metavar="action")
    camp_create = camp_cmds.add_parser("create", help="create a draft (JSON file)")
    camp_create.add_argument("--file", required=True)
    camp_create.set_defaults(func=cmd_campaign_create)
    for name, func, text in (
        ("dry-run", cmd_campaign_dry_run, "evaluate without sending"),
        ("start", cmd_campaign_start, "queue the audience and start or resume"),
        ("pause", cmd_campaign_pause, "stop claiming recipients"),
        ("cancel", cmd_campaign_cancel, "cancel unsent recipients"),
        ("report", cmd_campaign_report, "counts, failures, cost, replies"),
    ):
        sub = camp_cmds.add_parser(name, help=text)
        sub.add_argument("campaign_id")
        sub.set_defaults(func=func)

    commands.add_parser("worker", help="run the campaign worker").set_defaults(
        func=cmd_worker
    )
    return parser


def _log_to_stderr() -> None:
    for handler in logger.handlers:
        if isinstance(handler, logging.StreamHandler):
            handler.acquire()
            try:
                handler.stream = sys.stderr
            finally:
                handler.release()


def main(argv: Optional[List[str]] = None) -> int:
    """Run one command and return the process exit code."""
    _log_to_stderr()
    args = build_parser().parse_args(argv)
    try:
        outcome = args.func(args)
        if asyncio.iscoroutine(outcome):
            outcome = asyncio.run(outcome)
        return int(outcome or 0)
    except admin_actions.SendRefused as exc:
        print(f"refused: {exc}", file=sys.stderr)
    except WhatsAppAPIError as exc:
        message = str(exc.error.get("message") or "")[:300]
        print(
            f"error: Meta rejected the request (http={exc.status} code={exc.code}): {message}",
            file=sys.stderr,
        )
    except (TemplateValidationError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        print(f"error: request to Meta failed ({type(exc).__name__})", file=sys.stderr)
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
    except Exception as exc:
        print(f"error: {type(exc).__name__}", file=sys.stderr)
        logger.error("CLI command failed: %s", type(exc).__name__)
    return 1


if __name__ == "__main__":
    sys.exit(main())

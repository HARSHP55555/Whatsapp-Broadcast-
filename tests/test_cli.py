"""CLI tests: ``python -m app.cli`` runs in a subprocess against fake_meta."""
import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

from app.services import preflight

ROOT = Path(__file__).resolve().parent.parent
TOKEN = "cli-test-token"
ALLOWED = "+919876543210"


def cli_env(tmp_path, fake_meta=None, **overrides):
    """Environment for the subprocess: no inherited WHATSAPP_* values, no .env."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(
            ("WHATSAPP_", "WEBHOOK_", "OUTBOUND_", "TEST_SEND_", "ADMIN_", "MONGO")
        )
    }
    env["PYTHONPATH"] = str(ROOT)
    env["PYTHONIOENCODING"] = "utf-8"
    if fake_meta is not None:
        env.update(
            WHATSAPP_API_TOKEN=TOKEN,
            WHATSAPP_PHONE_NUMBER_ID=fake_meta.phone_number_id,
            WHATSAPP_BUSINESS_ACCOUNT_ID=fake_meta.waba_id,
            WHATSAPP_APP_ID=fake_meta.app_id,
            WHATSAPP_APP_SECRET="cli-test-secret",
            WEBHOOK_VERIFY_TOKEN="cli-verify",
            WHATSAPP_API_BASE_URL=overrides.pop("base_url"),
        )
    env.update(overrides)
    return env


async def run_cli(tmp_path, env, *args):
    """Run the CLI without blocking the loop that serves fake_meta."""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "app.cli",
        *args,
        cwd=str(tmp_path),  # no .env here
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await asyncio.wait_for(process.communicate(), timeout=60)
    return process.returncode, out.decode("utf-8"), err.decode("utf-8")


@pytest.fixture
def green_meta(fake_meta):
    async def subscribed(request):
        return 200, {
            "data": [
                {
                    "whatsapp_business_api_data": {"id": fake_meta.app_id, "name": "App"},
                    "subscribed_fields": list(preflight.REQUIRED_WEBHOOK_FIELDS),
                }
            ]
        }

    fake_meta.set_handler("subscribed_apps_get", subscribed)
    fake_meta.expected_token = TOKEN
    return fake_meta


@pytest.fixture
def base_url(fake_meta):
    from app.config import settings

    return settings.WHATSAPP_API_BASE_URL


# preflight -------------------------------------------------------------
@pytest.mark.asyncio
async def test_preflight_green_exits_zero(green_meta, base_url, tmp_path):
    env = cli_env(tmp_path, green_meta, base_url=base_url)
    code, out, err = await run_cli(tmp_path, env, "preflight")
    assert code == 0, out + err
    assert "PASS  token valid" in out
    assert "exit code 0" in out
    assert TOKEN not in out + err


@pytest.mark.asyncio
async def test_preflight_json(green_meta, base_url, tmp_path):
    env = cli_env(tmp_path, green_meta, base_url=base_url)
    code, out, err = await run_cli(tmp_path, env, "preflight", "--json")
    assert code == 0, out + err
    report = json.loads(out)  # stdout is only JSON, logs go to stderr
    assert report["exit_code"] == 0
    assert {c["name"] for c in report["checks"]} >= {"token valid", "templates"}


@pytest.mark.asyncio
async def test_preflight_broken_token_exits_non_zero(green_meta, base_url, tmp_path):
    env = cli_env(tmp_path, green_meta, base_url=base_url)
    env["WHATSAPP_API_TOKEN"] = "revoked-token"
    code, out, err = await run_cli(tmp_path, env, "preflight")
    assert code == 1, out + err
    assert "FAIL  token valid" in out
    assert "revoked-token" not in out + err


@pytest.mark.asyncio
async def test_preflight_runs_with_no_credentials(fake_meta, tmp_path):
    env = cli_env(tmp_path)
    code, out, err = await run_cli(tmp_path, env, "preflight")
    assert code == 1, out + err
    assert "FAIL  env WHATSAPP_API_TOKEN: not set" in out
    assert "Traceback" not in err
    assert fake_meta.requests == []


# send-test -------------------------------------------------------------
def send_args(to=ALLOWED):
    return (
        "send-test", "--to", to, "--template", "order_update",
        "--language", "en_US", "--param", "Asha", "--param", "A-100",
    )


@pytest.mark.asyncio
async def test_send_test_against_fake_meta(green_meta, base_url, tmp_path):
    env = cli_env(
        tmp_path, green_meta, base_url=base_url,
        OUTBOUND_ENABLED="true", TEST_SEND_ALLOWLIST=f"{ALLOWED},+14155550123",
    )
    code, out, err = await run_cli(tmp_path, env, *send_args("+91 98765 43210"))
    assert code == 0, out + err
    result = json.loads(out)
    assert result["wamid"].startswith("wamid.")
    assert "9876543210" not in out
    sent = green_meta.sent_messages
    assert len(sent) == 1
    assert sent[0]["to"] == "919876543210"
    assert sent[0]["type"] == "template"
    assert sent[0]["template"]["name"] == "order_update"
    assert sent[0]["template"]["language"] == {"code": "en_US"}
    assert sent[0]["template"]["components"] == [
        {
            "type": "body",
            "parameters": [
                {"type": "text", "text": "Asha"},
                {"type": "text", "text": "A-100"},
            ],
        }
    ]


@pytest.mark.asyncio
async def test_send_test_refuses_number_outside_allowlist(green_meta, base_url, tmp_path):
    env = cli_env(
        tmp_path, green_meta, base_url=base_url,
        OUTBOUND_ENABLED="true", TEST_SEND_ALLOWLIST=ALLOWED,
    )
    code, out, err = await run_cli(tmp_path, env, *send_args("+919999999999"))
    assert code == 1
    assert "refused" in err and "TEST_SEND_ALLOWLIST" in err
    assert green_meta.requests == []


@pytest.mark.asyncio
async def test_send_test_refuses_when_kill_switch_is_off(green_meta, base_url, tmp_path):
    env = cli_env(
        tmp_path, green_meta, base_url=base_url, TEST_SEND_ALLOWLIST=ALLOWED
    )
    code, out, err = await run_cli(tmp_path, env, *send_args())
    assert code == 1
    assert "OUTBOUND_ENABLED is false" in err
    assert green_meta.requests == []


@pytest.mark.asyncio
async def test_send_test_refuses_with_empty_allowlist(green_meta, base_url, tmp_path):
    env = cli_env(
        tmp_path, green_meta, base_url=base_url, OUTBOUND_ENABLED="true"
    )
    code, out, err = await run_cli(tmp_path, env, *send_args())
    assert code == 1
    assert green_meta.requests == []


@pytest.mark.asyncio
async def test_send_test_reports_a_meta_error(green_meta, base_url, tmp_path):
    green_meta.queue_response(
        "messages", 400, green_meta.error_body(132001, "Template does not exist")
    )
    env = cli_env(
        tmp_path, green_meta, base_url=base_url,
        OUTBOUND_ENABLED="true", TEST_SEND_ALLOWLIST=ALLOWED,
    )
    code, out, err = await run_cli(tmp_path, env, *send_args())
    assert code == 1
    assert "code=132001" in err
    assert "Traceback" not in err


# parser ----------------------------------------------------------------
@pytest.mark.asyncio
async def test_unknown_command_is_a_usage_error(fake_meta, tmp_path):
    code, out, err = await run_cli(tmp_path, cli_env(tmp_path), "nope")
    assert code == 2
    assert "usage" in err.lower()


# database commands, in process ----------------------------------------
@pytest.fixture
def restore_log_streams():
    """main() points the log handlers at stderr; undo that for later tests."""
    from app.utils.logger import logger

    saved = [(h, h.stream) for h in logger.handlers if hasattr(h, "stream")]
    yield
    for handler, stream in saved:
        handler.stream = stream

CSV = (
    "phone,name,opt_in_source,opt_in_consent_text,opt_in_timestamp,categories\n"
    "+919876543210,Asha,web_form,I agree to order updates,2025-01-05T10:00:00Z,utility\n"
    "+919876543211,Ravi,,,,\n"
)


def test_contacts_import_and_campaign_flow_in_process(
    tmp_path, capsys, restore_log_streams
):
    from app import cli

    csv_file = tmp_path / "contacts.csv"
    csv_file.write_text(CSV, encoding="utf-8")
    assert cli.main(["contacts", "import", "--file", str(csv_file)]) == 0
    imported = json.loads(capsys.readouterr().out)
    assert imported["accepted"] == 1
    assert [r["row"] for r in imported["rejected"]] == [3]

    spec = tmp_path / "campaign.json"
    spec.write_text(
        json.dumps({"name": "May update", "template_name": "order_update"}),
        encoding="utf-8",
    )
    assert cli.main(["campaign", "create", "--file", str(spec)]) == 0
    created = json.loads(capsys.readouterr().out)
    assert created["status"] == "draft"
    campaign_id = created["campaign_id"]

    # Dry run: the template is not stored, so the contact is reported as skipped.
    assert cli.main(["campaign", "dry-run", campaign_id]) == 0
    dry = json.loads(capsys.readouterr().out)
    assert dry["total"] == 1 and dry["eligible"] == 0
    assert dry["skipped"] == {"template_missing": 1}

    assert cli.main(["campaign", "start", campaign_id]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "running"
    assert cli.main(["campaign", "pause", campaign_id]) == 0
    assert json.loads(capsys.readouterr().out) == {"status": "paused"}
    assert cli.main(["campaign", "report", campaign_id]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "paused"
    assert cli.main(["campaign", "cancel", campaign_id]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "cancelled"


def test_missing_files_and_unknown_campaign_are_clean_errors(
    tmp_path, capsys, restore_log_streams
):
    from app import cli

    assert cli.main(["contacts", "import", "--file", str(tmp_path / "nope.csv")]) == 1
    assert "error:" in capsys.readouterr().err
    assert cli.main(["templates", "create", "--file", str(tmp_path / "nope.json")]) == 1
    assert "error:" in capsys.readouterr().err
    assert cli.main(["campaign", "report", "64b7f0c2a1b2c3d4e5f60718"]) == 1
    assert "not found" in capsys.readouterr().err

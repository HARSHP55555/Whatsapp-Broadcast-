"""Every setting the code reads is documented in .env.example and the README."""
import re
from pathlib import Path

from app.config import Settings

ROOT = Path(__file__).resolve().parent.parent


def test_every_setting_is_in_env_example():
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    listed = set(re.findall(r"^([A-Z][A-Z0-9_]*)=", text, re.MULTILINE))
    assert sorted(set(Settings.model_fields) - listed) == []
    assert sorted(listed - set(Settings.model_fields)) == []


def test_every_setting_is_in_the_readme():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    missing = [
        name for name in Settings.model_fields if f"`{name}`" not in readme
    ]
    assert missing == []


def test_every_setting_reaches_the_containers():
    """The image holds no .env, so compose must pass every setting the code reads."""
    compose = (ROOT / "deployment" / "docker-compose.yml").read_text(encoding="utf-8")
    passed = set(re.findall(r"^\s+([A-Z][A-Z0-9_]*):", compose, re.MULTILINE))
    # APP_HOST/APP_PORT: uvicorn is started by the Dockerfile CMD.
    # MONGO_ROOT_*: only the mongodb service reads them (inside MONGODB_URL for the app).
    not_for_app = {"APP_HOST", "APP_PORT", "MONGO_ROOT_USERNAME", "MONGO_ROOT_PASSWORD"}
    assert sorted(set(Settings.model_fields) - passed - not_for_app) == []


def test_env_example_holds_no_secret_values():
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    for name in (
        "WHATSAPP_API_TOKEN",
        "WHATSAPP_APP_SECRET",
        "ADMIN_API_KEY",
        "MONGO_ROOT_PASSWORD",
        "WEBHOOK_VERIFY_TOKEN",
    ):
        assert re.search(rf"^{name}=$", text, re.MULTILINE), name

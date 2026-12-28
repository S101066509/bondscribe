"""Create private local settings once, preserving existing organization settings."""

import secrets
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
private = ROOT / ".dev"
private.mkdir(exist_ok=True)
config = private / ".env"
access = private / "access.txt"
if config.exists():
    print("保留既有 .dev/.env；請依設定範本補充必要欄位。")
    values = {}
    for line in config.read_text().splitlines():
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key] = value
else:
    text = (ROOT / ".env.example").read_text()
    values = {
        k: secrets.token_urlsafe(32)
        for k in [
            "POSTGRES_PASSWORD",
            "POC_VIEWER_TOKEN",
            "POC_REVIEWER_TOKEN",
            "POC_ADMIN_TOKEN",
            "POC_USER_PASSWORD",
            "POC_ADMIN_PASSWORD",
        ]
    }
    values["DATABASE_URL"] = (
        "postgresql+psycopg://bond_poc:"
        + quote(values["POSTGRES_PASSWORD"], safe="")
        + "@127.0.0.1:15473/bond_poc"
    )
    lines = []
    for line in text.splitlines():
        key = line.split("=", 1)[0]
        lines.append(key + "=" + values[key] if key in values else line)
    config.write_text("\n".join(lines) + "\n")
    config.chmod(0o600)
if access.exists():
    current = access.read_text()
    updated = current.replace(
        "後台 http://127.0.0.1:3001", "後台 http://127.0.0.1:3000/admin"
    )
    if updated != current:
        access.write_text(updated)
        access.chmod(0o600)
elif values.get("POC_USER_PASSWORD") and values.get("POC_ADMIN_PASSWORD"):
    access.write_text(
        "前台 http://127.0.0.1:3000\n帳號 user\n密碼 "
        + values["POC_USER_PASSWORD"]
        + "\n\n後台 http://127.0.0.1:3000/admin\n帳號 admin\n密碼 "
        + values["POC_ADMIN_PASSWORD"]
        + "\n"
    )
    access.chmod(0o600)
    print("本機登入資料保存在 .dev/access.txt。")
for folder in [
    "data",
    "postgres",
    "models/huggingface",
    "models/ollama",
    "cache/pip",
    "cache/pycache",
    "tmp",
    "logs",
    "reports",
    "exports",
    "build",
]:
    (private / folder).mkdir(parents=True, exist_ok=True)

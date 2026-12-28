"""One website serves public research and the authenticated /admin workspace."""

import os
from pathlib import Path


def service_commands(settings, node, python, project_root, web):
    root = Path(project_root)
    target = f"http://127.0.0.1:{settings.api_port}"
    api_host = os.environ.get("BOND_API_HOST", "127.0.0.1")
    env = {
        "PYTHONPATH": str(root / "src"),
        "PYTHONUNBUFFERED": "1",
        "BOND_WEB_DIR": str(web),
        "BOND_PROJECT_ROOT": str(root),
        "BOND_API_URL": target,
    }
    commands = [
        (
            "api",
            [
                python,
                "-m",
                "uvicorn",
                "bond_agent.api:app",
                "--no-proxy-headers",
                "--host",
                api_host,
                "--port",
                str(settings.api_port),
            ],
            {},
        ),
        ("worker", [python, "-m", "bond_agent.cli", "worker"], {}),
        (
            "site-web",
            [node, str(root / "frontend/server.mjs")],
            {"BOND_SURFACE": "unified", "BOND_WEB_PORT": str(settings.web_port)},
        ),
    ]
    return commands, env

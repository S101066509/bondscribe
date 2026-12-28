"""Initial DB command. Further CLI commands are added in their owning steps."""

import json

import typer

from bond_agent.db import initialize_database

app = typer.Typer(no_args_is_help=True)


@app.callback()
def main():
    """BondScribe POC commands."""


@app.command("init-db")
def init_db():
    """Apply application migrations and initialize official checkpoint tables."""
    typer.echo(json.dumps(initialize_database(), ensure_ascii=False))


@app.command("seed-demo")
def seed_demo():
    from bond_agent.db import make_engine
    from bond_agent.runtime import Runtime
    from bond_agent.settings import Settings

    settings = Settings()
    engine = make_engine(settings)
    try:
        typer.echo(
            json.dumps(Runtime(engine, settings).sync_demo(), ensure_ascii=False)
        )
    finally:
        engine.dispose()


@app.command("worker")
def worker():
    import signal

    from bond_agent.db import make_engine
    from bond_agent.platform.worker import loop
    from bond_agent.runtime import Runtime
    from bond_agent.settings import Settings

    def _handle_sigterm(_signum, _frame):
        raise KeyboardInterrupt

    previous_sigterm = signal.signal(signal.SIGTERM, _handle_sigterm)
    settings = Settings()
    engine = make_engine(settings)
    try:
        loop(Runtime(engine, settings))
    except KeyboardInterrupt:
        pass
    finally:
        signal.signal(signal.SIGTERM, previous_sigterm)
        engine.dispose()


@app.command("run")
def run():
    """Run the API, one worker and the two loopback web services."""
    import os
    import shutil
    import signal
    import socket
    import subprocess
    import sys
    import time

    from bond_agent.auth import AuthService
    from bond_agent.db import make_engine
    from bond_agent.ingestion.config import ensure_sources
    from bond_agent.master_data.service import MasterData
    from bond_agent.settings import PROJECT_ROOT, Settings

    settings = Settings()
    if not settings.poc_admin_password.get_secret_value():
        raise typer.BadParameter("請先設定初始管理者密碼。")
    for port in [settings.api_port, settings.web_port]:
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind(("127.0.0.1", port))
            except OSError as e:
                raise typer.BadParameter(
                    f"本機 port {port} 已被使用，請先停止衝突服務。"
                ) from e
    node = shutil.which("node")
    if not node:
        raise typer.BadParameter("請安裝 Node.js 或啟用本專案開發環境。")
    web = PROJECT_ROOT / ".dev/build/web"
    if not web.is_dir():
        web = PROJECT_ROOT / "web"
    if not (web / "index.html").is_file():
        raise typer.BadParameter("請先建置前端或使用含 web 成品的交付包。")
    initialize_database(settings)
    engine = make_engine(settings)
    AuthService(engine, settings).ensure_accounts()
    ensure_sources(engine, settings.data_mode)
    if settings.data_mode == "demo" and not MasterData(engine, settings).list_bonds():
        seed_demo()
    engine.dispose()
    logs = settings.resolved_data_dir.parent / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    from bond_agent.platform.launch import service_commands

    commands, service_env = service_commands(
        settings, node, sys.executable, PROJECT_ROOT, web
    )
    env = {**os.environ, **service_env}
    def _handle_sigterm(_signum, _frame):
        raise KeyboardInterrupt

    previous_sigterm = signal.signal(signal.SIGTERM, _handle_sigterm)
    children = []
    handles = []
    unexpected_exit = False
    try:
        for name, cmd, extra in commands:
            handle = (logs / (name + ".log")).open("a")
            handles.append(handle)
            children.append(
                (
                    name,
                    subprocess.Popen(
                        cmd,
                        cwd=PROJECT_ROOT,
                        env={**env, **extra},
                        stdout=handle,
                        stderr=subprocess.STDOUT,
                    ),
                )
            )
        typer.echo(
            f"BondScribe 1.0：網站 http://127.0.0.1:{settings.web_port} ／管理 http://127.0.0.1:{settings.web_port}/admin ／API http://127.0.0.1:{settings.api_port}"
        )
        typer.echo("帳號密碼由本機設定或管理者提供；Ctrl+C 停止本次啟動的服務。")
        while all(p.poll() is None for _, p in children):
            time.sleep(0.5)
        stopped = [(name, p.poll()) for name, p in children if p.poll() is not None]
        typer.echo(
            "有服務停止（"
            + ", ".join(f"{name}={code}" for name, code in stopped)
            + "），請檢查應用日誌。"
        )
        unexpected_exit = True
    except KeyboardInterrupt:
        pass
    finally:
        signal.signal(signal.SIGTERM, previous_sigterm)
        for _, p in children:
            if p.poll() is None:
                p.terminate()
        for _, p in children:
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
        for f in handles:
            f.close()
    if unexpected_exit:
        raise typer.Exit(1)


@app.command("import-master")
def import_master(path: str):
    """Import organization-supplied normalized master JSON in live mode only."""
    from pathlib import Path

    from bond_agent.db import make_engine
    from bond_agent.master_data.service import MasterData
    from bond_agent.settings import Settings

    settings = Settings()
    if settings.data_mode != "live":
        raise typer.BadParameter("組織資料只可在 live 資料集匯入。")
    data = Path(path).read_bytes()
    engine = make_engine(settings)
    try:
        svc = MasterData(engine, settings)
        imported = svc.import_json(data)
        typer.echo(f"Imported {len(imported)} record(s).")
    finally:
        engine.dispose()


if __name__ == "__main__":
    app()

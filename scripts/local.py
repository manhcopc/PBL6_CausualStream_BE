"""Foreground service commands shared by Windows, macOS and Linux."""

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("run", "check", "migrate", "create-user"))
    parser.add_argument("--env-file", default=".env.local-deploy")
    parser.add_argument("--email")
    args = parser.parse_args()
    os.chdir(ROOT)
    from dotenv import load_dotenv

    env_file = ROOT / args.env_file
    if not env_file.is_file():
        parser.error(f"Configuration file is missing: {env_file}")
    load_dotenv(env_file, override=True)
    if args.command == "migrate":
        from alembic.config import Config

        from alembic import command

        command.upgrade(Config(str(ROOT / "alembic.ini")), "head")
        return
    if args.command == "create-user":
        if not args.email:
            parser.error("--email is required")
        from scripts.create_local_user import main as create_user

        sys.argv = [sys.argv[0], "--email", args.email]
        create_user()
        return
    from app.core.config import get_settings

    settings = get_settings()
    if args.command == "check":
        import shutil

        from sqlalchemy import inspect, text

        from app import models  # noqa: F401
        from app.database.session import Base, engine

        tools = {name: shutil.which(name) for name in ("ffmpeg", "ffprobe", "cwebp")}
        for name, path in tools.items():
            print(name, path or "MISSING")
        with engine.connect() as db:
            revision = db.execute(text("SELECT version_num FROM alembic_version")).scalar()
            print("Database connected; migration:", revision)
        missing = set(Base.metadata.tables) - set(inspect(engine).get_table_names())
        if missing or not all(tools.values()):
            raise SystemExit(f"Prerequisites missing; tables: {sorted(missing)}")
        print("Backend prerequisites ready.")
        return
    import uvicorn

    uvicorn.run("app.main:app", host=settings.backend_host, port=settings.backend_port, workers=1)


if __name__ == "__main__":
    main()

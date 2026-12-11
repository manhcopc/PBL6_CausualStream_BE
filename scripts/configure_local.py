"""Provision a fresh local PostgreSQL database over TCP on Windows or macOS."""

import argparse
import os
import secrets
from getpass import getpass
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=5432)
    parser.add_argument("--admin", default="postgres")
    parser.add_argument("--database", default="causalstream_local")
    parser.add_argument("--role", default="causalstream_app")
    parser.add_argument("--frontend-url", default="http://127.0.0.1:5173")
    args = parser.parse_args()
    env_file = ROOT / ".env.local-deploy"
    if env_file.exists():
        parser.error(
            "Existing .env.local-deploy found. Keep its database settings or use a fresh clone."
        )
    from urllib.parse import urlsplit

    frontend = args.frontend_url.rstrip("/")
    parsed = urlsplit(frontend)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.path:
        parser.error("--frontend-url must be an HTTP(S) origin without a path")
    import psycopg
    from psycopg import sql

    admin_password = getpass("PostgreSQL administrator password (empty for trusted local auth): ")
    password = secrets.token_urlsafe(36)
    with psycopg.connect(
        host=args.host,
        port=args.port,
        user=args.admin,
        password=admin_password,
        dbname="postgres",
        autocommit=True,
    ) as db:
        if db.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (args.role,)).fetchone():
            parser.error(
                "Role already exists. Use the existing credentials or choose another --role."
            )
        if db.execute("SELECT 1 FROM pg_database WHERE datname=%s", (args.database,)).fetchone():
            parser.error("Database already exists. Choose another --database.")
        db.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {} NOSUPERUSER NOCREATEDB NOCREATEROLE").format(
                sql.Identifier(args.role), sql.Literal(password)
            )
        )
        try:
            db.execute(
                sql.SQL("CREATE DATABASE {} OWNER {} ENCODING 'UTF8' TEMPLATE template0").format(
                    sql.Identifier(args.database), sql.Identifier(args.role)
                )
            )
        except Exception:
            db.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(args.role)))
            raise
    url = (
        f"postgresql+psycopg://{quote(args.role, safe='')}:{quote(password, safe='')}"
        f"@{args.host}:{args.port}/{quote(args.database, safe='')}"
    )
    content = "\n".join(
        [
            "AUTH_MODE=local",
            f"DATABASE_URL={url}",
            "AI_SERVICE_URL=http://127.0.0.1:8001",
            "BACKEND_HOST=127.0.0.1",
            "BACKEND_PORT=8000",
            f"PUBLIC_FRONTEND_URL={frontend}",
            f"CORS_ALLOWED_ORIGINS={','.join(dict.fromkeys([frontend, 'http://127.0.0.1:5173']))}",
            "VIDEO_STORAGE_DIR=./video-data",
            "",
        ]
    )
    fd = os.open(env_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(content)
    print("Database and private .env.local-deploy created. No passwords were displayed.")
    print(
        "On Windows keep this file in your private user directory with restricted NTFS permissions."
    )


if __name__ == "__main__":
    main()

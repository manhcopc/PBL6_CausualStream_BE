"""Create a separate local PostgreSQL database and a private Backend env file.

Requires a fresh Homebrew PostgreSQL cluster with local peer authentication.
Run once from the Backend root; never overwrites an existing role, database or env.
"""

import getpass
import os
import secrets
from pathlib import Path
from urllib.parse import quote

import psycopg
from psycopg import sql

ROLE = "causalstream_app"
DATABASE = "causalstream_local"
ENV_FILE = Path(".env.local-deploy")


def main() -> None:
    if ENV_FILE.exists():
        raise SystemExit(f"{ENV_FILE} already exists; refusing to overwrite credentials")
    with psycopg.connect(dbname="postgres", user=getpass.getuser(), host="/tmp", autocommit=True) as db:
        if db.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (ROLE,)).fetchone():
            raise SystemExit(f"Role {ROLE} already exists; refusing to change it")
        if db.execute("SELECT 1 FROM pg_database WHERE datname = %s", (DATABASE,)).fetchone():
            raise SystemExit(f"Database {DATABASE} already exists; refusing to change it")
        password = secrets.token_urlsafe(36)
        db.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {} NOSUPERUSER NOCREATEDB NOCREATEROLE").format(
            sql.Identifier(ROLE), sql.Literal(password)))
        db.execute(sql.SQL("CREATE DATABASE {} OWNER {}").format(sql.Identifier(DATABASE), sql.Identifier(ROLE)))
    database_url = f"postgresql+psycopg://{ROLE}:{quote(password)}@127.0.0.1:5432/{DATABASE}"
    content = "\n".join([
        "# Private local deployment settings; never commit or share this file.",
        "AUTH_MODE=local",
        f"DATABASE_URL={database_url}",
        "AI_SERVICE_URL=http://127.0.0.1:8001",
        "BACKEND_HOST=127.0.0.1",
        "BACKEND_PORT=8000",
        "PUBLIC_FRONTEND_URL=https://happybeans.cloud",
        "CORS_ALLOWED_ORIGINS=https://happybeans.cloud,http://127.0.0.1:5173",
        "",
    ])
    descriptor = os.open(ENV_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as target:
        target.write(content)
    print(f"Created {DATABASE} and private {ENV_FILE}; SMTP is intentionally unset.")


if __name__ == "__main__":
    main()

"""Store a Resend SMTP key in the ignored local deployment environment file."""

import os
import shlex
import tempfile
from getpass import getpass
from pathlib import Path

ENV_FILE = Path(__file__).resolve().parents[1] / ".env.local-deploy"
SMTP_VALUES = {
    "SMTP_HOST": "smtp.resend.com",
    "SMTP_PORT": "587",
    "SMTP_USERNAME": "resend",
    "SMTP_FROM_EMAIL": "CausalStream <noreply@mail.happybeans.cloud>",
}


def main() -> None:
    if not ENV_FILE.is_file() or ENV_FILE.is_symlink():
        raise SystemExit("Local deployment environment file is missing or is a symlink.")
    key = getpass("Resend API key (input hidden): ").strip()
    if not key:
        raise SystemExit("No key entered; configuration was not changed.")
    values = {**SMTP_VALUES, "SMTP_PASSWORD": key}
    lines = [line for line in ENV_FILE.read_text().splitlines()
             if line.split("=", 1)[0] not in values]
    lines.extend(f"{name}={shlex.quote(value)}" for name, value in values.items())
    content = "\n".join(lines) + "\n"
    fd, temp_path = tempfile.mkstemp(prefix=".env.local-deploy.", dir=ENV_FILE.parent)
    try:
        with os.fdopen(fd, "w") as temp_file:
            temp_file.write(content)
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, ENV_FILE)
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)
    print("Resend SMTP saved to .env.local-deploy. The key was not displayed.")


if __name__ == "__main__":
    main()

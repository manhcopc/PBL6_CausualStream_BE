"""Create per-user launchd services for native AI and Backend processes on macOS.

The services run only on 127.0.0.1. PostgreSQL is managed separately by Homebrew.
"""

import plistlib
import shutil
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
AI_ROOT = BACKEND_ROOT.parent / "ai"
AGENTS_DIR = Path.home() / "Library" / "LaunchAgents"
LOG_DIR = Path.home() / "Library" / "Logs" / "CausalStream"


def service(label: str, program: list[str], workdir: Path) -> Path:
    AGENTS_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    target = AGENTS_DIR / f"{label}.plist"
    if target.exists():
        raise SystemExit(f"{target} already exists; refusing to overwrite")
    payload = {
        "Label": label,
        "ProgramArguments": program,
        "WorkingDirectory": str(workdir),
        "RunAtLoad": True,
        "KeepAlive": True,
        "EnvironmentVariables": {"PYTHONUNBUFFERED": "1"},
        "StandardOutPath": str(LOG_DIR / f"{label}.log"),
        "StandardErrorPath": str(LOG_DIR / f"{label}.error.log"),
    }
    target.write_bytes(plistlib.dumps(payload))
    target.chmod(0o600)
    return target


def main() -> None:
    ai_python = AI_ROOT / ".venv-mps" / "bin" / "python"
    backend_script = BACKEND_ROOT / "scripts" / "run-local-backend.sh"
    for required in (ai_python, backend_script, BACKEND_ROOT / ".env.local-deploy"):
        if not required.exists():
            raise SystemExit(f"Required local file is missing: {required}")
    ai = service("cloud.causalstream.ai", [str(ai_python), "-m", "uvicorn", "app.main:app",
                                            "--host", "127.0.0.1", "--port", "8001", "--workers", "1"], AI_ROOT)
    backend = service("cloud.causalstream.backend", ["/bin/sh", str(backend_script)], BACKEND_ROOT)
    print(f"Created {ai} and {backend}; load them with launchctl bootstrap gui/$(id -u) <plist>.")


def install_tunnel() -> None:
    token_file = BACKEND_ROOT / ".env.local-tunnel"
    cloudflared = shutil.which("cloudflared")
    if not token_file.is_file() or not cloudflared:
        raise SystemExit("A local tunnel token file and cloudflared installation are required")
    if token_file.stat().st_mode & 0o077:
        raise SystemExit("Tunnel token file must be readable only by its owner (chmod 600)")
    tunnel = service(
        "cloud.causalstream.tunnel",
        [cloudflared, "tunnel", "run", "--token-file", str(token_file)],
        BACKEND_ROOT,
    )
    print(f"Created {tunnel}; load it with launchctl bootstrap gui/$(id -u) <plist>.")


if __name__ == "__main__":
    import sys

    if sys.argv[1:] == ["--tunnel"]:
        install_tunnel()
    elif len(sys.argv) == 1:
        main()
    else:
        raise SystemExit("Usage: install_local_services.py [--tunnel]")

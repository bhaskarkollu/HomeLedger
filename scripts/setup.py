#!/usr/bin/env python3
"""HomeLedger setup: one command from a fresh clone to a running, seeded app.

    python3 scripts/setup.py               # dev: build, start, migrate, seed admin + test
    python3 scripts/setup.py --prod        # home server: no DB ports, no test user
    python3 scripts/setup.py --reset-demo  # wipe and re-create the test user's demo data
    python3 scripts/setup.py --status      # show containers and health
    python3 scripts/setup.py --down        # stop (keeps data)

Needs Docker (Desktop or Engine) with Compose v2. Uses only the Python standard library.
"""

import argparse
import json
import secrets
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV = ROOT / ".env"
ENV_EXAMPLE = ROOT / ".env.example"
KEYS = ROOT / "secrets" / "retailer_keys.json"


def say(msg: str) -> None:
    print(f"\033[36m›\033[0m {msg}", flush=True)


def fail(msg: str) -> None:
    print(f"\033[31m✗ {msg}\033[0m", file=sys.stderr)
    sys.exit(1)


def compose(prod: bool) -> list[str]:
    base = ["docker", "compose"]
    return base + ["-f", "docker-compose.yml"] if prod else base


def run(cmd: list[str], check: bool = True) -> int:
    say(" ".join(cmd))
    result = subprocess.run(cmd, cwd=ROOT)  # noqa: S603 - fixed command list
    if check and result.returncode != 0:
        fail(f"command failed ({result.returncode}): {' '.join(cmd)}")
    return result.returncode


def check_docker() -> None:
    if not shutil.which("docker"):
        fail("Docker is not installed. Install Docker Desktop: https://docs.docker.com/get-docker/")
    if subprocess.run(["docker", "info"], capture_output=True).returncode != 0:  # noqa: S607
        fail("Docker is installed but not running. Start Docker Desktop and try again.")
    if subprocess.run(["docker", "compose", "version"], capture_output=True).returncode != 0:  # noqa: S607
        fail("Docker Compose v2 is required (the `docker compose` command).")


def read_env() -> dict[str, str]:
    values: dict[str, str] = {}
    if ENV.exists():
        for line in ENV.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                values[k.strip()] = v.strip()
    return values


def set_env(updates: dict[str, str]) -> None:
    lines = ENV.read_text().splitlines()
    seen = set()
    for i, line in enumerate(lines):
        key = line.split("=", 1)[0].strip()
        if key in updates and not line.lstrip().startswith("#"):
            lines[i] = f"{key}={updates[key]}"
            seen.add(key)
    lines += [f"{k}={v}" for k, v in updates.items() if k not in seen]
    ENV.write_text("\n".join(lines) + "\n")


def ensure_files(prod: bool) -> None:
    if not ENV.exists():
        ENV.write_text(ENV_EXAMPLE.read_text())
        set_env({"SECRET_KEY": secrets.token_urlsafe(48)})
        say("created .env with a random SECRET_KEY")
    elif read_env().get("SECRET_KEY", "change-me") in ("", "change-me"):
        set_env({"SECRET_KEY": secrets.token_urlsafe(48)})
        say("generated SECRET_KEY in .env")
    if prod:
        set_env({"ENVIRONMENT": "prod", "SEED_TEST_USER": "false", "SEED_DEMO_DATA": "false"})
        say(
            "prod mode: test user disabled. Once the app is behind HTTPS, set COOKIE_SECURE=true "
            "in .env"
        )
    KEYS.parent.mkdir(exist_ok=True)
    if not KEYS.exists():
        KEYS.write_text("{}\n")
        say("created secrets/retailer_keys.json (empty: add your own API keys later)")


def wait_healthy(port: str, timeout_s: int = 420) -> dict:
    url = f"http://localhost:{port}/api/v1/health"
    say(f"waiting for {url} (first build can take a few minutes)")
    deadline = time.time() + timeout_s
    last = ""
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=5) as resp:  # noqa: S310 - localhost
                return json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            last = exc.read().decode(errors="replace")[:200]
        except (urllib.error.URLError, ConnectionError, TimeoutError) as exc:
            last = str(exc)
        time.sleep(4)
        print(".", end="", flush=True)
    print()
    fail(
        f"app did not become healthy in time. Last response: {last}\n"
        "  Check logs with: docker compose logs --tail=100 web migrate"
    )
    return {}


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--prod", action="store_true", help="home-server mode")
    parser.add_argument("--no-build", action="store_true", help="skip image build")
    parser.add_argument("--reset-demo", action="store_true", help="re-create test user demo data")
    parser.add_argument("--status", action="store_true", help="show status and exit")
    parser.add_argument("--down", action="store_true", help="stop the stack (keeps data)")
    args = parser.parse_args()

    check_docker()
    dc = compose(args.prod)
    if args.down:
        run(dc + ["down"])
        return
    if args.status:
        run(dc + ["ps"], check=False)
        port = read_env().get("WEB_PORT", "8000")
        print(json.dumps(wait_healthy(port, 10), indent=2))
        return

    ensure_files(args.prod)
    if args.reset_demo:
        run(dc + ["run", "--rm", "migrate", "python", "-m", "app.cli.seed", "--reset-test"])
        say("demo data re-created for test / test")
        return

    up = dc + ["up", "-d"] + ([] if args.no_build else ["--build"])
    run(up)
    port = read_env().get("WEB_PORT", "8000")
    health = wait_healthy(port)
    deps = ", ".join(f"{d['name']} {'ok' if d['ok'] else 'DOWN'}" for d in health["dependencies"])
    env = read_env()
    print()
    say(f"HomeLedger {health.get('version')} is running ({deps})")
    print(f"""
    App        http://localhost:{port}
    Swagger    http://localhost:{port}/docs
    Routes     http://localhost:{port}/api/v1/meta/routes

    Accounts
      admin / admin   application settings at /admin (you'll be asked to change the password)""")
    if env.get("SEED_TEST_USER", "true").lower() == "true":
        print("      test  / test    sample household with purchases, returns, plans and deals")
    print("""
    Next steps
      • Change the admin password.
      • Add your own retailer API keys to secrets/retailer_keys.json (optional).
      • Logs: docker compose logs -f web worker-ocr worker-crawl crawler-sandbox
""")


if __name__ == "__main__":
    main()

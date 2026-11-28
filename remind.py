"""Non-blocking systemd timers that wake Poco Assist or speak a reminder aloud."""
import argparse
import json
import os
from pathlib import Path
import ssl
import subprocess
import sys
from urllib.request import Request, urlopen
import uuid

ROOT = Path(__file__).resolve().parent
ENV_FILE = ROOT / "state" / "service.env"
CERT = str(ROOT / "state" / "cert.pem")


def load_env():
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            os.environ.setdefault(k, v.strip().strip('"').strip("'"))


def schedule(seconds: int, text: str, mode: str):
    if seconds <= 0:
        raise ValueError("seconds must be > 0")
    unit = f"poco-remind-{uuid.uuid4().hex[:8]}"
    subprocess.run([
        "systemd-run", "--user", "--collect", "--quiet",
        "--unit", unit,
        "--on-active", f"{seconds}s",
        "--timer-property=AccuracySec=500ms",
        "--property=EnvironmentFile=" + str(ENV_FILE),
        "--working-directory", str(ROOT),
        sys.executable, str(Path(__file__).resolve()), "fire", mode, text,
    ], check=True)
    print(f"scheduled {unit} in {seconds}s ({mode})")


def fire(mode: str, text: str):
    load_env()
    url = os.environ["POCO_URL"] + ("/api/announce" if mode == "say" else "/api/message")
    payload = {"text": text} if mode == "say" else {"text": f"[Сработал отложенный таймер] {text}", "speak": True}
    req = Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + os.environ["POCO_TOKEN"],
            "Content-Type": "application/json",
        },
        method="POST",
    )
    ctx = ssl.create_default_context(cafile=CERT)
    with urlopen(req, context=ctx, timeout=300) as resp:
        resp.read()


def list_timers():
    out = subprocess.check_output(
        ["systemctl", "--user", "list-timers", "poco-remind-*", "--no-pager"],
        text=True,
    )
    print(out.strip())


def cancel(unit: str):
    if not unit.startswith("poco-remind-"):
        raise ValueError("unit must start with poco-remind-")
    for suffix in (".timer", ".service"):
        subprocess.run(["systemctl", "--user", "stop", unit + suffix], check=False)
    print(f"cancelled {unit}")


def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("say", "ask"):
        s = sub.add_parser(name)
        s.add_argument("seconds", type=int)
        s.add_argument("text")
    f = sub.add_parser("fire")
    f.add_argument("mode", choices=["say", "ask"])
    f.add_argument("text")
    sub.add_parser("list")
    c = sub.add_parser("cancel")
    c.add_argument("unit")
    args = p.parse_args()
    if args.cmd in ("say", "ask"):
        schedule(args.seconds, args.text, args.cmd)
    elif args.cmd == "fire":
        fire(args.mode, args.text)
    elif args.cmd == "list":
        list_timers()
    elif args.cmd == "cancel":
        cancel(args.unit)


if __name__ == "__main__":
    main()

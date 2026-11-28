"""Launch and stop named POCO workers. systemd owns their complete process groups."""
import argparse
import os
from pathlib import Path
import re
import subprocess


ROOT = Path(__file__).resolve().parent / "workspace" / "jobs"
PREFIX = "poco-job-"


def active():
    result = subprocess.check_output(
        ["systemctl", "--user", "list-units", "--type=service", "--no-legend",
         "--plain", "--state=running,activating,deactivating", PREFIX + "*.service"], text=True)
    return [line.split()[0] for line in result.splitlines() if line.strip()]


def stop_all():
    import agent_jobs
    agents = agent_jobs.stop_all()
    units = active()
    if units:
        subprocess.run(["systemctl", "--user", "stop", *units], check=True)
    return agents + len(units)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["list", "start", "stop", "stop-all"])
    parser.add_argument("name", nargs="?")
    args = parser.parse_args()
    if args.action == "list":
        running = set(active())
        for script in sorted(ROOT.glob("*/run")):
            name = script.parent.name
            print(name, "active" if PREFIX + name + ".service" in running else "stopped")
        return
    if args.action == "stop-all":
        print(stop_all())
        return
    if not re.fullmatch("[a-z0-9][a-z0-9-]{0,62}", args.name or ""):
        parser.error("Используй короткое имя задачи из латинских букв, цифр и дефиса")
    unit = PREFIX + args.name + ".service"
    directory = ROOT / args.name
    if args.action == "stop":
        if unit in active():
            subprocess.run(["systemctl", "--user", "stop", unit], check=True)
    else:
        script = directory / "run"
        if not script.is_file() or not os.access(script, os.X_OK):
            parser.error(f"Требуется исполняемый сценарий {script}")
        subprocess.run(["systemd-run", "--user", "--collect", "--unit", unit,
                        "--property=Type=exec", "--property=KillMode=control-group",
                        "--property=TimeoutStopSec=3s", "--working-directory", str(directory),
                        str(script)], check=True)


if __name__ == "__main__":
    main()

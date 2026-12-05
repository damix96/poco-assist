"""One OpenCode turn per systemd wake-up, with a private conversation per goal."""
import argparse
from contextlib import contextmanager
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.request
import uuid


ROOT = Path(__file__).resolve().parent
JOBS = ROOT / "state" / "agent-jobs"


@contextmanager
def locked(directory):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def load(directory):
    return json.loads((directory / "job.json").read_text())


def save(directory, job):
    tmp = directory / "job.tmp"
    tmp.write_text(json.dumps(job, ensure_ascii=False))
    tmp.replace(directory / "job.json")


def schedule(directory, job, delay):
    # Caller holds the lock. Each alarm has its own group so a running tick
    # never needs to stop or restart itself to program the next one.
    alarm = "poco-tick-" + uuid.uuid4().hex
    job.update(alarm=alarm, due=time.time() + delay, status="waiting")
    save(directory, job)
    try:
        subprocess.run([
            "systemd-run", "--user", "--collect", "--quiet", "--unit", alarm,
            "--on-active", f"{delay}s", "--timer-property=AccuracySec=100ms",
            "--property=KillMode=control-group", "--property=TimeoutStopSec=3s",
            "--property=UMask=0077", "--property=RuntimeMaxSec=1800",
            "--property=EnvironmentFile=" + str(ROOT / "state/service.env"),
            "--working-directory", str(ROOT / "workspace"), sys.executable,
            str(Path(__file__).resolve()), "tick", directory.name, alarm], check=True)
    except Exception:
        job.update(status="error", alarm=None, due=None)
        save(directory, job)
        raise


MODEL_ALIASES = {
    "neon": "gemini-4-neon-high",
    "pro": "gemini-4-neon-high",
    "neon-xhigh": "gemini-4-neon-xhigh",
    "neon-high": "gemini-4-neon-high",
    "neon-med": "gemini-4-neon-medium",
    "neon-medium": "gemini-4-neon-medium",
    "neon-low": "gemini-4-neon-low",
    "carbon": "gemini-4-carbon-medium",
    "carbon-high": "gemini-4-carbon-high",
    "carbon-med": "gemini-4-carbon-medium",
    "carbon-medium": "gemini-4-carbon-medium",
    "carbon-low": "gemini-4-carbon-low",
    "argon": "gemini-4-argon-medium",
    "argon-high": "gemini-4-argon-high",
    "argon-med": "gemini-4-argon-medium",
    "argon-medium": "gemini-4-argon-medium",
    "argon-low": "gemini-4-argon-low",
    "fast": "gemini-4-hydrogen-low",
    "hydrogen": "gemini-4-hydrogen-low",
    "hydrogen-med": "gemini-4-hydrogen-medium",
    "hydrogen-high": "gemini-4-hydrogen-high",
    "flash": "gemini-3.8-flash-medium",
    "opus": "claude-opus-5-5-high",
    "sonnet": "claude-sonnet-5-5-high",
}


def resolve_model(raw):
    if not raw:
        return ""
    key = raw.strip()
    return MODEL_ALIASES.get(key.lower(), key)


def tick(directory, alarm):
    with locked(directory):
        job = load(directory)
        if job["alarm"] != alarm or job["status"] != "waiting":
            return
        pending_note = job.pop("note", "")
        job.update(status="running", due=None)
        save(directory, job)
    note_block = f"\nНовое уточнение от владельца: {pending_note}" if pending_note else ""
    prompt = (
        "Ты фоновый исполнитель одной цели владельца. Сейчас одно пробуждение. Цель: " + job["goal"]
        + "\nРезультат прошлого шага: " + job.get("summary", "")
        + note_block
        + "\nСейчас сам получи свежие нужные данные, реши и выполни только действия этого шага. "
        "Проверяй результат. При возобновлении сначала сверь состояние, исключи повтор уже выполненного действия. "
        "Не используй sleep, циклы, отдельные скрипты, таймеры, другие задачи или сервисы для будущих шагов. "
        "Принцип фильтра шума: если ничего нового или важного не произошло — ничего не отправляй владельцу, просто обнови summary и задай next_seconds. "
        "Запоминай в summary уже отправленные события/новости, чтобы не дублировать их повторно. "
        "Если есть важный результат для владельца — отправь аккуратную сводку через MCP-инструменты telegram (с кнопкой ask «Подробнее», если тему можно обсудить в основном чате). "
        "Твой ответ программирует следующее пробуждение. Верни в последней строке только JSON "
        '{"summary":"краткий результат и что учесть дальше","next_seconds":30}. '
        "Сам выбери интервал по цели и ситуации; поставь null, если работа закончена или нужно решение владельца."
    )
    agy_bin = os.environ.get("POCO_AGY_BIN") or str(Path.home() / ".local/bin/agy")
    args = [agy_bin, "-p", prompt, "--output-format", "json", "--dangerously-skip-permissions", "--disable-slash-commands"]
    model = resolve_model(job.get("model") or os.environ.get("POCO_MODEL", ""))
    if model and "/" not in model:
        args += ["--model", model]
    if job.get("session"):
        args += ["--resume", job["session"]]
    try:
        sub_env = os.environ.copy()
        sub_env.setdefault("SSH_CONNECTION", "127.0.0.1")
        proc = subprocess.run(args, capture_output=True, text=True, env=sub_env)
        data = None
        for line in reversed(proc.stdout.splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    data = json.loads(line)
                    break
                except ValueError:
                    pass
        if data is None:
            raise RuntimeError(f"agy завершился с кодом {proc.returncode}")
        sid = data.get("conversation_id")
        if sid and sid != job.get("session"):
            with locked(directory):
                current = load(directory)
                if current["alarm"] != alarm:
                    return
                current["session"] = job["session"] = sid
                save(directory, current)
        if data.get("status") != "SUCCESS":
            raise RuntimeError(f"agy: {data.get('error') or data.get('status')}")
        lines = (data.get("response") or "").strip().splitlines()
        decision = json.loads(next(line for line in reversed(lines) if line.strip().startswith("{")))
        delay = decision["next_seconds"]
        if not isinstance(decision["summary"], str) or (delay is not None and
                (type(delay) is not int or delay <= 0)):
            raise ValueError("Некорректный результат шага")
        with locked(directory):
            current = load(directory)
            if current["alarm"] != alarm:
                return
            current["summary"] = decision["summary"]
            if delay is None:
                current.update(status="finished", alarm=None, due=None)
                save(directory, current)
            else:
                schedule(directory, current, delay)
    except Exception as exc:
        err_msg = str(exc)[:300]
        with locked(directory):
            current = load(directory)
            if current["alarm"] == alarm:
                current.update(status="error", alarm=None, due=None, error=err_msg)
                save(directory, current)
        notify_telegram(f"⚠️ Фоновый агент «{directory.name}» остановился с ошибкой:\n{err_msg}")
        raise


def notify_telegram(text):
    """Send a best-effort alert to the local poco-telegram /notify endpoint."""
    try:
        body = json.dumps({"text": text, "source": "agent_jobs"}, ensure_ascii=False).encode("utf-8")
        notify_url = os.environ.get("POCO_TELEGRAM_NOTIFY_URL", "http://127.0.0.1:8141/notify")
        req = urllib.request.Request(
            notify_url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=5).read()
    except Exception:
        pass


def inspect_transcript(session_id, limit=5):
    """Read last N meaningful steps from agy's transcript.jsonl without raw JSON noise."""
    if not session_id:
        return {"steps_total": 0, "last_activity": None, "recent": []}
    tpath = Path.home() / ".gemini/antigravity-cli/brain" / session_id / ".system_generated/logs/transcript.jsonl"
    if not tpath.exists():
        return {"steps_total": 0, "last_activity": None, "recent": []}
    steps = []
    last_ts = None
    total = 0
    try:
        for raw in tpath.read_text(encoding="utf-8", errors="replace").splitlines():
            if not raw.strip():
                continue
            try:
                ev = json.loads(raw)
            except ValueError:
                continue
            total = max(total, int(ev.get("step_index") or 0))
            ts = ev.get("created_at")
            if ts:
                last_ts = ts
            etype = ev.get("type")
            if etype == "PLANNER_RESPONSE":
                thinking = (ev.get("thinking") or "").strip().replace("\n", " ")
                content = (ev.get("content") or "").strip().replace("\n", " ")
                model = ev.get("model") or ""
                snippet = (content or thinking)[:180]
                if snippet:
                    steps.append(f"#{ev.get('step_index')} [{model}] {snippet}")
            elif etype == "GENERIC":
                content = (ev.get("content") or "").strip().replace("\n", " ")
                if content and not content.startswith("Created At:"):
                    steps.append(f"#{ev.get('step_index')} [tool] {content[:140]}")
    except OSError:
        pass
    return {
        "steps_total": total,
        "last_activity": last_ts,
        "recent": steps[-limit:],
    }


def job_status_dict(directory):
    job = reconcile(directory)
    alarm = job.get("alarm")
    unit_state = None
    if alarm:
        for suffix in (".service", ".timer"):
            st = subprocess.run(
                ["systemctl", "--user", "is-active", alarm + suffix],
                capture_output=True, text=True,
            ).stdout.strip()
            if st and st != "inactive":
                unit_state = f"{alarm}{suffix}: {st}"
                break
    due_str = None
    if job.get("due"):
        try:
            due_str = datetime.fromtimestamp(float(job["due"])).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            pass
    tr = inspect_transcript(job.get("session"), limit=5)
    return {
        "name": directory.name,
        "status": job.get("status"),
        "model": job.get("model") or "default",
        "unit": unit_state,
        "next_run": due_str,
        "steps_total": tr["steps_total"],
        "last_activity": tr["last_activity"],
        "recent_steps": tr["recent"],
        "summary": job.get("summary") or "",
        "error": job.get("error"),
        "goal": (job.get("goal") or "")[:240],
    }


def stop(directory):
    with locked(directory):
        job = load(directory)
        alarm = job.get("alarm")
        if not alarm:
            return False
        job.update(status="stopped", alarm=None, due=None)
        save(directory, job)
    # An elapsed timer may already be unloaded while its service still runs.
    for suffix in (".timer", ".service"):
        unit = alarm + suffix
        state = subprocess.check_output(["systemctl", "--user", "show", "-p", "LoadState",
                                        "--value", unit], text=True).strip()
        if state != "not-found":
            subprocess.run(["systemctl", "--user", "stop", unit], check=True)
    return True


def stop_all():
    return sum(stop(p.parent) for p in JOBS.glob("*/job.json"))


def reconcile(directory):
    """A reboot or systemd timeout can take the worker away without a final event."""
    job = load(directory)
    alarm = job.get("alarm")
    if alarm:
        states = subprocess.run(["systemctl", "--user", "is-active", alarm + ".timer", alarm + ".service"],
                                capture_output=True, text=True)
        if not any(s in {"active", "activating", "deactivating"} for s in states.stdout.splitlines()):
            job.update(status="interrupted", alarm=None, due=None)
            save(directory, job)
    return job


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["start", "resume", "stop", "list", "status", "tick"])
    parser.add_argument("name", nargs="?")
    parser.add_argument("argument", nargs="?")
    parser.add_argument("--model", "-m", default="", help="Model alias (neon, pro, fast, opus, sonnet) or exact agy model ID")
    args = parser.parse_args()
    if args.action == "list":
        for path in sorted(JOBS.glob("*/job.json")):
            with locked(path.parent):
                print(path.parent.name, json.dumps(reconcile(path.parent), ensure_ascii=False))
        return
    if args.action == "status":
        if args.name:
            directory = JOBS / args.name
            if not (directory / "job.json").exists():
                parser.error(f"Задача '{args.name}' не найдена")
            with locked(directory):
                print(json.dumps(job_status_dict(directory), ensure_ascii=False, indent=2))
        else:
            out = []
            for path in sorted(JOBS.glob("*/job.json")):
                with locked(path.parent):
                    out.append(job_status_dict(path.parent))
            print(json.dumps(out, ensure_ascii=False, indent=2))
        return
    if not re.fullmatch("[a-z0-9][a-z0-9-]{0,62}", args.name or ""):
        parser.error("Нужно короткое имя задачи латиницей")
    directory = JOBS / args.name
    if args.action == "tick":
        tick(directory, args.argument)
    elif args.action == "stop":
        stop(directory)
    else:
        with locked(directory):
            if args.action == "start":
                if not args.argument or (directory / "job.json").exists():
                    parser.error("Нужны новое имя и цель; для существующей цели используй resume")
                job = {"goal": args.argument}
                if args.model:
                    job["model"] = resolve_model(args.model)
            else:
                job = reconcile(directory)
                if job.get("alarm"):
                    parser.error("Задача уже активна")
                if args.argument:
                    job["note"] = args.argument
                if args.model:
                    job["model"] = resolve_model(args.model)
            schedule(directory, job, 1)


if __name__ == "__main__":
    main()

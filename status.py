"""Live microphone status for Phosh and the local control window."""
import html
import json
import math
import os
import queue
from array import array
from collections import deque
from pathlib import Path
import subprocess
import threading
import time
import sys

from gi.repository import Gio, GLib


STATUS = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / "poco-voice.json"
STAGES = {"loading": "Готовлю микрофон", "idle": "Жду «Асамалейкум, братан»", "listen": "Слушаю команду", "stt": "Распознаю речь",
          "agent": "Жду agy", "speak": "Озвучиваю ответ", "error": "Не удалось получить ответ"}
ICONS = {"loading": "system-run-symbolic", "idle": "audio-input-microphone-symbolic", "listen": "media-record-symbolic",
         "stt": "audio-input-microphone-symbolic", "agent": "system-run-symbolic",
         "speak": "audio-volume-high-symbolic", "error": "dialog-warning-symbolic"}


def switch_voice(enable):
    return subprocess.run(["systemctl", "--user", "enable" if enable else "disable", "--now",
                           "poco-voice.service"], capture_output=True, text=True)


def interrupt_voice(turn="", stop_jobs=False):
    # Separate unit survives the voice service restart, including its audio children.
    subprocess.run(["systemd-run", "--user", "--collect", "--quiet", "/usr/bin/python3",
                    str(Path(__file__).resolve()), "interrupt", turn, *(["jobs"] if stop_jobs else [])], check=True, timeout=5)


def stop_current(turn):
    import ssl
    from urllib.request import Request, urlopen
    state = json.loads(STATUS.read_text()) if STATUS.exists() else {}
    if state.get("stage") not in {"listen", "stt", "agent", "speak"} or state.get("turn", "") != turn:
        return
    subprocess.run(["systemctl", "--user", "--no-block", "try-restart", "poco-voice.service"], check=True)
    if turn:
        root = Path(__file__).resolve().parent / "state"
        env = dict(l.split("=",1) for l in (root/"service.env").read_text().splitlines() if "=" in l)
        req = Request(env["POCO_URL"]+"/api/cancel/"+turn, data=b"",
                      headers={"Authorization":"Bearer "+env["POCO_TOKEN"]})
        with urlopen(req, context=ssl.create_default_context(cafile=str(root/"cert.pem")), timeout=5):
            pass


class VoiceStatus:
    def __init__(self):
        self.stt = {"whisper":"Whisper Turbo", "gigaam":"GigaAM RU"}.get(os.getenv("POCO_STT"), "Vosk RU")
        self.turn = ""
        self.levels = deque(maxlen=16)
        self.last = self.last_notice = 0.0
        self.notice = 0
        self.text = ""
        self.proxy = Gio.DBusProxy.new_for_bus_sync(Gio.BusType.SESSION, Gio.DBusProxyFlags.NONE,
            None, "org.freedesktop.Notifications", "/org/freedesktop/Notifications",
            "org.freedesktop.Notifications", None)
        self.proxy.connect("g-signal", self.action)
        threading.Thread(target=GLib.MainLoop().run, daemon=True).start()
        self.pending = queue.Queue(maxsize=1)
        threading.Thread(target=self.publish, daemon=True).start()

    def action(self, proxy, sender, name, parameters):
        args = parameters.unpack()
        if name == "ActionInvoked" and args == (self.notice, "default"):
            Gio.DesktopAppInfo.new("poco-control.desktop").launch([], None)
        elif name == "ActionInvoked" and args == (self.notice, "interrupt"):
            interrupt_voice(self.turn)
        elif name == "NotificationClosed" and args[0] == self.notice:
            self.notice = 0

    def show(self, stage, text="", meter=False):
        now = time.monotonic()
        if not meter:
            self.text = text
            self.levels.clear()
        wave = "".join("▁▂▃▄▅▆▇█"[v] for v in self.levels)
        body = {"stage": stage, "title": STAGES[stage], "stt": self.stt,
                "tts": "Piper · Ирина", "text": self.text, "wave": wave}
        body["wake"] = stage == "listen" and not meter
        body["turn"] = self.turn
        if meter and now - self.last_notice < 0.45:
            return
        self.last_notice = now
        try:
            self.pending.get_nowait()
        except queue.Empty:
            pass
        self.pending.put_nowait(body)

    def publish(self):
        while True:
            body = self.pending.get()
            tmp = STATUS.with_suffix(".tmp")
            tmp.write_text(json.dumps(body, ensure_ascii=False))
            tmp.replace(STATUS)
            self.notify(body)

    def notify(self, body):
        stage = body["stage"]
        actions = ["default", "Открыть чат"]
        if stage in {"listen","stt","agent","speak"}:
            actions += ["interrupt","Прервать"]
        details = [body["wave"], body["text"][:160], f"STT: {self.stt}  ·  TTS: Piper / Ирина"]
        params = GLib.Variant("(susssasa{sv}i)", ("Poco Assist", self.notice, ICONS[stage],
            STAGES[stage], "\n".join(html.escape(x) for x in details if x),
            actions, {"desktop-entry": GLib.Variant("s", "poco-control"),
            "urgency": GLib.Variant("y", 2 if body["wake"] else 1),
            "x-phosh-fb-profile": GLib.Variant("s", "none"),
            "suppress-sound": GLib.Variant("b", True),
            "resident": GLib.Variant("b", True)}, 0))
        try:
            old_id = self.notice
            self.notice, = self.proxy.call_sync("Notify", params, Gio.DBusCallFlags.NONE, 900, None).unpack()
            if self.notice != old_id:
                STATUS.with_suffix(".notice").write_text(str(self.notice))
        except GLib.Error:
            pass

    def level(self, frame):
        now = time.monotonic()
        if now - self.last < 0.15:
            return
        self.last = now
        samples = array("h", frame)
        rms = math.sqrt(sum(x*x for x in samples) / len(samples))
        self.levels.append(max(0, min(7, round(2 * math.log2(max(1, rms / 25))))))
        self.show("listen", meter=True)


def cleanup():
    STATUS.unlink(missing_ok=True)
    previous = STATUS.with_suffix(".notice")
    if previous.exists():
        try:
            bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            bus.call_sync("org.freedesktop.Notifications", "/org/freedesktop/Notifications",
                "org.freedesktop.Notifications", "CloseNotification",
                GLib.Variant("(u)", (int(previous.read_text()),)), None, Gio.DBusCallFlags.NONE, 900, None)
        except (ValueError, GLib.Error):
            pass
        previous.unlink(missing_ok=True)


if __name__ == "__main__":
    if sys.argv[1:2] == ["interrupt"]:
        try:
            stop_current(sys.argv[2])
        finally:
            if sys.argv[3:4] == ["jobs"]:
                from jobs import stop_all
                stop_all()
    else:
        cleanup()

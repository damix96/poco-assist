"""Native chat for the hub's existing OpenCode session."""
import base64
import json
import ssl
import uuid
from urllib.error import HTTPError
import threading
from pathlib import Path
from urllib.request import Request, urlopen

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango
from status import STATUS, switch_voice, interrupt_voice

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state"
CSS = b"""
.chat {background:#172126;color:#edf4f3;}
.rail {background:#202d32;padding:10px 14px;}
.self {background:#255547;border-radius:15px 15px 3px 15px;padding:9px 13px;}
.reply {background:#29373d;border-radius:3px 15px 15px 15px;padding:9px 13px;}
.caption {color:#a5c6bb;font-size:12px;}
.compose {background:#202d32;padding:10px;}
"""


def history(env):
    hist = STATE / "history.jsonl"
    if not hist.exists():
        return []
    rows = []
    for line in hist.read_text(encoding="utf-8").splitlines()[-24:]:
        try:
            m = json.loads(line)
            if m.get("text"):
                rows.append((m.get("role", "assistant"), m["text"]))
        except ValueError:
            pass
    return rows


class Chat(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Poco Assist")
        self.set_default_size(390, 620)
        self.env = dict(line.split("=", 1) for line in (STATE / "service.env").read_text().splitlines()
                        if "=" in line and not line.startswith("#"))
        self.rows = []
        self.loading = False
        self.listening = None
        self.closed = False
        self.text_turn = ""
        self.add_css_class("chat")
        header = Gtk.HeaderBar()
        self.set_titlebar(header)
        self.toggle = Gtk.Button()
        self.toggle.connect("clicked", self.change_voice)
        header.pack_end(self.toggle)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.set_child(box)
        self.stage = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self.stage.add_css_class("rail")
        box.append(self.stage)
        self.interrupt = Gtk.Button(label="Прервать реплику")
        self.interrupt.connect("clicked", self.cancel_turn)
        box.append(self.interrupt)
        self.scroll = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.thread = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=7)
        for edge in ("top", "bottom", "start", "end"):
            getattr(self.thread, "set_margin_"+edge)(14)
        self.scroll.set_child(self.thread)
        box.append(self.scroll)
        compose = Gtk.Box(spacing=6)
        compose.add_css_class("compose")
        self.entry = Gtk.Entry(placeholder_text="Сообщение", hexpand=True)
        self.entry.connect("activate", self.send)
        compose.append(self.entry)
        self.submit = Gtk.Button(icon_name="mail-send-symbolic", tooltip_text="Отправить")
        self.submit.connect("clicked", self.send)
        compose.append(self.submit)
        box.append(compose)
        self.note = Gtk.Label(xalign=0, wrap=True)
        self.note.add_css_class("caption")
        box.append(self.note)
        self.tick()
        self.refresh()
        self.timers = [GLib.timeout_add(550, self.tick), GLib.timeout_add_seconds(5, self.refresh)]
        self.connect("close-request", self.close_chat)

    def close_chat(self, *_):
        self.closed = True
        for timer in self.timers:
            GLib.source_remove(timer)
        return False

    def work(self, job, done):
        def worker():
            try:
                result, error = job(), ""
            except Exception as exc:
                result, error = None, str(exc)
            def finish():
                if not self.closed:
                    done(result, error)
                return False
            GLib.idle_add(finish)
        threading.Thread(target=worker, daemon=True).start()

    def tick(self):
        try:
            state = json.loads(STATUS.read_text())
        except (OSError, ValueError):
            state = {}
        running = bool(state)
        self.voice_turn = state.get("turn", "")
        self.interrupt.set_visible(bool(self.text_turn) or state.get("stage") in {"listen","stt","agent","speak"})
        if running != self.listening:
            self.toggle.set_label("Выключить микрофон" if running else "Включить микрофон")
            self.listening = running
        detail = state.get("text") if state.get("stage") == "listen" else ""
        title = "  ".join(filter(None, (state.get("title", "Микрофон выключен"), state.get("wave"), detail)))
        if self.stage.get_text() != title:
            self.stage.set_text(title)
        self.stage.set_tooltip_text(f"STT: {state.get('stt', '—')}   TTS: {state.get('tts', '—')}")
        return True

    def change_voice(self, *_):
        self.toggle.set_sensitive(False)
        target = not self.listening
        def done(result, error):
            self.toggle.set_sensitive(True)
            self.note.set_text(error or (result.stderr if result.returncode else ""))
            self.tick()
        self.work(lambda: switch_voice(target), done)

    def refresh(self):
        if self.loading:
            return True
        self.loading = True
        def done(rows, error):
            self.loading = False
            if error:
                self.note.set_text("История пока недоступна")
                return
            if rows == self.rows:
                return
            adj = self.scroll.get_vadjustment()
            follow = not self.rows or adj.get_value()+adj.get_page_size() >= adj.get_upper()-40
            if rows[:len(self.rows)] != self.rows:
                while child := self.thread.get_first_child():
                    self.thread.remove(child)
                self.rows = []
            for role, text in rows[len(self.rows):]:
                own = role == "user"
                side = Gtk.Align.END if own else Gtk.Align.START
                name = Gtk.Label(label="Вы" if own else "Poco", halign=side)
                name.add_css_class("caption")
                bubble = Gtk.Label(label=text, xalign=0, wrap=True, selectable=True, halign=side,
                                   max_width_chars=30, wrap_mode=Pango.WrapMode.WORD_CHAR)
                bubble.add_css_class("self" if own else "reply")
                self.thread.append(name)
                self.thread.append(bubble)
            self.rows = rows
            if follow:
                GLib.idle_add(lambda: adj.set_value(adj.get_upper()))
        self.work(lambda: history(self.env), done)
        return True

    def cancel_turn(self, *_):
        if self.text_turn:
            target = self.text_turn
            def cancel_text():
                req = Request(self.env["POCO_URL"] + "/api/cancel/" + target, data=b"",
                              headers={"Authorization": "Bearer " + self.env["POCO_TOKEN"]})
                with urlopen(req, context=ssl.create_default_context(cafile=str(STATE/"cert.pem")), timeout=5) as r:
                    return json.load(r)
            self.work(cancel_text, lambda _, error: self.note.set_text(error or "Прерываю…"))
        else:
            self.work(lambda: interrupt_voice(self.voice_turn),
                      lambda _, error: self.note.set_text(error or "Прервано"))

    def send(self, *_):
        text = self.entry.get_text().strip()
        if not text or not self.submit.get_sensitive():
            return
        self.submit.set_sensitive(False)
        self.text_turn = str(uuid.uuid4())
        self.note.set_text("Жду ответ agy…")
        def job():
            req = Request(self.env["POCO_URL"] + "/api/message",
                          data=json.dumps({"text": text}).encode(),
                          headers={"Authorization": "Bearer "+self.env["POCO_TOKEN"], "Content-Type":"application/json",
                                   "X-Turn-ID": self.text_turn})
            try:
                with urlopen(req, context=ssl.create_default_context(cafile=str(STATE/"cert.pem")), timeout=330) as r:
                    return json.load(r)
            except HTTPError as exc:
                if exc.code == 409:
                    return None
                raise
        def done(result, error):
            self.text_turn = ""
            self.submit.set_sensitive(True)
            self.note.set_text(error or ("" if result else "Прервано"))
            if not error and self.entry.get_text().strip() == text:
                self.entry.set_text("")
            self.refresh()
        self.work(job, done)


def activate(app):
    window = app.get_active_window()
    if not window:
        style = Gtk.CssProvider()
        style.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), style, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        window = Chat(app)
    window.present()


if __name__ == "__main__":
    app = Gtk.Application(application_id="local.poco.Assist")
    app.connect("activate", activate)
    app.run()

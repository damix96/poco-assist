"""Shared conversation for the authenticated HTTP, MCP and local voice inputs."""
import asyncio
import io
import json
import logging
import os
import queue
import re
import secrets
import threading
import wave
import time
import uuid
import hashlib
import hmac
import subprocess
from http.cookies import SimpleCookie
import home
from pathlib import Path
from feedback import SPEAKER

import httpx
import requests
from mcp.server.mcpserver import MCPServer
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route


ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state"
SESSION = STATE / "agy_session"
HISTORY = STATE / "history.jsonl"
METRICS = STATE / "metrics.json"
COMPACT_THRESHOLD = int(os.environ.get("POCO_COMPACT_TOKENS", "150000"))
AGY_BIN = os.environ.get("POCO_AGY_BIN") or str(Path.home() / ".local/bin/agy")
TOKEN = os.environ["POCO_TOKEN"]
turn_lock = asyncio.Lock()
turns = {}
log = logging.getLogger("poco-assist")
speech_lock = asyncio.Lock()
from voice import Speech

speech = Speech()
if os.getenv("POCO_STT") == "gigaam":
    threading.Thread(target=lambda: speech.giga, daemon=True).start()
threading.Thread(target=lambda: speech.voice, daemon=True).start()


class StreamSpeaker:
    """Streams Piper int16 PCM directly into a single paplay process, sentence by sentence."""

    def __init__(self, speech_obj):
        self.speech = speech_obj
        self._q = queue.Queue()
        self._aborted = threading.Event()
        self._player = None
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def push(self, text):
        if self._aborted.is_set():
            return
        clean = re.sub(r"[*_`#]+", "", text).strip()
        if clean:
            self._q.put(clean)

    def _run(self):
        player = None
        try:
            while not self._aborted.is_set():
                item = self._q.get()
                if item is None or self._aborted.is_set():
                    break
                voice = self.speech.voice
                if player is None:
                    sr = str(voice.config.sample_rate)
                    player = subprocess.Popen(
                        ["paplay", "--device", SPEAKER, "--raw", "--format=s16le",
                         "--rate=" + sr, "--channels=1", "--latency-msec=120"],
                        stdin=subprocess.PIPE,
                    )
                    with self._lock:
                        self._player = player
                for chunk in voice.synthesize(item):
                    if self._aborted.is_set():
                        break
                    if player.stdin:
                        player.stdin.write(chunk.audio_int16_bytes)
                        player.stdin.flush()
        except Exception as exc:
            if not self._aborted.is_set():
                log.warning("StreamSpeaker failed: %s", exc)
        finally:
            if player is not None:
                try:
                    if player.stdin:
                        player.stdin.close()
                except OSError:
                    pass
                if self._aborted.is_set() and player.poll() is None:
                    player.terminate()
                player.wait()

    def abort(self):
        self._aborted.set()
        with self._lock:
            if self._player is not None and self._player.poll() is None:
                self._player.terminate()
        self._q.put(None)
        self._thread.join(timeout=3)

    def close(self):
        self._q.put(None)
        self._thread.join()


class SentenceStream:
    """Splits streaming text deltas into speakable sentences on the fly."""

    def __init__(self, emit):
        self.emit = emit
        self._pending = ""

    def feed(self, delta):
        if not delta:
            return
        self._pending += delta
        while True:
            m = re.search(r"([.!?…]+[\s\n]+|\n+)", self._pending)
            if m:
                piece = self._pending[:m.end()].strip()
                self._pending = self._pending[m.end():]
                if piece:
                    self.emit(piece)
                continue
            if len(self._pending) >= 65:
                m2 = re.search(r"([,;:]\s+)", self._pending[25:])
                if m2:
                    cut = 25 + m2.end()
                    piece = self._pending[:cut].strip()
                    self._pending = self._pending[cut:]
                    if piece:
                        self.emit(piece)
                    continue
            break

    def flush(self):
        rem = self._pending.strip()
        self._pending = ""
        if rem:
            self.emit(rem)


class ModelQuotaError(RuntimeError):
    pass


def append_history(role, text):
    try:
        with HISTORY.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"role": role, "text": text}, ensure_ascii=False) + "\n")
    except OSError:
        log.warning("Failed to append chat history")


def save_session(sid):
    temp = SESSION.with_suffix(".tmp")
    temp.write_text(sid, encoding="utf-8")
    temp.replace(SESSION)


def load_metrics():
    if METRICS.exists():
        try:
            return json.loads(METRICS.read_text(encoding="utf-8"))
        except ValueError:
            pass
    return {"context_tokens": 0, "compact_threshold": COMPACT_THRESHOLD, "turns_total": 0, "compactions": 0}


def save_metrics(data):
    tmp = METRICS.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(METRICS)


class AgyWorker:
    """Persistent agy stream-json process keeping one conversation warm."""

    def __init__(self):
        self.proc = None
        self.last_context_tokens = load_metrics().get("context_tokens", 0)

    async def ensure_started(self):
        if self.proc is not None and self.proc.returncode is None:
            return
        cmd = [
            AGY_BIN,
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--dangerously-skip-permissions",
            "--disable-slash-commands",
        ]
        model = os.environ.get("POCO_MODEL", "").strip()
        if model and "/" not in model:
            cmd += ["--model", model]
        if SESSION.exists():
            sid = SESSION.read_text(encoding="utf-8").strip()
            if sid:
                cmd += ["--resume", sid]
        self.proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(ROOT / "workspace"),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=4 * 1024 * 1024,
        )

    async def reset(self):
        proc = self.proc
        self.proc = None
        if proc is not None and proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=3)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()

    async def send(self, prompt, on_delta=None, on_tool=None):
        await self.ensure_started()
        proc = self.proc
        msg = json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"
        try:
            proc.stdin.write(msg.encode("utf-8"))
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            await self.reset()
            await self.ensure_started()
            proc = self.proc
            proc.stdin.write(msg.encode("utf-8"))
            await proc.stdin.drain()

        step_ctx = 0
        try:
            while True:
                raw = await asyncio.wait_for(proc.stdout.readline(), timeout=300)
                if not raw:
                    err = ""
                    if proc.stderr:
                        err = (await proc.stderr.read()).decode("utf-8", errors="replace").strip()
                    rc = await proc.wait()
                    self.proc = None
                    log.error("agy stream ended unexpectedly (rc=%s): %s", rc, err[:300])
                    if "quota" in err.lower() or "rate limit" in err.lower():
                        raise ModelQuotaError("Исчерпана квота модели agy")
                    raise RuntimeError(f"agy завершился с кодом {rc}")
                line = raw.decode("utf-8", errors="replace").strip()
                if not line.startswith("{"):
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if ev.get("conversation_id"):
                    save_session(ev["conversation_id"])
                etype = ev.get("event")
                if etype == "step_update":
                    su = ev.get("step_update") or {}
                    if su.get("conversation_id"):
                        save_session(su["conversation_id"])
                    usage = su.get("usage") or {}
                    if usage:
                        ctx = int(usage.get("input_tokens") or 0) + int(usage.get("cache_read_tokens") or 0)
                        if ctx > 0:
                            step_ctx = ctx
                    if su.get("step_type") == "agent_response" and su.get("text_delta"):
                        if on_delta is not None:
                            on_delta(su["text_delta"])
                    elif su.get("step_type") == "tool" and su.get("state") == "ACTIVE":
                        if on_tool is not None:
                            tinfo = su.get("tool_info") or {}
                            tname = str(su.get("tool_name") or tinfo.get("name") or "tool")
                            params = tinfo.get("parameters") or {}
                            summary = tname
                            if tname == "call_mcp_tool":
                                mtool = str(params.get("ToolName") or params.get("ServerName") or "mcp")
                                margs = params.get("Arguments") or {}
                                hint = ""
                                if isinstance(margs, dict):
                                    for k in ("action", "name", "entity_id", "domain", "template", "query", "text"):
                                        if margs.get(k):
                                            hint = str(margs[k])[:40]
                                            break
                                summary = f"{mtool}({hint})" if hint else mtool
                            elif tname == "run_command" and params.get("CommandLine"):
                                summary = f"sh: {str(params['CommandLine']).strip()[:64]}"
                            elif tname == "search_web" and params.get("query"):
                                summary = f"search: {str(params['query']).strip()[:64]}"
                            elif isinstance(params, dict) and params:
                                first_v = next((str(v).strip() for v in params.values() if v), "")
                                if first_v:
                                    summary = f"{tname}: {first_v[:56]}"
                            on_tool(summary)
                elif etype == "result":
                    res = ev.get("result") or {}
                    if res.get("conversation_id"):
                        save_session(res["conversation_id"])
                    if res.get("status") != "SUCCESS":
                        err = str(res.get("error") or res.get("status") or "model_error")
                        if "quota" in err.lower() or "rate" in err.lower() or "limit" in err.lower():
                            raise ModelQuotaError(f"Квота agy: {err}")
                        raise RuntimeError(f"agy: {err}")
                    result = (res.get("response") or "").strip()
                    if not result:
                        raise RuntimeError("agy вернул пустой ответ")
                    if step_ctx > 0:
                        self.last_context_tokens = step_ctx
                    m = load_metrics()
                    m["context_tokens"] = self.last_context_tokens
                    m["compact_threshold"] = COMPACT_THRESHOLD
                    m["turns_total"] = int(m.get("turns_total", 0)) + 1
                    m["last_ts"] = int(time.time())
                    save_metrics(m)
                    return result
        except (asyncio.CancelledError, asyncio.TimeoutError):
            await self.reset()
            raise

    async def compact_if_needed(self):
        if self.last_context_tokens < COMPACT_THRESHOLD or not SESSION.exists():
            return False
        sid = SESSION.read_text(encoding="utf-8").strip()
        if not sid:
            return False
        log.info("Auto-compacting session %s at %d tokens via native /compact", sid, self.last_context_tokens)
        await self.reset()
        proc = await asyncio.create_subprocess_exec(
            AGY_BIN, "--resume", sid, "-p", "/compact", "--output-format", "json",
            cwd=str(ROOT / "workspace"),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=120)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            log.warning("Native /compact timed out")
            return False
        if proc.returncode != 0:
            log.warning("Native /compact failed (rc=%s): %s", proc.returncode,
                        stderr_b.decode("utf-8", errors="replace")[:200])
            return False
        self.last_context_tokens = 0
        m = load_metrics()
        m["context_tokens"] = 0
        m["compactions"] = int(m.get("compactions", 0)) + 1
        m["last_compact_ts"] = int(time.time())
        save_metrics(m)
        return True


worker = AgyWorker()


def build_prompt(text, phase=None):
    if phase == "preview":
        return (
            "[ФАЗА PREVIEW: НЕ вызывай никакие инструменты! Ответь мгновенно одной короткой фразой.\n"
            "Для короткого действия начни с [ACT] и скажи кратко, что сейчас сделаешь.\n"
            "Для долгой работы (от 5–10 с), ожидания или повторений верни [BG] и короткую фразу для озвучки, "
            "затем с новой строки [TASK] и самодостаточное поручение фоновому агенту с целью и условием завершения.\n"
            "Если нужно уточнение владельца, начни с [ASK] и задай вопрос. Если можешь ответить сразу без действий — начни с [SAY].\n"
            "Не выдумывай состояние дома или результат.]\n\n"
            + text
        )
    if phase == "execute":
        return (
            "[ФАЗА EXECUTE: первый ответ уже озвучен. Выполни запрошенное действие через инструменты. "
            "В конце дай краткий отчёт по факту (начни с [SAY], либо с [ASK] если нужен вопрос владельцу).]\n\n"
            + text
        )
    return text


def format_phase_reply(answer, phase):
    if not phase:
        return {"text": answer}
    tag, _, body = answer.strip().partition("]")
    if phase == "preview" and tag == "[BG":
        spoken, marker, goal = body.partition("[TASK]")
        if marker and spoken.strip() and goal.strip():
            return {"text": spoken.strip(), "next": "background", "goal": goal.strip()}
        return {"text": "Уточни, пожалуйста, что именно поручить фоновому агенту?", "next": "listen"}
    if tag in {"[ACT", "[ASK", "[SAY"} and body.strip():
        return {"text": body.strip(), "next": {"[ACT": "execute", "[ASK": "listen", "[SAY": "done"}[tag]}
    return {"text": answer, "next": "listen" if answer.rstrip().endswith("?") else "done"}


async def run_turn(text, phase=None, on_delta=None, on_tool=None, speak=False):
    prompt = build_prompt(text, phase)
    speaker = StreamSpeaker(speech) if speak else None
    splitter = SentenceStream(speaker.push) if speaker else None

    def _delta(d):
        if splitter is not None:
            splitter.feed(d)
        if on_delta is not None:
            on_delta(d)

    try:
        result = await worker.send(
            prompt,
            on_delta=_delta if (splitter or on_delta) else None,
            on_tool=on_tool,
        )
    except BaseException:
        if speaker is not None:
            await asyncio.to_thread(speaker.abort)
        raise

    if splitter is not None:
        splitter.flush()
    if speaker is not None:
        await asyncio.to_thread(speaker.close)
    if phase != "preview":
        append_history("user", text)
        append_history("assistant", result)
    if worker.last_context_tokens >= COMPACT_THRESHOLD:
        async def _bg_compact():
            async with turn_lock:
                await worker.compact_if_needed()
        asyncio.create_task(_bg_compact())
    return result


async def dispatch(text, cancelled=None, phase=None, on_delta=None, on_tool=None, speak=False):
    if not isinstance(text, str) or not 0 < len(text.strip()) <= 16000:
        raise ValueError("Ожидается текст длиной от 1 до 16000 символов")
    async with turn_lock:
        if cancelled and cancelled.is_set():
            raise InterruptedError("Реплика прервана")
        # Keep the turn serialized even when its HTTP/MCP client goes away.
        task = asyncio.create_task(run_turn(text.strip(), phase, on_delta=on_delta, on_tool=on_tool, speak=speak))
        stop = asyncio.create_task(cancelled.wait()) if cancelled else None
        try:
            if stop:
                await asyncio.wait([task, stop], return_when=asyncio.FIRST_COMPLETED)
                if stop.done():
                    if not task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                    raise InterruptedError("Реплика прервана")
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise
        finally:
            if stop:
                stop.cancel()
            if not task.done():
                await asyncio.gather(task, return_exceptions=True)


async def ask(text: str) -> str:
    """Продолжить общую беседу с Poco. Возвращает ответ в текущий клиент."""
    return await dispatch(text)


def register(request):
    key = request.headers.get("x-turn-id") or str(uuid.uuid4())
    if str(uuid.UUID(key)) != key or key in turns:
        raise ValueError("Некорректный или повторный ID")
    turns[key] = asyncio.Event()
    return key


async def cancel(request):
    event = turns.get(request.path_params["key"])
    if event:
        event.set()
    return JSONResponse({"cancelled": event is not None})


async def message(request: Request):
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 70000:
            return JSONResponse({"error": "Слишком большой запрос"}, 413)
    import json
    try:
        data = json.loads(body)
        if not isinstance(data, dict):
            raise ValueError("Ожидается объект JSON")
        key = register(request)
        try:
            phase = data.get("voice_phase")
            if phase not in (None, "preview", "execute"):
                raise ValueError("Некорректная фаза")
            speak = bool(data.get("speak", False))
            answer = await dispatch(data.get("text"), turns[key], phase, speak=speak)
        finally:
            turns.pop(key, None)
    except InterruptedError:
        return JSONResponse({"error":"Прервано"}, 409)
    except ModelQuotaError as exc:
        return JSONResponse({"error":str(exc)}, 429)
    except (ValueError, UnicodeError):
        return JSONResponse({"error": "Нужен JSON с непустым полем text до 16000 символов"}, 400)
    except Exception as exc:
        log.error("Turn failed: %s: %s", type(exc).__name__, exc)
        return JSONResponse({"error": "Не получен ответ agy. Автоматического повтора нет."}, 502)
    return JSONResponse(format_phase_reply(answer, phase))


async def message_stream(request: Request):
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 70000:
            return JSONResponse({"error": "Слишком большой запрос"}, 413)
    try:
        data = json.loads(body)
        if not isinstance(data, dict):
            raise ValueError("Ожидается объект JSON")
        phase = data.get("voice_phase")
        if phase not in (None, "preview", "execute"):
            raise ValueError("Некорректная фаза")
        text = data.get("text")
        if not isinstance(text, str) or not 0 < len(text.strip()) <= 16000:
            raise ValueError("Пустой текст")
        key = register(request)
    except (ValueError, UnicodeError):
        return JSONResponse({"error": "Нужен JSON с непустым полем text до 16000 символов"}, 400)

    q = asyncio.Queue()

    async def producer():
        try:
            answer = await dispatch(
                text, turns[key], phase,
                on_delta=lambda d: q.put_nowait({"type": "delta", "text": d}),
                on_tool=lambda t: q.put_nowait({"type": "tool", "text": t}),
            )
            q.put_nowait({"type": "done", **format_phase_reply(answer, phase)})
        except InterruptedError:
            q.put_nowait({"type": "error", "status": 409, "error": "Прервано"})
        except ModelQuotaError as exc:
            q.put_nowait({"type": "error", "status": 429, "error": str(exc)})
        except Exception as exc:
            log.error("Stream turn failed: %s: %s", type(exc).__name__, exc)
            q.put_nowait({"type": "error", "status": 502, "error": "Не получен ответ agy."})
        finally:
            turns.pop(key, None)
            q.put_nowait(None)

    asyncio.create_task(producer())

    async def gen():
        while True:
            item = await q.get()
            if item is None:
                break
            yield (json.dumps(item, ensure_ascii=False) + "\n").encode("utf-8")

    return StreamingResponse(gen(), media_type="application/x-ndjson", headers={"Cache-Control": "no-store"})


mcp = MCPServer("poco-assist", instructions="Инструмент ask продолжает одну общую сессию владельца на POCO F1.")
mcp.tool()(ask)
service = mcp.streamable_http_app(stateless_http=True, json_response=True,
                                  host=os.environ.get("POCO_HOST", "127.0.0.1"))
async def announce(request: Request):
    """Play a short local voice announcement directly through Piper -> paplay."""
    body = await request.body()
    try:
        data = json.loads(body)
        text = (data.get("text") or "").strip()
        if not text or len(text) > 2000:
            raise ValueError("bad text")
    except (ValueError, UnicodeError):
        return JSONResponse({"error": "Нужен JSON с полем text до 2000 символов"}, 400)
    async with speech_lock:
        def _play():
            sp = StreamSpeaker(speech)
            sp.push(text)
            sp.close()
        await asyncio.to_thread(_play)
    return JSONResponse({"ok": True})


async def metrics(request: Request):
    return JSONResponse(load_metrics(), headers={"Cache-Control": "no-store"})


service.router.routes.insert(0, Route("/api/message", message, methods=["POST"]))
service.router.routes.insert(0, Route("/api/message/stream", message_stream, methods=["POST"]))
service.router.routes.insert(0, Route("/api/announce", announce, methods=["POST"]))
service.router.routes.insert(0, Route("/api/metrics", metrics, methods=["GET"]))


async def audio(request):
    """Mono 16 kHz signed little-endian PCM. Reply only to the caller."""
    if request.headers.get("content-type", "").split(";")[0] != "application/octet-stream":
        return JSONResponse({"error": "Нужен PCM s16le, mono, 16 кГц"}, 415)
    pcm = bytearray()
    async for chunk in request.stream():
        if len(pcm) + len(chunk) > 45 * 32000:
            return JSONResponse({"error": "Запись длиннее 45 секунд"}, 413)
        pcm.extend(chunk)
    if len(pcm) < 3200 or len(pcm) % 2:
        return JSONResponse({"error": "Неполная запись"}, 400)
    try:
        key = register(request)
    except ValueError:
        return JSONResponse({"error":"Некорректный ID"}, 400)
    try:
        async with speech_lock:
            transcript = await asyncio.to_thread(speech.transcribe, bytes(pcm))
        if not transcript:
            return JSONResponse({"error": "Речь не распознана"}, 422)
        if request.url.path == "/api/transcribe":
            return JSONResponse({"text": transcript})
        return JSONResponse({"transcript": transcript, "text": await dispatch(transcript, turns[key])})
    except InterruptedError:
        return JSONResponse({"error":"Прервано"}, 409)
    except Exception as exc:
        log.warning("Audio request failed: %s", type(exc).__name__)
        return JSONResponse({"error": "Не удалось получить ответ. Команда повторно не отправлялась."}, 502)
    finally:
        turns.pop(key, None)


def synthesize(text):
    output = io.BytesIO()
    with wave.open(output, "wb") as f:
        speech.voice.synthesize_wav(text, f)
    return output.getvalue()


async def tts(request):
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 12000:
            return Response(status_code=413)
        raw.extend(chunk)
    try:
        text = raw.decode().strip()
    except UnicodeError:
        return Response(status_code=400)
    if not 0 < len(text) <= 2000:
        return Response(status_code=400)
    async with speech_lock:
        sound = await asyncio.to_thread(synthesize, text)
    return Response(sound, media_type="audio/wav", headers={"Cache-Control": "no-store"})


PUBLIC = {"/": "index.html", "/client.js": "client.js", "/capture.js": "capture.js"}


async def page(request):
    return FileResponse(ROOT / "web" / PUBLIC[request.url.path], headers={
        "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; object-src 'none'",
    })


def ha_nonce_file(nonce):
    return STATE / ("ha-link-" + hashlib.sha256(nonce.encode()).hexdigest())


def browser_session(expiry):
    return hmac.new(TOKEN.encode(), ("poco-browser:"+expiry).encode(), "sha256").hexdigest()


def browser_ok(cookie_header):
    from http.cookies import CookieError
    cookies = SimpleCookie()
    try:
        cookies.load(cookie_header.decode("latin1"))
        expiry, sig = cookies["poco_session"].value.split(".",1)
        return int(expiry) > time.time() and secrets.compare_digest(browser_session(expiry), sig)
    except (ValueError, KeyError, CookieError):
        return False


def signed_in(redirect=False):
    from starlette.responses import RedirectResponse
    reply = RedirectResponse("/",status_code=303) if redirect else JSONResponse({"ok":True})
    expiry = str(int(time.time()) + 30*86400)
    reply.set_cookie("poco_session", expiry+"."+browser_session(expiry), secure=True, httponly=True,
                     samesite="strict", max_age=30*86400)
    reply.headers.update({"Cache-Control":"no-store","Referrer-Policy":"no-referrer"})
    return reply


async def browser_login(request):
    from starlette.responses import RedirectResponse
    if not home.GRANT.exists():
        return Response("Дом ещё не подключён владельцем",409,media_type="text/plain")
    nonce = secrets.token_urlsafe(32)
    reply = RedirectResponse(home.authorization_url(nonce),status_code=303)
    reply.set_cookie("poco_login",nonce,secure=True,httponly=True,samesite="lax",max_age=900)
    return reply


async def browser_exchange(request):
    return signed_in()


async def browser_pair(request):
    nonce = secrets.token_urlsafe(32)
    path = ha_nonce_file(nonce).with_suffix(".browser")
    path.touch(mode=0o600,exist_ok=False)
    return JSONResponse({"url":os.environ["POCO_URL"]+"/browser/enter?t="+nonce},headers={"Cache-Control":"no-store"})


async def browser_enter(request):
    path = ha_nonce_file(request.query_params.get("t","")).with_suffix(".browser")
    if not path.exists() or time.time()-path.stat().st_mtime > 90:
        from starlette.responses import RedirectResponse
        return RedirectResponse("/",status_code=303)
    path.unlink()
    return signed_in(redirect=True)


async def browser_info(request):
    return JSONResponse({"home":home.GRANT.exists()})


async def ha_start(request):
    now = time.time()
    for pending in STATE.glob("ha-link-*"):
        if now - pending.stat().st_mtime > 3600:
            pending.unlink(missing_ok=True)
    nonce = secrets.token_urlsafe(32)
    ha_nonce_file(nonce).touch(mode=0o600, exist_ok=False)
    return JSONResponse({"url": home.authorization_url(nonce)}, headers={"Cache-Control":"no-store"})


async def ha_callback(request):
    nonce = request.query_params.get("state", "")
    pending = ha_nonce_file(nonce)
    code = request.query_params.get("code")
    if code and nonce and secrets.compare_digest(request.cookies.get("poco_login",""),nonce):
        if await asyncio.to_thread(home.same_account,code):
            reply = signed_in(redirect=True)
            reply.delete_cookie("poco_login")
            return reply
        return Response("Требуется аккаунт владельца этого дома.",403,media_type="text/plain")
    if not pending.exists() or time.time() - pending.stat().st_mtime > 3600 or not code:
        return Response("Ссылка истекла. Откройте Подключение в Poco Assist.", 400, media_type="text/plain")
    pending.unlink()
    try:
        await asyncio.to_thread(home.link, code)
    except (ValueError, requests.RequestException, RuntimeError):
        return Response("Home Assistant не подтвердил доступ.", 403, media_type="text/plain")
    return signed_in(redirect=True)


for path in PUBLIC:
    service.router.routes.insert(0, Route(path, page, methods=["GET"]))
service.router.routes.insert(0, Route("/api/audio", audio, methods=["POST"]))
service.router.routes.insert(0, Route("/api/transcribe", audio, methods=["POST"]))
service.router.routes.insert(0, Route("/api/cancel/{key}", cancel, methods=["POST"]))
service.router.routes.insert(0, Route("/api/speech", tts, methods=["POST"]))
service.router.routes.insert(0, Route("/api/ha/link", ha_start, methods=["POST"]))
service.router.routes.insert(0, Route("/ha/callback", ha_callback, methods=["GET"]))
service.router.routes.insert(0, Route("/ha/login", browser_login, methods=["GET"]))
service.router.routes.insert(0, Route("/api/browser/session", browser_exchange, methods=["POST"]))
service.router.routes.insert(0, Route("/api/browser/me", browser_info, methods=["GET"]))
service.router.routes.insert(0, Route("/api/browser/pair", browser_pair, methods=["POST"]))
service.router.routes.insert(0, Route("/browser/enter", browser_enter, methods=["GET"]))


async def app(scope, receive, send):
    if scope["type"] == "http" and scope["path"] not in PUBLIC and scope["path"] not in {"/ha/callback","/ha/login","/browser/enter"}:
        headers = dict(scope["headers"])
        credential = headers.get(b"authorization", b"")
        allowed = secrets.compare_digest(credential, ("Bearer " + TOKEN).encode())
        mobile = os.getenv("POCO_MOBILE_TOKEN")
        if scope["path"].startswith("/api/cancel/") or scope["path"] in {"/api/audio", "/api/speech", "/api/message", "/api/message/stream", "/api/ha/link", "/api/browser/session","/api/browser/me"}:
            if mobile:
                allowed |= secrets.compare_digest(credential, ("Bearer " + mobile).encode())
            if headers.get(b"sec-fetch-site", b"same-origin") in {b"same-origin", b"none"}:
                allowed |= browser_ok(headers.get(b"cookie", b""))
        if not allowed:
            await JSONResponse({"error": "Требуется Bearer-токен"}, 401)(scope, receive, send)
            return
    await service(scope, receive, send)

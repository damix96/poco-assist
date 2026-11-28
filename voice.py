"""Local wake word -> full utterance -> STT -> shared session -> local playback."""
import base64
from collections import deque
from functools import cached_property
import io
import json
import logging
import os
from pathlib import Path
import queue
import re
import subprocess
import time
import wave
import uuid
import threading
import tempfile
from feedback import SPEAKER

import requests
from pocketsphinx import Vad


ROOT = Path(__file__).resolve().parent
ASSETS = ROOT / "assets"
RATE = 16000
FRAME = 960  # 30 ms of 16-bit mono PCM
log = logging.getLogger("poco.voice")


def wav_bytes(pcm):
    output = io.BytesIO()
    with wave.open(output, "wb") as f:
        f.setparams((1, 2, RATE, 0, "NONE", ""))
        f.writeframes(pcm)
    return output.getvalue()


class Speech:
    @cached_property
    def russian(self):
        from vosk import Model
        return Model(str(ASSETS / "vosk-model-small-ru-0.22"))

    def transcribe(self, pcm):
        if os.getenv("POCO_STT") == "gigaam":
            import numpy as np
            recognizer = self.giga
            stream = recognizer.create_stream()
            stream.accept_waveform(RATE, np.frombuffer(pcm, dtype="<i2").astype("float32") / 32768)
            recognizer.decode_stream(stream)
            return stream.result.text.strip()
        if os.getenv("POCO_STT", "vosk") == "whisper":
            response = requests.post("https://openrouter.ai/api/v1/audio/transcriptions",
                headers={"Authorization": "Bearer " + os.environ["OPENROUTER_API_KEY"]},
                json={"model": "openai/whisper-large-v3-turbo", "language": "ru",
                      "input_audio": {"format": "wav", "data": base64.b64encode(wav_bytes(pcm)).decode()}},
                timeout=(8, 60))
            response.raise_for_status()
            return response.json()["text"].strip()
        from vosk import KaldiRecognizer
        recognizer = KaldiRecognizer(self.russian, RATE)
        words = []
        for start in range(0, len(pcm), 8000):
            if recognizer.AcceptWaveform(pcm[start:start+8000]):
                words.append(json.loads(recognizer.Result())["text"])
        words.append(json.loads(recognizer.FinalResult())["text"])
        return " ".join(filter(None, words)).strip()

    @cached_property
    def giga(self):
        from sherpa_onnx import OfflineRecognizer
        directory = ASSETS / "sherpa-onnx-nemo-ctc-giga-am-v2-russian-2025-04-19"
        return OfflineRecognizer.from_nemo_ctc(str(directory / "model.int8.onnx"),
                                                str(directory / "tokens.txt"), num_threads=4)

    @cached_property
    def voice(self):
        from piper import PiperVoice
        return PiperVoice.load(str(ASSETS / "ru_RU-irina-medium.onnx"))

    def speak(self, text):
        speaker = StreamSpeaker(self)
        speaker.push(text)
        speaker.close()


class StreamSpeaker:
    """Streams Piper int16 PCM directly into a single paplay process, sentence by sentence."""

    def __init__(self, speech):
        self.speech = speech
        self._q = queue.Queue()
        self._started = False
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def push(self, text):
        clean = re.sub(r"[*_`#]+", "", text).strip()
        if clean:
            self._started = True
            self._q.put(clean)

    def _run(self):
        player = None
        try:
            while True:
                item = self._q.get()
                if item is None:
                    break
                voice = self.speech.voice
                if player is None:
                    sr = str(voice.config.sample_rate)
                    player = subprocess.Popen(
                        ["paplay", "--device", SPEAKER, "--raw", "--format=s16le",
                         "--rate=" + sr, "--channels=1", "--latency-msec=120"],
                        stdin=subprocess.PIPE,
                    )
                for chunk in voice.synthesize(item):
                    if player.stdin:
                        player.stdin.write(chunk.audio_int16_bytes)
                        player.stdin.flush()
        except Exception as exc:
            log.warning("StreamSpeaker failed: %s", exc)
        finally:
            if player is not None:
                try:
                    if player.stdin:
                        player.stdin.close()
                except OSError:
                    pass
                player.wait()

    def close(self):
        self._q.put(None)
        self._thread.join()


class TagStreamFilter:
    """Strips [ACT]/[SAY]/[ASK]/[BG] tags from streaming deltas and emits speakable chunks."""

    def __init__(self, emit):
        self.emit = emit
        self._raw = ""
        self._header_done = False
        self._is_bg = False
        self._stopped = False
        self._buf = ""

    def feed(self, delta):
        if self._stopped or not delta:
            return
        if not self._header_done:
            self._raw += delta
            stripped = self._raw.lstrip()
            if not stripped:
                return
            if stripped.startswith("["):
                if "]" not in stripped:
                    if len(stripped) > 12:
                        self._header_done = True
                        self._append(stripped)
                    return
                tag, _, rest = stripped.partition("]")
                self._header_done = True
                if tag == "[BG":
                    self._is_bg = True
                self._append(rest.lstrip())
            else:
                self._header_done = True
                self._append(stripped)
        else:
            self._append(delta)

    def _append(self, text):
        if not text or self._stopped:
            return
        if self._is_bg:
            self._buf += text
            if "[TASK]" in self._buf:
                before, _, _ = self._buf.partition("[TASK]")
                self._buf = ""
                self._stopped = True
                self._drain(before, final=True)
                return
            if len(self._buf) <= 6:
                return
            safe, self._buf = self._buf[:-6], self._buf[-6:]
            self._drain(safe, final=False)
        else:
            self._drain(text, final=False)

    def _drain(self, text, final=False):
        self._pending = getattr(self, "_pending", "") + text
        while True:
            m = re.search(r"([.!?…]+[\s\n]+|\n+)", self._pending)
            if m:
                piece = self._pending[:m.end()].strip()
                self._pending = self._pending[m.end():]
                if piece:
                    self.emit(piece)
                continue
            if len(self._pending) >= 60:
                m2 = re.search(r"([,;:]\s+)", self._pending[25:])
                if m2:
                    cut = 25 + m2.end()
                    piece = self._pending[:cut].strip()
                    self._pending = self._pending[cut:]
                    if piece:
                        self.emit(piece)
                    continue
            break
        if final:
            rem = self._pending.strip()
            self._pending = ""
            if rem:
                self.emit(rem)

    def flush(self):
        if self._stopped:
            return
        if not self._header_done and self._raw.strip():
            self._header_done = True
            self._append(self._raw.strip())
        if self._buf:
            leftover = self._buf
            self._buf = ""
            self._drain(leftover, final=True)
        else:
            self._drain("", final=True)



STOP_PHRASES = {"поко стоп", "пока стоп", "все остановись", "всё остановись"}


def confirms_stop(model, pcm):
    from vosk import KaldiRecognizer
    check = KaldiRecognizer(model, RATE)
    check.AcceptWaveform(pcm)
    words = json.loads(check.FinalResult()).get("text", "").split()
    return "стоп" in words or "остановись" in words


WAKE_GREETINGS = {"ассалам", "салам", "салям"}


class Listener:
    def __init__(self, russian=None):
        self.russian = russian
        self.vad = Vad(mode=2, sample_rate=RATE, frame_length=0.03)
        self.wake_vad = Vad(mode=3, sample_rate=RATE, frame_length=0.03)

    def phrase_detector(self):
        from vosk import KaldiRecognizer
        phrases = [
            "ассалам алейкум братан",
            "салам алейкум братан",
            "салям алейкум братан",
            "ассалам алейкум",
            "салам алейкум",
            "привет братан",
            "спасибо братан",
            "ладно братан",
            "давай братан",
            "[unk]",
        ]
        phrases.extend(sorted(STOP_PHRASES))
        detector = KaldiRecognizer(self.russian, RATE, json.dumps(phrases, ensure_ascii=False))
        detector.SetWords(True)
        return detector

    def _match_wake(self, words):
        for a, b, c in zip(words, words[1:], words[2:]):
            if a in WAKE_GREETINGS and b == "алейкум" and c == "братан":
                return True
        return False

    def confirm_wake(self, history):
        from vosk import KaldiRecognizer
        check = KaldiRecognizer(self.russian, RATE)
        check.AcceptWaveform(b"".join(history))
        words = json.loads(check.FinalResult()).get("text", "").split()
        return self._match_wake(words) or any(
            a in WAKE_GREETINGS | {"алейкум"} and b == "братан"
            for a, b in zip(words, words[1:])
        )

    def capture(self, stream, on_wake=None, on_frame=None):
        history = deque(maxlen=100)
        pre_roll = deque(maxlen=12)  # 360 ms pre-speech buffer so first syllable is never clipped
        phrase = self.phrase_detector() if self.russian is not None else None
        phrase_frames = 0
        in_speech = False
        hangover = 0
        speech_streak = 0
        while True:
            frame = stream.read(FRAME)
            if len(frame) != FRAME:
                raise EOFError("Микрофон отключился")
            history.append(frame)
            if phrase is None:
                continue
            speaking = self.wake_vad.is_speech(frame)
            if speaking:
                speech_streak += 1
                if in_speech or speech_streak >= 2:
                    hangover = 30  # ~0.9 s tail after speech stops
            else:
                speech_streak = 0
                if hangover > 0:
                    hangover -= 1
            if hangover == 0:
                if in_speech:
                    # Flush any final utterance from the speech burst, then reset detector
                    final_res = json.loads(phrase.FinalResult())
                    words = final_res.get("text", "").split()
                    if " ".join(words) in STOP_PHRASES and confirms_stop(self.russian, b"".join(history)):
                        from jobs import stop_all
                        stopped = stop_all()
                        log.info("Stopped %d background jobs", stopped)
                    elif self._match_wake(words):
                        items = final_res.get("result", [])
                        end_word = next((
                            c for a, b, c in zip(items, items[1:], items[2:])
                            if a["word"] in WAKE_GREETINGS and b["word"] == "алейкум" and c["word"] == "братан"
                        ), None)
                        if end_word and (end_word.get("conf", 0) >= 0.75 or self.confirm_wake(history)):
                            wake_source = "vosk/salam-bratan"
                            keep = max(1, phrase_frames - int(end_word["end"] / 0.03) + 1)
                            frames = list(history)[-keep:]
                            break
                    phrase = self.phrase_detector()
                    phrase_frames = 0
                    in_speech = False
                pre_roll.append(frame)
                continue

            if not in_speech:
                in_speech = True
                for prev in pre_roll:
                    phrase_frames += 1
                    phrase.AcceptWaveform(prev)
                pre_roll.clear()

            phrase_frames += 1
            final = phrase.AcceptWaveform(frame)
            result = json.loads(phrase.Result()) if final else {}
            if not final and phrase_frames % 6 == 0:
                result = json.loads(phrase.PartialResult())
            words = result.get("text", result.get("partial", "")).split()
            if final and " ".join(words) in STOP_PHRASES and confirms_stop(self.russian, b"".join(history)):
                from jobs import stop_all
                stopped = stop_all()
                log.info("Stopped %d background jobs", stopped)
                continue
            if self._match_wake(words):
                aligned = result if final else json.loads(phrase.FinalResult())
                items = aligned.get("result", [])
                end_word = next((
                    c for a, b, c in zip(items, items[1:], items[2:])
                    if a["word"] in WAKE_GREETINGS and b["word"] == "алейкум" and c["word"] == "братан"
                ), None)
                if end_word and (end_word.get("conf", 0) >= 0.75 or self.confirm_wake(history)):
                    wake_source = "vosk/salam-bratan"
                    # Include one frame of margin for a command spoken without a pause.
                    keep = max(1, phrase_frames - int(end_word["end"] / 0.03) + 1)
                    frames = list(history)[-keep:]
                    break
                phrase = self.phrase_detector()
                phrase_frames = 0
                in_speech = False
                hangover = 0
        log.info("Wake detected: %s", wake_source)
        if on_wake:
            on_wake()
        if on_frame:
            for frame in frames:
                on_frame(frame)
        return self.record_command(stream, frames, on_frame)

    def _trim_silence(self, frames):
        flags = [self.vad.is_speech(f) for f in frames]
        if sum(flags) < 3:
            return b"".join(frames)
        first = next(i for i, v in enumerate(flags) if v)
        last = len(flags) - 1 - next(i for i, v in enumerate(reversed(flags)) if v)
        pad = 8  # ~240 ms margin on each side
        return b"".join(frames[max(0, first - pad):min(len(frames), last + pad + 1)])

    def record_command(self, stream, frames, on_frame=None):
        # Keep the PCM even during the earcon: someone may speak over it.
        # Only speech outside the speaker's startup/chime window can end the turn early.
        start = time.monotonic()
        voiced = sum(self.vad.is_speech(f) for f in frames)
        quiet = 0
        for n in range(max(0, 1500 - len(frames))):
            frame = stream.read(FRAME)
            if len(frame) != FRAME:
                raise EOFError("Микрофон отключился")
            frames.append(frame)
            if on_frame:
                on_frame(frame)
            speaking = self.vad.is_speech(frame)
            elapsed = time.monotonic() - start
            if elapsed < 0.85 or n < 28:
                continue
            if speaking:
                voiced += 1
                quiet = 0
            else:
                quiet += 1
            if voiced >= 5 and quiet >= 40 and elapsed >= 3.0:
                return self._trim_silence(frames)
            if voiced < 5 and elapsed >= 6 and quiet >= 40:
                # A short command spoken over the chime may exist only in the PCM.
                return self._trim_silence(frames)
        return self._trim_silence(frames)

def watch_stop(model, finished, turn):
    """Recognize the interrupt phrase while the agent is thinking or speaking."""
    import select
    from vosk import KaldiRecognizer
    recognizer = KaldiRecognizer(model, RATE, json.dumps([*sorted(STOP_PHRASES), "[unk]"], ensure_ascii=False))
    recent = deque(maxlen=24)
    mic = subprocess.Popen(["parec", "--raw", "--format=s16le", "--channels=1", "--rate=16000",
                            "--latency-msec=80"], stdout=subprocess.PIPE, bufsize=0)
    try:
        while not finished.is_set():
            if not select.select([mic.stdout], [], [], .2)[0]:
                continue
            block = os.read(mic.stdout.fileno(), 3840)
            if not block:
                return
            recent.append(block)
            end = recognizer.AcceptWaveform(block)
            data = json.loads(recognizer.Result() if end else recognizer.PartialResult())
            words = data.get("text", data.get("partial", "")).split()
            if any(" ".join(pair) in STOP_PHRASES for pair in zip(words, words[1:])):
                if not confirms_stop(model, b"".join(recent)):
                    continue
                if not finished.is_set():
                    from status import interrupt_voice
                    interrupt_voice(turn, stop_jobs=True)
                return
    finally:
        mic.terminate()
        mic.wait()
        mic.stdout.close()


def main():
    from status import VoiceStatus
    from feedback import Feedback
    from vosk import KaldiRecognizer
    logging.basicConfig(level=logging.INFO)
    speech = Speech()
    status = VoiceStatus()
    status.show("loading")
    feedback = Feedback()
    listener = Listener(speech.russian)
    russian = speech.russian if os.getenv("POCO_STT", "vosk") == "vosk" else None
    recognizer = None
    segments = []
    preview_time = 0

    def wake():
        nonlocal recognizer
        segments.clear()
        feedback.play("listen")
        log.info("Start cue requested")
        status.show("listen")
        if russian is not None:
            recognizer = KaldiRecognizer(russian, RATE)

    def update(frame):
        nonlocal preview_time
        if recognizer is not None:
            if recognizer.AcceptWaveform(frame):
                segments.append(json.loads(recognizer.Result())["text"])
            if time.monotonic() - preview_time > 0.3:
                preview_time = time.monotonic()
                partial = json.loads(recognizer.PartialResult()).get("partial", "")
                status.text = " ".join(filter(None, [*segments, partial]))
        status.level(frame)

    follow_up = False
    while True:
        status.show("idle")
        recognizer = None
        # Close input during the response. The speaker cannot wake Poco itself.
        mic = subprocess.Popen(["parec", "--raw", "--format=s16le", "--rate=16000",
                                "--channels=1", "--latency-msec=180"], stdout=subprocess.PIPE)
        try:
            if follow_up:
                follow_up = False
                wake()
                pcm = listener.record_command(mic.stdout, [], update)
            else:
                pcm = listener.capture(mic.stdout, wake, update)
        finally:
            mic.terminate()
            mic.wait()
            mic.stdout.close()
        feedback.play("done")
        log.info("End cue requested; captured %.2f seconds", len(pcm) / (2 * RATE))
        if not pcm:
            time.sleep(1)
            continue
        try:
            stt_start = time.monotonic()
            status.show("stt", status.text)
            if os.getenv("POCO_STT") == "gigaam":
                response = requests.post(os.environ["POCO_URL"]+"/api/transcribe",
                    data=pcm, headers={"Authorization":"Bearer "+os.environ["POCO_TOKEN"],
                                       "Content-Type":"application/octet-stream"},
                    verify=str(ROOT/"state/cert.pem"), timeout=(3, 60))
                if response.status_code == 422:
                    log.info("No transcript after %.2fs", time.monotonic() - stt_start)
                    continue
                response.raise_for_status()
                text = response.json()["text"]
            elif recognizer is None:
                text = speech.transcribe(pcm)
            else:
                segments.append(json.loads(recognizer.FinalResult())["text"])
                text = " ".join(filter(None, segments)).strip()
            if not text:
                log.info("No transcript; returning to idle")
                time.sleep(1)
                continue
            if text.casefold().strip(" .,!?:") in {"поко", "пока", "око", "окей поко", "окей пока"}:
                continue
            log.info("STT %.2fs", time.monotonic() - stt_start)
            turn = str(uuid.uuid4())
            status.turn = turn
            status.show("agent", text)
            finished = threading.Event()
            watcher = threading.Thread(target=watch_stop, args=(speech.russian, finished, turn), daemon=True)
            watcher.start()
            try:
                agent_start = time.monotonic()
                response = requests.post(
                    os.environ["POCO_URL"] + "/api/message",
                    headers={"Authorization": "Bearer " + os.environ["POCO_TOKEN"], "X-Turn-ID": turn},
                    json={"text": text, "speak": True},
                    verify=str(ROOT / "state/cert.pem"),
                    timeout=(5, 330),
                )
                if response.status_code == 409:
                    pass
                elif response.status_code == 429:
                    status.show("error")
                    speech.speak("У модели закончился лимит.")
                else:
                    response.raise_for_status()
                    reply = response.json()
                    follow_up = reply.get("text", "").rstrip().endswith("?")
                log.info("Voice turn %.2fs; follow-up=%s", time.monotonic() - agent_start, follow_up)
            finally:
                finished.set()
                watcher.join(timeout=1)
                status.turn = ""
        except Exception as exc:
            log.warning("Voice request failed: %s", type(exc).__name__)
            status.show("error")
            time.sleep(3)
            continue
        log.info("Voice reply played")
        if not follow_up:
            time.sleep(1.5)


if __name__ == "__main__":
    main()

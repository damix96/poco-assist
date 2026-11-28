"use strict";
const byId = id => document.getElementById(id);
const talk = byId("talk"), statusText = byId("status");
const shared = new URLSearchParams(location.hash.slice(1)).get("key");
if (shared) history.replaceState(null, "", location.pathname);
async function connect() {
  talk.disabled = true;
  try {
    const previous = shared || localStorage.getItem("poco-access");
    if (previous) {
      const r = await fetch("/api/browser/session", {method:"POST", headers:{Authorization:"Bearer " + previous}});
      if (r.ok) localStorage.removeItem("poco-access");
    }
    const r = await fetch("/api/browser/me");
    if (r.status === 401) {
      byId("login").hidden = false; statusText.textContent = "Войдите в свой дом"; return;
    }
    if (!r.ok) throw new Error("Хаб пока недоступен");
    talk.disabled = false;
  } catch (err) { statusText.textContent = err.message; }
}
void connect();
let context, stream, node, recording = false, busy = false, chunks, samples, quiet, spoken;
let playback;
let turnId, controller;
byId("stop").onclick = () => {
  if (!controller) return;
  controller.abort();
  if (playback) { try { playback.stop(); } catch (_) {} }
  if (recording) {
    recording = false; releaseMic(); chunks = []; busy = false;
    talk.disabled = false; talk.textContent = "Говорить";
  }
  if (turnId) void post("/api/cancel/" + turnId, "application/json", "{}").catch(() => {});
  byId("stop").hidden = true; statusText.textContent = "Прервано";
};
function cue(start, end) {
  const osc = context.createOscillator(), gain = context.createGain(), t = context.currentTime;
  osc.frequency.setValueAtTime(start, t); osc.frequency.linearRampToValueAtTime(end, t + .14);
  gain.gain.setValueAtTime(0, t); gain.gain.linearRampToValueAtTime(.10, t+.025);
  gain.gain.linearRampToValueAtTime(0, t+.14);
  osc.connect(gain); gain.connect(context.destination); osc.start(t); osc.stop(t+.14);
}

async function post(path, type, body, options = {}) {
  const response = await fetch(path, {method: "POST", headers: {
    "Content-Type": type,
    ...(options.id ? {"X-Turn-ID": options.id} : {})}, body, signal: options.signal});
  if (!response.ok) {
    if (response.status === 401) byId("login").hidden = false;
    const data = await response.json().catch(() => ({}));
    throw new Error(data.error || "Ошибка сервера: " + response.status);
  }
  return response;
}

function releaseMic() {
  stream?.getTracks().forEach(track => track.stop());
  stream = null;
  node?.disconnect();
  node = null;
}

async function send() {
  const signal = controller.signal;
  releaseMic();
  cue(720, 430);
  byId("volume").value = 0;
  try {
    const limit = Math.min(samples, Math.floor(context.sampleRate * 45));
    const offline = new OfflineAudioContext(1, Math.floor(limit * 16000 / context.sampleRate), 16000);
    const buffer = context.createBuffer(1, limit, context.sampleRate);
    let offset = 0;
    for (const chunk of chunks) {
      const remaining = limit - offset;
      if (!remaining) break;
      const slice = chunk.subarray(0, remaining);
      buffer.copyToChannel(slice, 0, offset);
      offset += slice.length;
    }
    const source = offline.createBufferSource();
    source.buffer = buffer; source.connect(offline.destination); source.start();
    const floats = (await offline.startRendering()).getChannelData(0);
    const bytes = new DataView(new ArrayBuffer(floats.length * 2));
    floats.forEach((x, i) => bytes.setInt16(i * 2, Math.round(Math.max(-1, Math.min(1, x)) * 32767), true));
    statusText.textContent = "Жду ответ…";
    const result = await (await post("/api/audio", "application/octet-stream", bytes.buffer, {signal, id:turnId})).json();
    byId("heard").textContent = result.transcript;
    byId("answer").textContent = result.text;
    statusText.textContent = "Ответ получен";
    if (byId("aloud").checked) {
      statusText.textContent = "Озвучивает Piper · Ирина";
      // Split at Unicode code points so each Piper call stays bounded.
      const parts = Array.from(result.text);
      for (let i = 0; i < parts.length; i += 1800) {
        const response = await post("/api/speech", "text/plain;charset=utf-8", parts.slice(i,i+1800).join(""), {signal});
        playback = context.createBufferSource();
        playback.buffer = await context.decodeAudioData(await response.arrayBuffer());
        signal.throwIfAborted();
        playback.connect(context.destination);
        await new Promise(resolve => { playback.onended = resolve; playback.start(); });
      }
      statusText.textContent = signal.aborted ? "Прервано" : "Готов к записи";
    }
  } catch (err) { statusText.textContent = signal.aborted ? "Прервано" : err.message; }
  finally {
    busy = false; chunks = []; talk.disabled = false; talk.textContent = "Говорить";
    byId("stop").hidden = true;
  }
}

function finish() {
  if (!recording) return;
  recording = false; busy = true; talk.disabled = true;
  node.port.postMessage("flush");
}

talk.onclick = async () => {
  if (recording) { finish(); return; }
  if (busy) return;
  busy = true; talk.disabled = true;
  try {
    if (!navigator.mediaDevices?.getUserMedia) throw new Error("Для микрофона требуется доверенное HTTPS-соединение.");
    context ||= new AudioContext();
    await context.resume();
    stream = await navigator.mediaDevices.getUserMedia({audio: {channelCount: 1, echoCancellation: true}});
    await context.audioWorklet.addModule("/capture.js");
    const input = context.createMediaStreamSource(stream);
    node = new AudioWorkletNode(context, "poco-capture");
    input.connect(node); node.connect(context.destination);
    chunks = []; samples = 0; quiet = 0; spoken = 0; recording = true; busy = false;
    turnId = crypto.randomUUID(); controller = new AbortController(); byId("stop").hidden = false;
    talk.disabled = false; talk.textContent = "Завершить запись"; statusText.textContent = "Слушаю…";
    cue(520, 830);
    byId("heard").textContent = ""; byId("answer").textContent = "";
    node.port.onmessage = ({data}) => {
      if (data === null) { void send(); return; }
      chunks.push(data); samples += data.length;
      const rms = Math.sqrt(data.reduce((sum, v) => sum + v*v, 0) / (data.length || 1));
      byId("volume").value = Math.min(1, rms * 8);
      if (rms > 0.012) { spoken += data.length; quiet = 0; } else quiet += data.length;
      if (samples >= context.sampleRate * 45 ||
          (spoken > context.sampleRate * 0.18 && quiet > context.sampleRate * 1.3)) finish();
    };
  } catch (err) {
    releaseMic(); busy = false; talk.disabled = false; statusText.textContent = err.message;
  }
};
window.addEventListener("pagehide", releaseMic);

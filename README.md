# poco-assist

Локальный голосовой и текстовый AI-ассистент с постоянной сессией, HTTPS/MCP API, фоновыми агентами и интеграцией с Home Assistant. Создан для работы на смартфоне **POCO F1 (Mobian Linux)**, но работает на любом Linux-хосте с Python 3, PipeWire и systemd.

> **English summary:** `poco-assist` is a self-hosted voice & text AI assistant hub for Linux (built for POCO F1 running Mobian, portable to any Linux host). It provides a persistent `agy` CLI (`stream-json`) conversation exposed over authenticated HTTPS and MCP, ultra-low-CPU local voice wake-word & STT/TTS (`PocketSphinx VAD` gate `<0.5%` idle CPU + `Vosk` / `GigaAM` + `Piper`), non-blocking systemd timers (`remind.py`), isolated background agent jobs (`agent_jobs.py`), a browser voice client, and optional POCO F1 hardware plugins (`f1_audio.py`, `poco-gui.sh`, `poco-photo.sh`).

### Связанные проекты экосистемы

- **[poco-f1-home-server](https://github.com/damix96/poco-f1-home-server)** — превращение POCO F1 (Mobian) в автономный домашний сервер: лимит зарядки, мониторинг батареи, Wi-Fi watchdog, камеры, Home Assistant.
- **[poco-telegram](https://github.com/damix96/poco-telegram)** — Telegram-интерфейс и MCP-сервер с интерактивными карточками, кнопками, медиа-галереями и Mini App для живого видео.

---

## Архитектура

| Компонент | Файл | Назначение |
|---|---|---|
| **HTTPS + MCP хаб** | `assistant.py` | Постоянный процесс `agy` (`--input-format stream-json --output-format stream-json`), автокомпактизация контекста (`/compact`), сериализация ходов, потоковая озвучка (`StreamSpeaker` + `SentenceStream`), веб-интерфейс (`web/`), Bearer-токен и Home Assistant OAuth-сессия браузера. |
| **Голосовой демон** | `voice.py` | Локальный захват микрофона через PipeWire (`parec`, 16 кГц mono). **VAD-шлюз на PocketSphinx** держит нагрузку CPU в простое **< 0.5%** (Vosk просыпается только при наличии речи). Поддержка STT: локальный **GigaAM v2 int8** (`sherpa-onnx`), **Vosk RU** или облачный **Whisper** (OpenRouter). Озвучка — локальный **Piper TTS** (`ru_RU-irina-medium.onnx`). Голосовое прерывание («Поко, стоп»). |
| **Фоновые агенты** | `agent_jobs.py` | Изолированные многошаговые и периодические задачи на однократных таймерах `systemd-run --user`. У каждой задачи своя сессия `agy`, алиасы моделей (`--model neon\|fast\|...`), живой мониторинг (`status`), уведомление об ошибках в `poco-telegram`. |
| **Таймеры и напоминания** | `remind.py` | Неблокирующие напоминания на `systemd-run --user`: `say` (озвучка через `/api/announce` с 0 расхода LLM) и `ask` (однократное пробуждение основной сессии через `/api/message`). |
| **Home Assistant OAuth/MCP** | `home.py` | Авторизация браузера через аккаунт владельца Home Assistant и локальный MCP-сервер для управления устройствами. |
| **Клиенты и статус** | `control.py`, `status.py`, `client.py`, `web/*` | GTK4-окно чата и управления микрофоном, уведомления Phosh/D-Bus с уровнем громкости, stdio MCP-мост `client.py`, мобильный веб-интерфейс (`web/index.html`). |
| **Плагины POCO F1 (опц.)** | `f1_audio.py`, `poco-gui.sh`, `poco-photo.sh` | Маршрутизация нижнего микрофона `xiaomi,beryllium` (`SLIM TX0 / DEC0 / ADC3`, безопасно пропускается на других устройствах), переключение headless-режима (`greetd`/Phosh), съёмка фото с основной и фронтальной камер через `libcamerasrc`. |

### Основные HTTP / MCP эндпоинты (`assistant.py`)

- `POST /api/message` — отправить текстовый запрос в общую сессию (`{"text": "...", "speak": false}`).
- `POST /api/message/stream` — потоковый NDJSON-ответ (`delta`, `tool`, `done`).
- `POST /api/announce` — прямая локальная озвучка через Piper без вызова LLM.
- `POST /api/audio` / `POST /api/transcribe` — распознавание PCM s16le 16 кГц mono (+ опциональный ответ ассистента).
- `POST /api/speech` — синтез речи (WAV) через Piper для веб- и мобильных клиентов.
- `POST /api/cancel/{key}` — прерывание активной реплики по `X-Turn-ID`.
- `GET /api/metrics` — счётчик токенов контекста, число ходов и компактизаций.
- `POST /mcp` — Streamable HTTP MCP-сервер с инструментом `ask(text)`.
- `GET /` — веб-интерфейс голосового клиента (`web/index.html`).

---

## Быстрый старт

### Требования

- Linux (Debian/Mobian ARM64 или x86_64) с `python3`, `systemd --user`, `openssl`, `curl`, `unzip`.
- Установленный и авторизованный CLI **`agy`** (по умолчанию ожидается в `~/.local/bin/agy`, путь настраивается через `POCO_AGY_BIN`).
- Для голосового демона (`voice.py`): PipeWire/PulseAudio (`parec`, `paplay`).

### 1. Клонирование и настройка

```bash
git clone https://github.com/damix96/poco-assist.git ~/poco-assist
cd ~/poco-assist
```

Скопируйте пример системных инструкций в рабочую папку агента и отредактируйте под себя:

```bash
mkdir -p workspace state
cp AGENTS.example.md workspace/AGENTS.md
```

### 2. Установка зависимостей, моделей и systemd-юнитов

Для развёртывания с автогенерацией токенов, самоподписанного TLS-сертификата и скачиванием локальных моделей STT/TTS (`Vosk`, `GigaAM v2 int8`, `Piper Irina`):

```bash
POCO_IP=192.168.1.50 ./install.sh
```

Либо вручную настройте `state/service.env` на основе [`.env.example`](.env.example):

```bash
cp .env.example state/service.env
chmod 600 state/service.env
# Отредактируйте POCO_TOKEN, POCO_HOST, POCO_URL и др.
```

Установите пользовательские systemd-юниты:

```bash
mkdir -p ~/.config/systemd/user
install -m 644 units/poco-assist.service units/poco-voice.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now poco-assist.service
```

Голосовой демон включается отдельно (или из GTK-окна `control.py`):

```bash
systemctl --user enable --now poco-voice.service
```

Для работы сервисов без активного входа пользователя включите linger:

```bash
loginctl enable-linger "$USER"
```

### 3. Проверка

```bash
source state/service.env
curl -sS --cacert state/cert.pem \
  -H "Authorization: Bearer $POCO_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"text":"Привет! Проверь связь."}' \
  "$POCO_URL/api/message"
```

---

## Фоновые агенты и напоминания

```bash
# Простое напоминание (0 квоты LLM)
python3 ~/poco-assist/remind.py say 300 "Выключи плиту"

# Разовая отложенная проверка с пробуждением ассистента
python3 ~/poco-assist/remind.py ask 600 "Проверь, завершилась ли стирка"

# Изолированный фоновый агент (разовый или периодический)
python3 ~/poco-assist/agent_jobs.py start cve-watch --model fast \
  "Раз в 4 часа проверяй критические CVE для Linux/nginx; при появлении новых шли короткую сводку."

# Статус, возобновление и остановка
python3 ~/poco-assist/agent_jobs.py status
python3 ~/poco-assist/agent_jobs.py stop cve-watch
python3 ~/poco-assist/jobs.py stop-all
```

---

## Опциональные скрипты для POCO F1

- `f1_audio.py` — автоматически вызывается из `units/poco-voice.service` (`ExecStartPre` / `ExecStopPost`). На `xiaomi,beryllium` переключает маршрут нижнего микрофона на рабочий `SLIM TX0 -> DEC0 -> ADC3` и восстанавливает микшер при остановке; на других устройствах ничего не делает.
- `poco-gui.sh` — переключение графической оболочки (`greetd` / Phrog / Phoc) для экономии батареи в headless-режиме:
  ```bash
  sudo install -m 755 poco-gui.sh /usr/local/bin/poco-gui
  poco-gui off   # headless-режим
  poco-gui on    # вернуть экран блокировки
  ```
- `poco-photo.sh` — съёмка JPEG с задней (IMX363) и фронтальной (S5K3T1) камер POCO F1 через `gstreamer` + `libcamerasrc`:
  ```bash
  sudo install -m 755 poco-photo.sh /usr/local/bin/poco-photo
  poco-photo back
  poco-photo front
  poco-photo both
  ```

---

## Безопасность

- Все секреты, токены, TLS-ключи, OAuth-гранты Home Assistant и история чата хранятся исключительно в `state/` и `.private/` (исключены в `.gitignore`).
- Службы запускаются с `UMask=0077`.
- Браузерная авторизация использует подписанную `HttpOnly; Secure; SameSite=Strict` cookie и проверку аккаунта владельца через Home Assistant.

## Лицензия

[MIT](LICENSE)

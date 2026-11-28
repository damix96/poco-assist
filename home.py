"""Private Home Assistant OAuth grant and local MCP tools for OpenCode."""
import json
import os
import re
import secrets
import time
from pathlib import Path
from urllib.parse import urlencode

import requests

STATE = Path(__file__).resolve().parent / "state"
GRANT = STATE / "ha-grant.json"
ORIGIN = os.environ.get("HA_URL", "http://127.0.0.1:8123").rstrip("/")
WS_ORIGIN = ORIGIN.replace("https://", "wss://", 1).replace("http://", "ws://", 1)


def authorization_url(nonce):
    client = os.environ["POCO_URL"] + "/"
    return "http://" + os.environ["POCO_HOST"] + ":8123/auth/authorize?" + urlencode({
        "client_id": client, "redirect_uri": client + "ha/callback",
        "response_type": "code", "state": nonce})


def token(fields):
    r = requests.post(ORIGIN + "/auth/token", data={"client_id": os.environ["POCO_URL"] + "/", **fields}, timeout=10)
    if not r.ok:
        raise RuntimeError("Home Assistant отклонил авторизацию")
    return r.json()


def link(code):
    grant = token({"grant_type": "authorization_code", "code": code})
    # Verify identity/access before replacing an existing grant.
    r = requests.get(ORIGIN + "/api/", headers={"Authorization": "Bearer "+grant["access_token"]}, timeout=6)
    r.raise_for_status()
    temp = GRANT.with_suffix("." + secrets.token_hex(8))
    with os.fdopen(os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as f:
        json.dump({"refresh_token": grant["refresh_token"]}, f)
    temp.replace(GRANT)


def account_id(access):
    from websockets.sync.client import connect
    with connect(WS_ORIGIN + "/api/websocket", open_timeout=6) as ws:
        ws.recv(timeout=6)
        ws.send(json.dumps({"type":"auth","access_token":access}))
        if json.loads(ws.recv(timeout=6)).get("type") != "auth_ok":
            raise ValueError("Home Assistant отказал во входе")
        ws.send(json.dumps({"id":1,"type":"auth/current_user"}))
        return json.loads(ws.recv(timeout=6))["result"]["id"]


def same_account(code):
    visitor = token({"grant_type":"authorization_code","code":code})
    try:
        owner = token({"grant_type":"refresh_token", **json.loads(GRANT.read_text())})
        return account_id(visitor["access_token"]) == account_id(owner["access_token"])
    finally:
        requests.post(ORIGIN+"/auth/token",data={"action":"revoke","token":visitor["refresh_token"]},timeout=6)


def serve():
    from mcp.server.mcpserver import MCPServer
    server = MCPServer("Home Assistant")
    session = requests.Session()
    expires = 0
    last_grant = 0

    def authorize():
        nonlocal expires, last_grant
        if not GRANT.exists():
            raise ValueError("Нужен вход в Home Assistant через Подключение в Poco Assist.")
        version = GRANT.stat().st_mtime_ns
        if time.monotonic() >= expires or version != last_grant:
            grant = token({"grant_type":"refresh_token", **json.loads(GRANT.read_text())})
            session.headers["Authorization"] = "Bearer " + grant["access_token"]
            expires = time.monotonic() + max(0, grant["expires_in"] - 60)
            last_grant = version
    def api(method, path, **kwargs):
        nonlocal expires
        authorize()
        response = session.request(method, ORIGIN + path, timeout=20, **kwargs)
        if response.status_code == 401:
            expires = 0
        response.raise_for_status()
        return response.json()

    @server.tool()
    def devices(query: str = "") -> list[dict]:
        """Прочитать актуальные состояния устройств HA. Поиск по части имени или entity_id."""
        matches = []
        for row in api("GET", "/api/states"):
            name = row["attributes"].get("friendly_name", "")
            if query.casefold() in (name+" "+row["entity_id"]).casefold():
                item = {"id":row["entity_id"], "name":name, "state":row["state"]}
                if row["entity_id"].startswith("light."):
                    item.update({k:v for k,v in row["attributes"].items() if k in {
                        "supported_color_modes", "color_mode", "rgb_color", "brightness",
                        "color_temp_kelvin", "min_color_temp_kelvin", "max_color_temp_kelvin"}})
                matches.append(item)
        return matches

    @server.tool()
    def set_light_power(entity_id: str, on: bool) -> dict:
        """Включить или выключить выбранный светильник по точному id из devices('light.')."""
        if not re.fullmatch(r"light\.[a-z0-9_]+", entity_id) or entity_id == "light.all":
            raise ValueError("Нужен ID одного светильника")
        path = "/api/states/" + entity_id
        before = api("GET", path)
        if before["state"] in {"unknown", "unavailable"}:
            raise ValueError("Светильник недоступен")
        expected = "on" if on else "off"
        state = before["state"]
        if state != expected:
            api("POST", "/api/services/light/turn_" + expected, json={"entity_id":entity_id})
            for attempt in range(4):
                if attempt:
                    time.sleep(0.4)
                state = api("GET", path)["state"]
                if state == expected:
                    break
        return {"entity_id":entity_id, "state":state, "confirmed":state == expected}

    @server.tool()
    def set_light_color(entity_id: str, red: int, green: int, blue: int) -> dict:
        """Задать цвет выбранного светильника тремя каналами RGB 0–255. Яркость сохраняет Home Assistant."""
        if not re.fullmatch(r"light\.[a-z0-9_]+", entity_id) or entity_id == "light.all":
            raise ValueError("Нужен ID одного светильника")
        rgb = [red, green, blue]
        if any(not 0 <= c <= 255 for c in rgb) or max(rgb) == 0:
            raise ValueError("Укажи видимый цвет RGB с каналами 0–255")
        rgb = [round(c * 255 / max(rgb)) for c in rgb]
        path = "/api/states/" + entity_id
        before = api("GET", path)
        if "rgb" not in before["attributes"].get("supported_color_modes", []):
            raise ValueError("Светильник не объявил поддержку режима RGB")
        if before["state"] in {"unavailable", "unknown"}:
            raise ValueError("Светильник недоступен")
        api("POST", "/api/services/light/turn_on", json={"entity_id":entity_id, "rgb_color":rgb})
        for attempt in range(6):
            if attempt:
                time.sleep(0.5)
            row = api("GET", path)
            attrs = row["attributes"]
            actual = attrs.get("rgb_color") or []
            confirmed = (row["state"] == "on" and attrs.get("color_mode") == "rgb"
                         and len(actual) == 3 and all(abs(a-b) <= 4 for a,b in zip(actual, rgb)))
            if confirmed:
                break
        return {"entity_id":entity_id, "requested_rgb":rgb, "actual_rgb":actual, "confirmed":confirmed}

    @server.tool()
    def entity(entity_id: str) -> dict:
        """Прочитать состояние и все атрибуты выбранной сущности, включая доступные режимы и пределы."""
        if not re.fullmatch(r"[a-z0-9_]+\.[a-z0-9_]+", entity_id):
            raise ValueError("Нужен точный entity_id")
        return api("GET", "/api/states/" + entity_id)

    @server.tool()
    def actions(domain: str = "", service: str = "") -> dict:
        """Без аргументов — домены HA; с доменом — действия; с доменом и действием — поля и цели."""
        catalog = {row["domain"]: row["services"] for row in api("GET", "/api/services")}
        if not domain:
            return {"domains": sorted(catalog)}
        available = catalog[domain]
        if not service:
            return {"actions": sorted(available)}
        return available[service]

    @server.tool()
    def call_action(domain: str, service: str, data: dict, target: dict | None = None) -> dict:
        """Выполнить запрошенное действие HA напрямую. data — параметры; target — адресат по схеме actions."""
        schema = actions(domain, service)
        if not service or not domain:
            raise ValueError("Нужны домен и действие")
        message = {"domain": domain, "service": service, "service_data": data}
        if target is not None:
            message["target"] = target
        if "response" in schema:
            message["return_response"] = True
        return ws_request("call_service", message)

    @server.tool()
    def ws_request(command: str, fields: dict) -> dict:
        """Однократный запрос к локальному WebSocket API Home Assistant от имени владельца.
        Например, config/area_registry/list с {} возвращает комнаты. Для действий приборов используй call_action.
        Подписки на события требуют длительного соединения и здесь не поддерживаются.
        """
        if "type" in fields or "id" in fields:
            raise ValueError("type и id формируются автоматически")
        from websockets.sync.client import connect
        authorize()
        message = {"id": 1, "type": command, **fields}
        with connect(WS_ORIGIN + "/api/websocket", open_timeout=5) as ws:
            ws.recv(timeout=5)
            ws.send(json.dumps({"type":"auth", "access_token":session.headers["Authorization"][7:]}))
            if json.loads(ws.recv(timeout=5)).get("type") != "auth_ok":
                raise ValueError("Home Assistant отказал во входе")
            ws.send(json.dumps(message))
            try:
                return json.loads(ws.recv(timeout=15))
            except (TimeoutError, ConnectionError) as exc:
                raise RuntimeError("Исход действия неизвестен. Проверь состояние, не повторяй автоматически.") from exc

    server.run()


if __name__ == "__main__":
    serve()

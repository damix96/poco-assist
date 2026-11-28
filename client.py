"""Local stdio MCP bridge. Uses only Python's standard library."""
import json
from pathlib import Path
import ssl
import sys
import urllib.error
import urllib.request


PRIVATE = Path(__file__).resolve().parent / ".private"


def main():
    config = json.loads((PRIVATE / "client.json").read_text(encoding="utf-8-sig"))
    tls = ssl.create_default_context(cafile=str(PRIVATE / "cert.pem"))
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    for line in sys.stdin:
        request = None
        try:
            request = json.loads(line)
            headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                       "Authorization": "Bearer " + config["token"]}
            message = urllib.request.Request(config["url"] + "/mcp", headers=headers, data=line.encode())
            with urllib.request.urlopen(message, context=tls, timeout=360) as response:
                body = response.read()
            if body:
                print(json.dumps(json.loads(body), ensure_ascii=False), flush=True)
        except (OSError, ValueError) as exc:
            if isinstance(request, dict) and "id" in request:
                print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "error": {
                    "code": -32000, "message": f"POCO Assist transport: {exc}"}}), flush=True)


if __name__ == "__main__":
    main()

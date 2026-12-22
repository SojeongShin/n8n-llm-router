"""n8n Gemini 노드가 보내는 요청을 기록만 하는 확인용 서버.

- 받은 요청(경로, 쿼리, 헤더, 본문)을 requests.jsonl에 한 줄씩 남긴다. API 키 값은 가린다.
- 진짜 Gemini는 부르지 않는다. 고정된 가짜 응답만 돌려준다.
- 표준 라이브러리만 쓴다.

실행: python3 probe_server.py [포트]   (기본 8000)
n8n(Docker) credential Host: http://host.docker.internal:8000
"""
import json
import sys
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit, parse_qs

LOG = Path(__file__).with_name("requests.jsonl")
SECRET_HEADERS = {"x-goog-api-key", "authorization"}

FAKE_TEXT = "probe 응답입니다. 라우터 확인용 가짜 응답이라 내용은 없습니다."
MODELS = ["gemini-3.5-flash-lite", "gemini-3-flash-preview"]


def mask(value: str) -> str:
    return f"<{len(value)}자, 끝 {value[-4:]}>" if len(value) > 4 else "<가림>"


def fake_generate_response() -> dict:
    return {
        "candidates": [{
            "content": {"role": "model", "parts": [{"text": FAKE_TEXT}]},
            "finishReason": "STOP",
            "index": 0,
        }],
        "usageMetadata": {"promptTokenCount": 0, "candidatesTokenCount": 0, "totalTokenCount": 0},
        "modelVersion": "probe",
    }


def tool_call_response(body: dict):
    """도구가 선언됐고 아직 도구 결과(functionResponse)가 없으면, 첫 도구를 부르는 가짜 응답을 만든다.
    이렇게 해야 n8n이 도구 결과를 담아 보내는 두 번째 요청의 모양까지 볼 수 있다."""
    if not isinstance(body, dict):
        return None
    decls = [d for t in body.get("tools") or [] for d in t.get("functionDeclarations") or []]
    if not decls:
        return None
    for c in body.get("contents") or []:
        if any("functionResponse" in p for p in c.get("parts") or []):
            return None
    fn = decls[0]
    props = ((fn.get("parameters") or {}).get("properties")) or {}
    sample = '{"po_no":"PO-TEST","cancel_qty":10}'
    args = {k: (sample if (v or {}).get("type", "").lower() == "string" else 1) for k, v in props.items()}
    return {
        "candidates": [{
            "content": {"role": "model", "parts": [{"functionCall": {"name": fn["name"], "args": args}}]},
            "finishReason": "STOP",
            "index": 0,
        }],
        "usageMetadata": {"promptTokenCount": 0, "candidatesTokenCount": 0, "totalTokenCount": 0},
        "modelVersion": "probe",
    }


def models_response() -> dict:
    return {"models": [{
        "name": f"models/{m}",
        "displayName": f"{m} (probe)",
        "supportedGenerationMethods": ["generateContent", "streamGenerateContent", "countTokens"],
        "inputTokenLimit": 1048576,
        "outputTokenLimit": 65536,
    } for m in MODELS]}


class Handler(BaseHTTPRequestHandler):
    def _record(self, body_raw: bytes):
        parts = urlsplit(self.path)
        query = parse_qs(parts.query)
        if "key" in query:
            query["key"] = [mask(v) for v in query["key"]]
        headers = {k: (mask(v) if k.lower() in SECRET_HEADERS else v) for k, v in self.headers.items()}
        try:
            body = json.loads(body_raw) if body_raw else None
        except ValueError:
            body = body_raw.decode("utf-8", "replace")
        entry = {
            "time": datetime.now().isoformat(timespec="seconds"),
            "method": self.command,
            "path": parts.path,
            "query": query,
            "headers": headers,
            "body": body,
        }
        with LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        print(f"[{entry['time']}] {self.command} {parts.path} ({len(body_raw)} bytes)", flush=True)
        return parts.path, query

    def _send_json(self, obj: dict, status: int = 200):
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path, _ = self._record(b"")
        if path == "/healthz":
            return self._send_json({"ok": True})
        if path.endswith("/models"):
            return self._send_json(models_response())
        self._send_json({"error": {"code": 404, "message": f"probe: {path} 없음"}}, 404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body_raw = self.rfile.read(length) if length else b""
        path, query = self._record(body_raw)
        try:
            body = json.loads(body_raw) if body_raw else {}
        except ValueError:
            body = {}
        reply = tool_call_response(body) or fake_generate_response()
        if path.endswith(":streamGenerateContent"):
            chunk = json.dumps(reply, ensure_ascii=False)
            if query.get("alt") == ["sse"]:
                data = f"data: {chunk}\r\n\r\n".encode()
                ctype = "text/event-stream"
            else:
                data = f"[{chunk}]".encode()
                ctype = "application/json; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if path.endswith(":generateContent"):
            return self._send_json(reply)
        if path.endswith(":countTokens"):
            return self._send_json({"totalTokens": 0})
        self._send_json({"error": {"code": 404, "message": f"probe: {path} 없음"}}, 404)

    def log_message(self, *args):
        pass  # 기본 접근 로그는 끈다 (위 print로 충분)


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
    print(f"probe 서버 시작: 127.0.0.1:{port}, 기록 파일 {LOG}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()

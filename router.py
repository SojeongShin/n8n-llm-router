"""단종 재고 에이전트용 LLM 라우터 (첫 버전).

n8n의 Gemini 노드가 보내는 요청을 Gemini 형식 그대로 받아서
  1) 라우터 키로 클라이언트(워크플로·작업)를 확인하고
  2) router.yaml에 정한 모델로 경로의 모델 이름을 바꿔 끼우고
  3) 진짜 Gemini 키로 바꿔 Gemini에 넘기고 (본문은 손대지 않음)
  4) 호출마다 결과를 logs/calls.jsonl에 한 줄씩 남긴다.

실행: python3 router.py            (기본 127.0.0.1:8000)
설정: router.yaml (모델·작업, 요청마다 파일이 바뀌었는지 보고 다시 읽음)
비밀: .env (GEMINI_API_KEY), keys.local.yaml (라우터 키 → 클라이언트)
"""

import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import defaultdict
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "router.yaml"
KEYS_PATH = ROOT / "keys.local.yaml"
ENV_PATH = ROOT / ".env"
LOG_PATH = ROOT / "logs" / "calls.jsonl"

MODEL_PATH_RE = re.compile(r"^(/v1beta/models/)([^/:]+)(:[A-Za-z]+)$")
FORMAT_TOOL = "format_final_json_response"
CHAIN_FORMAT_HINT = "You must format your output as a JSON value"


# ---------------------------------------------------------------- 설정 읽기

def load_env(path):
    env = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


class Settings:
    """router.yaml / keys.local.yaml / .env 를 읽고, 파일이 바뀌면 다시 읽는다."""

    def __init__(self):
        self._lock = threading.Lock()
        self._mtimes = {}
        self.config = {}
        self.keys = {}
        self.env = {}
        self.reload(force=True)

    def _mtime(self, p):
        return p.stat().st_mtime if p.exists() else None

    def reload(self, force=False):
        paths = (CONFIG_PATH, KEYS_PATH, ENV_PATH)
        now = {p: self._mtime(p) for p in paths}
        if not force and now == self._mtimes:
            return False
        with self._lock:
            try:
                config = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
                keys = {}
                if KEYS_PATH.exists():
                    keys = (yaml.safe_load(KEYS_PATH.read_text(encoding="utf-8")) or {}).get("keys", {}) or {}
                env = load_env(ENV_PATH)
            except Exception as e:  # 잘못 고친 설정은 버리고 이전 설정을 유지
                print(f"[router] 설정 다시 읽기 실패, 이전 설정 유지: {e}", file=sys.stderr)
                self._mtimes = now
                return False
            self.config, self.keys, self.env = config, keys, env
            self._mtimes = now
        print(f"[router] 설정 읽음: 작업 {len(self.config.get('tasks', {}))}개, "
              f"키 {len(self.keys)}개, Gemini 키 {'있음' if self.gemini_key else '없음'}", file=sys.stderr)
        return True

    @property
    def gemini_key(self):
        return self.env.get("GEMINI_API_KEY") or os.environ.get("GEMINI_API_KEY", "")

    @property
    def upstream(self):
        return (os.environ.get("ROUTER_UPSTREAM")
                or self.config.get("upstream", {}).get("base_url")
                or "https://generativelanguage.googleapis.com").rstrip("/")

    @property
    def timeout(self):
        return float(self.config.get("upstream", {}).get("timeout_sec", 120))

    def client_for(self, router_key):
        return self.keys.get(router_key)

    def task(self, name):
        return (self.config.get("tasks") or {}).get(name) or {}

    def model_info(self, model_id):
        for alias, m in (self.config.get("models") or {}).items():
            if alias == model_id or m.get("id") == model_id:
                return alias, m
        return None, {}


SETTINGS = Settings()


# ---------------------------------------------------------------- 판정·기록

def mask(key):
    if not key:
        return ""
    return f"<{len(key)}자, 끝 {key[-4:]}>"


def classify(status, err):
    if err == "timeout":
        return "timeout"
    if err:
        return "network"
    if status == 429:
        return "rate_limit"
    if status >= 500:
        return "upstream_5xx"
    if status >= 400:
        return "client_4xx"
    return None


def conversation_id(body):
    """한 에이전트 실행의 여러 호출을 묶는 값. 첫 사용자 메시지와 시스템 프롬프트로 만든다."""
    try:
        first = body["contents"][0]
        sysi = body.get("systemInstruction") or {}
        raw = json.dumps([sysi, first], ensure_ascii=False, sort_keys=True)
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]
    except Exception:
        return None


def strip_fence(text):
    t = text.strip()
    m = re.match(r"^```(?:json)?\s*(.*?)\s*```$", t, re.S)
    return m.group(1) if m else t


def judge_format(req, resp):
    """출력 형식 판정.
    agent: format_final_json_response 도구로 답했는지 / chain: 응답 글자가 JSON으로 읽히는지.
    반환: (mode, step, format_ok)  step = final | tool_call | None
    """
    tools = [f.get("name") for t in (req.get("tools") or []) for f in (t.get("functionDeclarations") or [])]
    parts = []
    try:
        parts = resp["candidates"][0]["content"]["parts"] or []
    except Exception:
        pass
    calls = [p["functionCall"].get("name") for p in parts if "functionCall" in p]
    text = "".join(p.get("text", "") for p in parts if "text" in p and not p.get("thought"))

    if FORMAT_TOOL in tools:
        if FORMAT_TOOL in calls:
            return "agent", "final", True
        if calls:
            return "agent", "tool_call", None  # 중간 도구 호출: 형식 판정 대상 아님
        return "agent", "final", False  # 도구 없이 글로 답함 → n8n 파서가 거부
    if tools:
        return "agent_no_parser", "tool_call" if calls else "final", None

    prompt = json.dumps(req.get("contents") or [], ensure_ascii=False)
    if CHAIN_FORMAT_HINT in prompt:
        try:
            json.loads(strip_fence(text))
            return "chain", "final", True
        except Exception:
            return "chain", "final", False
    return "plain", "final", None


def usage_of(resp):
    u = resp.get("usageMetadata") or {}
    return {
        "prompt_tokens": u.get("promptTokenCount"),
        "output_tokens": u.get("candidatesTokenCount"),
        "thought_tokens": u.get("thoughtsTokenCount"),
        "cached_tokens": u.get("cachedContentTokenCount"),
        "total_tokens": u.get("totalTokenCount"),
    }


def cost_of(usage, model_cfg):
    price = model_cfg.get("price_per_1m") or {}
    pin, pout = price.get("input"), price.get("output")
    if pin is None or pout is None or usage.get("prompt_tokens") is None:
        return None
    pcache = price.get("cached", pin)
    cached = usage.get("cached_tokens") or 0  # promptTokenCount에 포함된 캐시 읽기분
    fresh = max(usage["prompt_tokens"] - cached, 0)
    out = (usage.get("output_tokens") or 0) + (usage.get("thought_tokens") or 0)  # 생각 토큰은 출력 단가
    return round((fresh * pin + cached * pcache + out * pout) / 1_000_000, 8)


_log_lock = threading.Lock()


def write_log(rec):
    LOG_PATH.parent.mkdir(exist_ok=True)
    with _log_lock, LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def read_logs(limit=2000):
    if not LOG_PATH.exists():
        return []
    lines = LOG_PATH.read_text(encoding="utf-8").splitlines()[-limit:]
    out = []
    for l in lines:
        try:
            out.append(json.loads(l))
        except Exception:
            pass
    return out


TOKEN_FIELDS = ("prompt_tokens", "output_tokens", "thought_tokens", "cached_tokens", "total_tokens")
GROUP_FIELDS = {
    "client": lambda r: r.get("client"),
    "task": lambda r: r.get("task"),
    "model": lambda r: r.get("routed_model"),
    "conversation": lambda r: r.get("conversation_id"),  # 한 에이전트 실행 (도구 왕복 포함)
    "day": lambda r: (r.get("ts") or "")[:10],
}


def stats(window_min=None, by=("client", "task", "model")):
    """by: client, task, model, conversation, day 중 골라 쉼표로 묶는다."""
    rows = read_logs()
    if window_min:
        cutoff = time.time() - window_min * 60
        rows = [r for r in rows if r.get("ts_epoch", 0) >= cutoff]
    by = [b for b in by if b in GROUP_FIELDS] or ["client", "task", "model"]

    def new():
        return {"calls": 0, "errors": 0, "format_fail": 0, "latency_ms": [],
                **{f: 0 for f in TOKEN_FIELDS}, "cost_usd": 0.0, "cost_known": True}

    agg = defaultdict(new)
    total = new()
    for r in rows:
        k = " | ".join(str(GROUP_FIELDS[b](r)) for b in by)
        for a in (agg[k], total):
            a["calls"] += 1
            a["errors"] += 1 if r.get("error") else 0
            a["format_fail"] += 1 if r.get("format_ok") is False else 0
            if r.get("latency_ms") is not None:
                a["latency_ms"].append(r["latency_ms"])
            for f in TOKEN_FIELDS:
                a[f] += r.get(f) or 0  # 비어 있으면 0 (예: 생각 토큰이 없는 응답)
            if r.get("status") == 200 and r.get("cost_usd") is None:
                a["cost_known"] = False  # 가격이 없는 모델이 섞이면 비용 합계는 믿을 수 없음
            a["cost_usd"] += r.get("cost_usd") or 0

    def finish(a):
        lat = sorted(a.pop("latency_ms"))
        a["p50_ms"] = lat[len(lat) // 2] if lat else None
        a["p95_ms"] = lat[min(len(lat) - 1, int(len(lat) * 0.95))] if lat else None
        a["error_rate"] = round(a["errors"] / a["calls"], 3) if a["calls"] else None
        a["cost_usd"] = round(a["cost_usd"], 6) if a.pop("cost_known") else None
        return a

    return {"window_min": window_min, "group_by": by, "rows": len(rows),
            "total": finish(total), "groups": {k: finish(a) for k, a in agg.items()}}


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "llm-router/0.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("[router] " + (fmt % args) + "\n")

    def _send(self, status, body, ctype="application/json; charset=utf-8", extra=None):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _error(self, status, message, reason):
        # Gemini 오류 형식을 흉내 내어 n8n이 읽을 수 있게 한다.
        self._send(status, {"error": {"code": status, "message": f"[router] {message}", "status": reason}})

    def do_GET(self):
        SETTINGS.reload()
        path = self.path.split("?", 1)[0]
        if path == "/healthz":
            return self._send(200, {"ok": True, "gemini_key": bool(SETTINGS.gemini_key),
                                     "upstream": SETTINGS.upstream, "clients": len(SETTINGS.keys)})
        if path == "/stats":
            q = dict(p.split("=", 1) for p in self.path.split("?", 1)[1].split("&") if "=" in p) if "?" in self.path else {}
            w = float(q["window_min"]) if "window_min" in q else None
            by = q["by"].split(",") if q.get("by") else ("client", "task", "model")
            return self._send(200, stats(w, by))
        if path.endswith("/models"):
            models = [{"name": f"models/{m.get('id', a)}", "supportedGenerationMethods": ["generateContent"]}
                      for a, m in (SETTINGS.config.get("models") or {}).items()]
            return self._send(200, {"models": models})
        self._error(404, f"지원하지 않는 경로: {path}", "NOT_FOUND")

    def do_POST(self):
        SETTINGS.reload()
        t0 = time.time()
        rid = uuid.uuid4().hex[:12]
        path, _, query = self.path.partition("?")
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""

        m = MODEL_PATH_RE.match(path)
        if not m:
            return self._error(404, f"지원하지 않는 경로: {path}", "NOT_FOUND")
        prefix, requested_model, method = m.groups()
        if method not in (":generateContent", ":countTokens"):
            return self._error(400, f"{method}은 아직 지원하지 않음 (n8n은 generateContent만 씀)", "UNIMPLEMENTED")

        router_key = self.headers.get("x-goog-api-key") or ""
        client = SETTINGS.client_for(router_key)
        base = {"ts": datetime.now().isoformat(timespec="seconds"), "ts_epoch": round(t0, 3),
                "request_id": rid, "method": method.lstrip(":"), "requested_model": requested_model}
        if not client:
            write_log({**base, "client": None, "router_key": mask(router_key), "status": 401, "error": "unknown_key"})
            return self._error(401, "등록되지 않은 라우터 키", "UNAUTHENTICATED")
        if client.get("disabled"):
            write_log({**base, "client": client.get("name"), "status": 403, "error": "key_disabled"})
            return self._error(403, f"꺼진 키: {client.get('name')}", "PERMISSION_DENIED")

        task_name = client.get("task", "default")
        task = SETTINGS.task(task_name) or SETTINGS.task("default")
        routed_alias = task.get("model")
        alias, model_cfg = SETTINGS.model_info(routed_alias) if routed_alias else SETTINGS.model_info(requested_model)
        routed_model = model_cfg.get("id") or routed_alias or requested_model

        try:
            body = json.loads(raw or b"{}")
        except Exception:
            body = {}

        gkey = SETTINGS.gemini_key
        if not gkey and "googleapis.com" in SETTINGS.upstream:
            write_log({**base, "client": client.get("name"), "task": task_name, "routed_model": routed_model,
                       "status": 503, "error": "no_gemini_key"})
            return self._error(503, ".env에 GEMINI_API_KEY가 없음", "UNAVAILABLE")

        url = f"{SETTINGS.upstream}{prefix}{routed_model}{method}" + (f"?{query}" if query else "")
        req = urllib.request.Request(url, data=raw, method="POST", headers={
            "Content-Type": "application/json",
            "x-goog-api-key": gkey,
            "x-goog-api-client": self.headers.get("x-goog-api-client", "llm-router/0.1"),
        })

        status, resp_bytes, err = None, b"", None
        try:
            with urllib.request.urlopen(req, timeout=SETTINGS.timeout) as r:
                status, resp_bytes = r.status, r.read()
        except urllib.error.HTTPError as e:
            status, resp_bytes = e.code, e.read()
        except TimeoutError:
            err = "timeout"
        except urllib.error.URLError as e:
            err = "timeout" if "timed out" in str(e.reason) else "network"
        except Exception:
            err = "network"
        latency = int((time.time() - t0) * 1000)

        resp = {}
        try:
            resp = json.loads(resp_bytes or b"{}")
        except Exception:
            pass

        rec = {**base, "client": client.get("name"), "task": task_name,
               "routed_model": routed_model, "model_alias": alias,
               "conversation_id": conversation_id(body), "status": status or 0,
               "latency_ms": latency, "error": classify(status or 0, err)}
        if method == ":generateContent" and status == 200:
            mode, step, fok = judge_format(body, resp)
            usage = usage_of(resp)
            fin = None
            try:
                fin = resp["candidates"][0].get("finishReason")
            except Exception:
                pass
            rec.update({"mode": mode, "step": step, "format_ok": fok, "finish_reason": fin,
                        **usage, "cost_usd": cost_of(usage, model_cfg)})
        elif status and status >= 400:
            rec["upstream_error"] = (resp.get("error") or {}).get("message", "")[:300]
        write_log(rec)

        if err:
            return self._error(504 if err == "timeout" else 502, f"Gemini 호출 실패: {err}",
                               "DEADLINE_EXCEEDED" if err == "timeout" else "UNAVAILABLE")
        self._send(status, resp_bytes, extra={"x-router-request-id": rid, "x-router-model": routed_model})


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else int(SETTINGS.config.get("server", {}).get("port", 8000))
    host = SETTINGS.config.get("server", {}).get("host", "127.0.0.1")
    srv = ThreadingHTTPServer((host, port), Handler)
    print(f"[router] http://{host}:{port} → {SETTINGS.upstream}", file=sys.stderr)
    srv.serve_forever()


if __name__ == "__main__":
    main()

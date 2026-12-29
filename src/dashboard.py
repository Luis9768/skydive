"""Local usage dashboard: `python -m src.dashboard` -> http://127.0.0.1:8765

Reads `.skydive_metrics.db` (written by src.telemetry) and serves one self-contained page
(no internet, no CDN). Binds to localhost only.
"""

import argparse
import json
import statistics
import threading
import webbrowser
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

from src import telemetry

SOURCE_LABELS = {"visao": "Visão (cliques)", "voz": "Voz (Live)", "zoom": "Zoom de mira"}
ERROR_LABELS = {
    "503": "503 · Google sobrecarregado",
    "504": "504 · Google demorou demais",
    "429": "429 · Limite de uso",
    "400": "400 · Pedido recusado",
    "404": "404 · Modelo indisponível",
    "500": "500 · Erro interno do Google",
    "timeout": "Sem resposta (timeout)",
    "json": "Resposta inválida",
}
TOOL_LABELS = {
    "execute_computer_task": "Tarefa visual",
    "quick_action": "Ação rápida (atalho/janela/rolagem)",
    "browser_navigate": "Abrir site",
    "open_app_or_url": "Abrir app",
    "system_volume": "Volume",
    "stop_current_task": "Parar",
    "confirm_pending_action": "Confirmar/recusar",
}


def _pct(values: list[float], q: float) -> Optional[float]:
    if not values:
        return None
    vs = sorted(values)
    k = max(0, min(len(vs) - 1, round(q * (len(vs) - 1))))
    return float(vs[k])


def _range_start(rng: str, now: datetime) -> tuple[float, str, int]:
    """(since_ts, bucket unit, bucket count)"""
    if rng == "hoje":
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        return start.timestamp(), "hour", now.hour + 1
    if rng == "7d":
        start = (now - timedelta(days=6)).replace(hour=0, minute=0, second=0, microsecond=0)
        return start.timestamp(), "day", 7
    if rng == "30d":
        start = (now - timedelta(days=29)).replace(hour=0, minute=0, second=0, microsecond=0)
        return start.timestamp(), "day", 30
    start = (now - timedelta(hours=23)).replace(minute=0, second=0, microsecond=0)
    return start.timestamp(), "hour", 24


def build_stats(rng: str = "24h", db_path: Optional[Path] = None, now: Optional[datetime] = None) -> dict[str, Any]:
    now = now or datetime.now()
    since, unit, count = _range_start(rng, now)
    conn = telemetry.connect(db_path)
    conn.row_factory = lambda c, r: {d[0]: r[i] for i, d in enumerate(c.description)}
    try:
        calls = conn.execute("SELECT * FROM api_calls WHERE ts >= ? ORDER BY ts", (since,)).fetchall()
        tasks = conn.execute("SELECT * FROM tasks WHERE ts_start >= ? ORDER BY ts_start DESC", (since,)).fetchall()
        tools = conn.execute("SELECT * FROM voice_tools WHERE ts >= ? ORDER BY ts", (since,)).fetchall()
    finally:
        conn.close()

    # ---- buckets
    start_dt = datetime.fromtimestamp(since)
    step = timedelta(hours=1) if unit == "hour" else timedelta(days=1)
    buckets = []
    for i in range(count):
        b0 = start_dt + i * step
        buckets.append(
            {
                "label": b0.strftime("%H:00") if unit == "hour" else b0.strftime("%d/%m"),
                "t0": b0.timestamp(),
                "t1": (b0 + step).timestamp(),
                "tokens": {"visao": 0, "voz": 0, "zoom": 0},
                "tin": 0,
                "tout": 0,
                "cost": 0.0,
                "lat": [],
                "calls": 0,
                "errors": 0,
            }
        )

    def _bucket(ts: float) -> Optional[dict[str, Any]]:
        idx = int((ts - since) // step.total_seconds())
        return buckets[idx] if 0 <= idx < len(buckets) else None

    by_model: dict[str, dict[str, Any]] = {}
    errors: dict[str, int] = {}
    cost_parts: dict[str, float] = {}
    total_tokens = 0
    total_cost = 0.0
    tok_in = tok_out = 0
    cost_in = cost_out = 0.0
    by_source: dict[str, dict[str, Any]] = {}
    active_days: set[str] = set()
    vision_lat: list[float] = []
    google_calls = 0
    google_errors = 0
    for c in calls:
        tok = int(c["total"] or 0)
        total_tokens += tok
        total_cost += float(c["cost_usd"] or 0)
        # Input = what Jarvis sends (screen, audio, instructions, conversation so far);
        # output = what the model writes back, including its reasoning (billed as output).
        p = telemetry.pricing().get(c["model"], {})
        tin = int((c["in_text"] or 0) + (c["in_image"] or 0) + (c["in_audio"] or 0))
        tout = int((c["out_text"] or 0) + (c["out_audio"] or 0) + (c["thinking"] or 0))
        cin = (
            (c["in_text"] or 0) * p.get("in_text", 0)
            + (c["in_image"] or 0) * p.get("in_image", 0)
            + (c["in_audio"] or 0) * p.get("in_audio", 0)
        ) / 1_000_000
        cout = (
            ((c["out_text"] or 0) + (c["thinking"] or 0)) * p.get("out_text", 0)
            + (c["out_audio"] or 0) * p.get("out_audio", 0)
        ) / 1_000_000
        tok_in += tin
        tok_out += tout
        cost_in += cin
        cost_out += cout
        if tin or tout:
            active_days.add(datetime.fromtimestamp(c["ts"]).strftime("%Y-%m-%d"))
        src = by_source.setdefault(
            c["source"], {"source": SOURCE_LABELS.get(c["source"], c["source"]), "tin": 0, "tout": 0, "cin": 0.0, "cout": 0.0, "n": 0}
        )
        src["tin"] += tin
        src["tout"] += tout
        src["cin"] += cin
        src["cout"] += cout
        src["n"] += 1
        b = _bucket(c["ts"])
        if b:
            b["tokens"][c["source"]] = b["tokens"].get(c["source"], 0) + tok
            b["tin"] += tin
            b["tout"] += tout
            b["cost"] += float(c["cost_usd"] or 0)
        m = by_model.setdefault(
            c["model"],
            {"model": c["model"], "calls": 0, "ok": 0, "lat": [], "tokens": 0, "tin": 0, "tout": 0, "cost": 0.0, "sources": set()},
        )
        m["tokens"] += tok
        m["tin"] += tin
        m["tout"] += tout
        m["cost"] += float(c["cost_usd"] or 0)
        m["sources"].add(c["source"])
        # Price split: where does the money go?
        parts = {
            "Entrada: texto e contexto": (c["in_text"] or 0) * p.get("in_text", 0),
            "Entrada: imagens da tela": (c["in_image"] or 0) * p.get("in_image", 0),
            "Entrada: áudio do microfone": (c["in_audio"] or 0) * p.get("in_audio", 0),
            "Saída: texto e raciocínio": ((c["out_text"] or 0) + (c["thinking"] or 0)) * p.get("out_text", 0),
            "Saída: áudio gerado pela voz": (c["out_audio"] or 0) * p.get("out_audio", 0),
        }
        for k, v in parts.items():
            key = f"{SOURCE_LABELS.get(c['source'], c['source'])} — {k}"
            if v:
                cost_parts[key] = cost_parts.get(key, 0.0) + v / 1_000_000
        if c["source"] == "voz":
            m["calls"] += 1
            m["ok"] += 1
            continue  # Live usage rows are billed turns, not request/response calls
        google_calls += 1
        m["calls"] += 1
        if b:
            b["calls"] += 1
        if c["ok"]:
            m["ok"] += 1
            if c["latency_ms"] is not None:
                m["lat"].append(c["latency_ms"])
                if b:
                    b["lat"].append(c["latency_ms"])
                if c["source"] == "visao":
                    vision_lat.append(c["latency_ms"])
        else:
            google_errors += 1
            if b:
                b["errors"] += 1
            code = str(c["error_code"] or "erro")
            errors[code] = errors.get(code, 0) + 1

    models_out = []
    for m in sorted(by_model.values(), key=lambda x: -x["tokens"]):
        models_out.append(
            {
                "model": m["model"],
                "sources": ", ".join(SOURCE_LABELS.get(s, s) for s in sorted(m["sources"])),
                "calls": m["calls"],
                "ok_pct": round(100 * m["ok"] / m["calls"], 1) if m["calls"] else None,
                "p50": _pct(m["lat"], 0.5),
                "p95": _pct(m["lat"], 0.95),
                "tokens": m["tokens"],
                "tokens_in": m["tin"],
                "tokens_out": m["tout"],
                "cost": round(m["cost"], 4),
                "priced": m["model"] in telemetry.pricing(),
            }
        )

    tool_stats: dict[str, dict[str, Any]] = {}
    for t in tools:
        ts = tool_stats.setdefault(t["tool"], {"tool": TOOL_LABELS.get(t["tool"], t["tool"]), "n": 0, "ok": 0, "cancelled": 0, "lat": []})
        ts["n"] += 1
        ts["ok"] += int(t["ok"] or 0)
        ts["cancelled"] += int(t["cancelled"] or 0)
        ts["lat"].append(t["latency_ms"] or 0)
    tools_out = [
        {
            "tool": v["tool"],
            "n": v["n"],
            "ok_pct": round(100 * v["ok"] / v["n"], 1) if v["n"] else None,
            "cancelled": v["cancelled"],
            "p50": _pct(v["lat"], 0.5),
        }
        for v in sorted(tool_stats.values(), key=lambda x: -x["n"])
    ]

    finished = [t for t in tasks if t["ts_end"]]
    ok_tasks = [t for t in finished if t["success"]]
    durations = [t["ts_end"] - t["ts_start"] for t in ok_tasks]
    tasks_out = [
        {
            "when": datetime.fromtimestamp(t["ts_start"]).strftime("%d/%m %H:%M:%S"),
            "origin": t["origin"],
            "goal": t["goal"],
            "steps": t["steps"],
            "seconds": round(t["ts_end"] - t["ts_start"], 1) if t["ts_end"] else None,
            "status": "andamento" if not t["ts_end"] else ("ok" if t["success"] else ("cancelada" if t["exit_code"] == 130 else "falhou")),
            "summary": t["summary"],
        }
        for t in tasks[:25]
    ]

    return {
        "range": rng,
        "generated_at": now.strftime("%d/%m/%Y %H:%M:%S"),
        "kpi": {
            "tokens": total_tokens,
            "tokens_in": tok_in,
            "tokens_out": tok_out,
            "cost_in": round(cost_in, 4),
            "cost_out": round(cost_out, 4),
            "cost_usd": round(total_cost, 4),
            "active_days": len(active_days),
            "cost_per_active_day": round(total_cost / len(active_days), 4) if active_days else None,
            "cost_per_voice_command": round(
                sum(v["cin"] + v["cout"] for k, v in by_source.items() if k == "voz") / len(tools), 5
            ) if tools else None,
            "google_calls": google_calls,
            "error_pct": round(100 * google_errors / google_calls, 1) if google_calls else None,
            "vision_p50": _pct(vision_lat, 0.5),
            "vision_p95": _pct(vision_lat, 0.95),
            "tasks": len(finished),
            "tasks_ok_pct": round(100 * len(ok_tasks) / len(finished), 1) if finished else None,
            "task_median_s": round(statistics.median(durations), 1) if durations else None,
            "voice_commands": len(tools),
            "voice_turns": sum(1 for c in calls if c["source"] == "voz"),
        },
        "series": [
            {
                "label": b["label"],
                "visao": b["tokens"]["visao"],
                "voz": b["tokens"]["voz"],
                "zoom": b["tokens"]["zoom"],
                "tin": b["tin"],
                "tout": b["tout"],
                "cost": round(b["cost"], 5),
                "p50": _pct(b["lat"], 0.5),
                "p95": _pct(b["lat"], 0.95),
                "calls": b["calls"],
                "errors": b["errors"],
            }
            for b in buckets
        ],
        "errors": [
            {"code": k, "label": ERROR_LABELS.get(k, k), "n": v} for k, v in sorted(errors.items(), key=lambda x: -x[1])
        ],
        "cost_parts": [
            {"label": k, "usd": round(v, 5)} for k, v in sorted(cost_parts.items(), key=lambda x: -x[1])[:8]
        ],
        "by_source": [
            {
                "source": v["source"],
                "calls": v["n"],
                "tokens_in": v["tin"],
                "tokens_out": v["tout"],
                "cost_in": round(v["cin"], 4),
                "cost_out": round(v["cout"], 4),
                "cost": round(v["cin"] + v["cout"], 4),
            }
            for v in sorted(by_source.values(), key=lambda x: -(x["cin"] + x["cout"]))
        ],
        "models": models_out,
        "tools": tools_out,
        "tasks": tasks_out,
    }


PAGE = Path(__file__).with_name("dashboard.html")


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args: Any) -> None:  # quiet console
        return

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        url = urlparse(self.path)
        if url.path == "/api/stats":
            rng = parse_qs(url.query).get("range", ["24h"])[0]
            if rng not in {"hoje", "24h", "7d", "30d"}:
                rng = "24h"
            try:
                body = json.dumps(build_stats(rng), ensure_ascii=False).encode("utf-8")
                self._send(200, body, "application/json; charset=utf-8")
            except Exception as exc:
                self._send(500, json.dumps({"error": str(exc)}).encode("utf-8"), "application/json")
            return
        if url.path in ("/", "/index.html"):
            self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            return
        self._send(404, b"not found", "text/plain")


def serve(port: int = 8765, open_browser: bool = True) -> None:
    server = None
    for p in range(port, port + 10):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", p), _Handler)
            break
        except OSError:
            continue
    if server is None:
        raise SystemExit("Nenhuma porta livre entre 8765 e 8774.")
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"Painel do Jarvis em {url}  (Ctrl+C para fechar)")
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Painel local de consumo do Jarvis")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args()
    serve(a.port, not a.no_browser)

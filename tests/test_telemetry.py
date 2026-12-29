"""Telemetry + dashboard aggregation (uses the tmp metrics DB from conftest)."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src import telemetry
from src.dashboard import build_stats


def _mod(name: str, n: int) -> SimpleNamespace:
    return SimpleNamespace(modality=SimpleNamespace(value=name), token_count=n)


def test_usage_counts_live_splits_modalities_and_bills_rest_as_text() -> None:
    u = SimpleNamespace(
        prompt_token_count=2567, response_token_count=101, total_token_count=2668, thoughts_token_count=None,
        prompt_tokens_details=[_mod("TEXT", 2095), _mod("AUDIO", 201)],
        response_tokens_details=[_mod("AUDIO", 101)],
    )
    c = telemetry.usage_counts(u)
    assert c["in_audio"] == 201 and c["in_text"] == 2567 - 201 and c["out_audio"] == 101 and c["out_text"] == 0
    cost = telemetry.estimate_cost("gemini-3.1-flash-live-preview", c)
    expected = (2366 * 0.75 + 201 * 3.00 + 101 * 12.00) / 1e6
    assert abs(cost - expected) < 1e-12


def test_record_and_build_stats_end_to_end() -> None:
    vision_usage = SimpleNamespace(
        prompt_token_count=1500, candidates_token_count=80, thoughts_token_count=20, total_token_count=1600,
        prompt_tokens_details=[_mod("TEXT", 300), _mod("IMAGE", 1200)], candidates_tokens_details=None,
    )
    tid = telemetry.start_task("abrir calculadora", "voz")
    telemetry.record_call("visao", "gemini-3.5-flash-lite", True, 2100, vision_usage)
    telemetry.record_call("visao", "gemini-3.5-flash-lite", False, 300, None, "503")
    telemetry.end_task(tid, True, 0, 3, "ok")
    telemetry.record_tool("quick_action", True, 450, detail="keys=['ctrl','t']")
    stats = build_stats("24h", now=datetime.now())
    k = stats["kpi"]
    assert k["tokens"] == 1600 and k["google_calls"] == 2 and k["error_pct"] == 50.0
    assert k["vision_p50"] == 2100 and k["tasks"] == 1 and k["tasks_ok_pct"] == 100.0
    assert stats["errors"][0]["code"] == "503"
    assert stats["tasks"][0]["status"] == "ok" and stats["tools"][0]["n"] == 1
    assert sum(s["visao"] for s in stats["series"]) == 1600
    assert any("imagens da tela" in p["label"] for p in stats["cost_parts"])
    # input vs output: 1500 in; 80 out + 20 reasoning (billed as output)
    assert k["tokens_in"] == 1500 and k["tokens_out"] == 100
    price = telemetry.pricing()["gemini-3.5-flash-lite"]
    assert abs(k["cost_in"] - round(1500 * price["in_text"] / 1e6, 4)) < 1e-9
    assert abs(k["cost_in"] + k["cost_out"] - k["cost_usd"]) < 1e-3
    assert k["active_days"] == 1 and k["cost_per_active_day"] == k["cost_usd"]
    vis = stats["by_source"][0]
    assert vis["tokens_in"] == 1500 and vis["tokens_out"] == 100 and vis["calls"] == 2
    assert stats["models"][0]["tokens_in"] == 1500 and sum(s["tout"] for s in stats["series"]) == 100


def test_agent_records_each_attempt() -> None:
    import src.agent as ag
    from src.models import AgentAction
    from src.screen import ScreenFrame

    usage = SimpleNamespace(prompt_token_count=10, candidates_token_count=5, total_token_count=15)
    client = MagicMock()
    client.models.generate_content.side_effect = [
        ag.errors.APIError(503, {"error": {"code": 503, "message": "busy", "status": "UNAVAILABLE"}}),
        SimpleNamespace(parsed=AgentAction(thought="x", action="wait"), text=None, usage_metadata=usage),
    ]
    agent = ag.ComputerUseAgent(model="primary", client=client)
    with patch.object(ag, "FALLBACK_MODELS", ("backup",)), patch.object(telemetry, "record_call") as rec:
        agent.next_action(goal="g", frame=ScreenFrame(image_bytes=b"x", width=1, height=1, left=0, top=0), step_number=1, max_steps=2)
    calls = [(c.args[0], c.args[1], c.args[2]) for c in rec.call_args_list]
    assert calls == [("visao", "primary", False), ("visao", "backup", True)]

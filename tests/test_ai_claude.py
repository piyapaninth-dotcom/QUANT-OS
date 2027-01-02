"""The Claude provider and the paid report route. No network: every reply comes from a local stand-in."""
import json

import httpx2
import pytest
from anthropic import DefaultHttpxClient
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine

from tests.conftest import migrate
from tests.test_ai_research import CTX, reply
from tests.test_candle_api import add
from tradeplat.ai.research import AI_MODEL, ClaudeProvider, FakeProvider, ReportRejected, provider_for, research
from tradeplat.api import main
from tradeplat.core.config import Settings

KEY = SecretStr("sk-test-not-a-real-key")
TOKEN = "practice-only-token"


def claude(status=200, stop="end_turn", text=None, seen=None):
    def answer(request):
        if seen is not None:
            seen.append(request)
        if status != 200:
            error = {"type": "error", "error": {"type": "authentication_error", "message": "SECRET-TEXT"}}
            return httpx2.Response(status, json=error)
        return httpx2.Response(200, json={
            "id": "m", "type": "message", "role": "assistant", "model": AI_MODEL, "stop_reason": stop,
            "stop_sequence": None, "content": [{"type": "text", "text": text or reply()}],
            "usage": {"input_tokens": 1, "output_tokens": 1}})

    return ClaudeProvider(KEY, http_client=DefaultHttpxClient(transport=httpx2.MockTransport(answer)))


def test_the_request_is_bounded_and_the_reply_goes_through_the_same_checks():
    seen = []
    assert research(CTX, claude(seen=seen)).verified_facts == ["Last close 103."]
    body = json.loads(seen[0].content)
    assert body["model"] == AI_MODEL and body["max_tokens"] <= 8000 and "tools" not in body
    assert body["output_config"]["format"]["type"] == "json_schema" and body["fallbacks"] == "default"
    with pytest.raises(ReportRejected, match="not supported by the data"):
        research(CTX, claude(text=reply(("BELOW_SMA_20",))))


@pytest.mark.parametrize("over,words", [({"status": 401}, "API key"), ({"status": 400}, "gave no answer"),
                                        ({"stop": "max_tokens"}, "did not finish")])
def test_a_failed_call_says_why_without_repeating_the_other_sides_text(over, words):
    with pytest.raises(ReportRejected, match=words) as refused:
        claude(**over).complete("x")
    assert "SECRET-TEXT" not in str(refused.value) and "sk-test" not in str(refused.value)


def test_the_provider_is_chosen_by_name_and_claude_needs_a_key():
    assert isinstance(provider_for("fake"), FakeProvider) and isinstance(provider_for("claude", KEY), ClaudeProvider)
    for key in (None, SecretStr(" ")):
        with pytest.raises(ReportRejected, match="empty"):
            provider_for("claude", key)


def test_a_paid_report_needs_the_operator_and_stops_at_the_daily_limit(tmp_path, monkeypatch):
    url = migrate(f"sqlite:///{tmp_path / 'a.db'}")
    add(create_engine(url), range(3))
    asked = []

    class Counted(FakeProvider):
        def complete(self, prompt):
            asked.append(1)
            return super().complete(prompt)

    monkeypatch.setattr(main, "provider_for", lambda *_: Counted())  # never the real one
    monkeypatch.setattr(main, "PAID_REPORTS_PER_DAY", 2)
    settings = Settings(_env_file=None, app_env="test", database_url=url, ai_provider="claude",
                        anthropic_api_key=KEY, operator_token=TOKEN)
    with TestClient(main.create_app(settings)) as client:
        def ask(token=TOKEN):
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            return client.get("/api/v1/ai/report", params={"symbol": "BTCUSDT", "timeframe": "1h"}, headers=headers)

        assert ask("").status_code == 401 and ask("wrong").status_code == 401
        assert [ask().status_code for _ in range(3)] == [200, 200, 429]
        assert "a day" in ask().json()["detail"]
        bad = client.get("/api/v1/ai/report", params={"symbol": "x", "timeframe": "1h"},
                         headers={"Authorization": f"Bearer {TOKEN}"})
        assert bad.status_code == 400 and len(asked) == 2  # 401, 400 and 429 never reach the AI


def test_a_broken_reply_is_rejected_whole():
    for text in ("not json", reply(order="BUY"), reply(commentary=["it will reach 99999"])):
        with pytest.raises(ReportRejected):
            research(CTX, claude(text=text))


def test_a_rate_limit_or_a_timeout_gives_no_report():
    with pytest.raises(ReportRejected, match="RateLimitError"):
        claude(status=429).complete("x")

    def slow(request):
        raise httpx2.ReadTimeout("SECRET-TEXT", request=request)

    provider = ClaudeProvider(KEY, http_client=DefaultHttpxClient(transport=httpx2.MockTransport(slow)))
    with pytest.raises(ReportRejected, match="APITimeoutError") as refused:
        provider.complete("x")
    assert "SECRET-TEXT" not in str(refused.value)


def test_the_chart_summary_is_free_even_with_claude_switched_on(tmp_path, monkeypatch):
    url = migrate(f"sqlite:///{tmp_path / 'c.db'}")
    add(create_engine(url), range(3))
    asked = []
    monkeypatch.setattr(main, "provider_for", lambda name, *_: asked.append(name) or FakeProvider())
    settings = Settings(_env_file=None, app_env="test", database_url=url, ai_provider="claude",
                        anthropic_api_key=KEY, operator_token=TOKEN)
    with TestClient(main.create_app(settings)) as client:
        out = client.get("/api/v1/ai/report",
                         params={"symbol": "BTCUSDT", "timeframe": "1h", "facts_only": "true"})
        assert 'facts_only: "true"' in client.get("/").text
    assert out.status_code == 200 and out.json()["provider"] == "fake" and asked == ["fake"]


def test_a_real_call_from_a_test_is_refused():
    with pytest.raises(ReportRejected, match="APIConnectionError"):
        ClaudeProvider(KEY).complete("x")  # the ordinary client: conftest's network block stops it

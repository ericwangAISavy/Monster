"""TypeSafe (Jev) checks: the request sent, probabilities mapped in code, router hand-off."""

import asyncio
import json
import struct
import zlib

import httpx
import pytest

from monster.providers.base import ProviderError, Verification
from monster.providers.config import OllamaConfig
from monster.providers.router import Health, RoutingProvider, Spend
from monster.providers.typesafe import TypeSafeProvider, verdict


def png(width=400, height=300):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    raw = b"".join(b"\x00" + b"\x00\x00\x00" * width for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def provider(answers, status=200, sent=None):
    def handle(request):
        body = json.loads(request.content)
        if sent is not None:
            sent.append((request, body))
        if status != 200:
            return httpx.Response(status, text="nope")
        return httpx.Response(200, json={
            "model": "jev-1.14.0",
            "answers": {name: {"type": "noul", "noul": answers.get(name, 0.0)} for name in body["questions"]},
            "usage": {"input_tokens": 1000, "output_tokens": 4}})
    events = []
    p = TypeSafeProvider("key-1", transport=httpx.MockTransport(handle),
                         diagnostic_callback=lambda e, d, c=None: events.append((e, d)))
    return p, events


def test_probabilities_map_to_a_check_result_in_code():
    assert [verdict(p) for p in (0.9, 0.7, 0.5, 0.3, 0.1)] == [
        "succeeded", "succeeded", "uncertain", "failed", "failed"]


def test_verify_action_sends_one_request_with_the_screen_and_questions():
    sent = []
    p, events = provider({"main": 0.92}, sent=sent)
    result = asyncio.run(p.verify_action("m", "task", {"op": "click"}, "The Sign In form is open",
                                         png(), 400, 300))
    assert result.status == "succeeded" and "0.92" in result.evidence
    request, body = sent[0]
    assert request.headers["Authorization"] == "Bearer key-1"
    assert request.headers["TypeSafe-Danger-Zone-Images"] == "true"
    assert set(body["questions"]) == {"main", "human_check", "error_shown"}
    assert body["state"]["screen"] == "screen-image" and body["assets"]["screen-image"]["format"] == "png"
    assert "The Sign In form is open" in body["questions"]["main"]["instructions"]
    cost = next(d for e, d in events if e == "provider_model_response")["cost_usd"]
    assert cost == pytest.approx(1000 * 0.042 / 1_000_000)


def test_a_captcha_in_the_way_is_not_success():
    p, _ = provider({"main": 0.9, "human_check": 0.95})
    result = asyncio.run(p.verify_action("m", "t", {}, "Form submitted", png(), 400, 300))
    assert result.status == "uncertain" and "CAPTCHA" in result.evidence


def test_a_failed_call_is_an_error_not_an_answer():
    p, _ = provider({}, status=500)
    with pytest.raises(ProviderError, match="HTTP 500"):
        asyncio.run(p.verify_completion("m", "task", png(), 400, 300))


def test_router_asks_jev_first_and_escalates_unsettled_answers():
    config = OllamaConfig(mode="supervised", provider="router", model="gemma4:26b",
                          local_server_confirmed=True, claude_code_confirmed=True)
    r = RoutingProvider(config, health=Health(), spend=Spend())
    log = []

    class Text:
        async def verify_action(self, *a, **k):
            log.append("local")
            return Verification("succeeded", "local says yes")

    jev = {"value": 0.5}

    class Jev:
        SUPPORTED = TypeSafeProvider.SUPPORTED

        async def verify_action(self, *a, **k):
            log.append("typesafe")
            return Verification(verdict(jev["value"]), "jev")

    r.factories = {"typesafe": Jev, "local": Text, "haiku": lambda: None}
    r.diagnostic_callback = lambda *a, **k: None
    assert asyncio.run(r.verify_action("m", "t", {}, "e", b"P", 10, 10)).evidence == "local says yes"
    assert log == ["typesafe", "local"]  # 0.5 is unsettled: a reasoning model decides.
    log.clear()
    jev["value"] = 0.95
    assert asyncio.run(r.verify_action("m", "t", {}, "e", b"P", 10, 10)).status == "succeeded"
    assert log == ["typesafe"]
    # Jev is never asked to write a step.
    assert "typesafe" not in r.order("step")


def test_judge_screen_asks_every_question_in_one_request():
    sent = []
    p, _ = provider({"criterion": 0.9, "expected": 0.8, "task_done": 0.2}, sent=sent)
    answers = asyncio.run(p.judge_screen(png(), "Sign In form visible", "Email typed", "Application submitted"))
    assert len(sent) == 1
    assert set(sent[0][1]["questions"]) == {"criterion", "expected", "task_done", "human_check", "error_shown"}
    assert answers["criterion"] == 0.9 and answers["task_done"] == 0.2


def test_router_screen_check_is_none_when_jev_is_unavailable():
    config = OllamaConfig(mode="supervised", provider="router", model="gemma4:26b",
                          local_server_confirmed=True)
    r = RoutingProvider(config, health=Health(), spend=Spend())
    r.factories = {"typesafe": lambda: None}
    assert asyncio.run(r.judge_screen(b"P", "x")) is None

    class Failing:
        SUPPORTED = TypeSafeProvider.SUPPORTED

        async def judge_screen(self, *a):
            raise ProviderError("TypeSafe request timed out.")

    events = []
    r.factories = {"typesafe": Failing}
    r.diagnostic_callback = lambda e, d, c=None: events.append(e)
    assert asyncio.run(r.judge_screen(b"P", "x")) is None
    assert "model_route_failed" in events and not r.health.available("typesafe")

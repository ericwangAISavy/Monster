"""TypeSafe (Jev) for Monster's visual checks: fast typed judgments, decisions in code.

Jev does not generate text, so it only answers checks (did a step work, is the task done).
Each check is one request with the screenshot and a few yes/no questions (Nouls); code
maps the probabilities to succeeded / failed / uncertain:

    expected result visible   >= YES      -> succeeded
    expected result visible   <= NO       -> failed
    in between                            -> uncertain (the router asks the next model)

A human check (CAPTCHA) or an error message on screen is reported in the evidence.
"""

import asyncio
import base64
import os
import threading
import time

import httpx

from monster.providers.base import ProviderError, Verification
from monster.providers.claude_code import image_media_type, shrink_image

ENDPOINT = "https://api.typesafe.ai/v1/systemone"
MODEL = "jev-latest"
PRICE_PER_TOKEN_USD = 0.042 / 1_000_000  # Input tokens only; output is free.
TIMEOUT_S = 20.0
MIN_EDGE, MAX_EDGE = 280, 1568
YES, NO = 0.7, 0.3

# ---- every question Monster asks Jev, in one place ---------------------------------------
QUESTIONS = {
    "step": lambda expected: {
        "type": "noul",
        "instructions": "Does `screen` show this: " + expected,
        "criteria": {
            "true": "The screen shows this now: " + expected,
            "false": "The screen shows something else, such as the page before the action, a "
                     "page still loading, an error, or a different window or field.",
        },
    },
    "task_done": lambda task: {
        "type": "noul",
        "instructions": "Does `screen` show that this task is finished: " + task,
        "criteria": {
            "true": "The finished result of the task is visible, for example the requested "
                    "information, the saved or sent item, or a confirmation page.",
            "false": "The task is still in progress: a form not yet submitted, a page before the "
                     "result, or a different app.",
        },
    },
    "human_check": {
        "type": "noul",
        "instructions": "Does `screen` show a CAPTCHA or a 'verify you are human' challenge?",
    },
    "error_shown": {
        "type": "noul",
        "instructions": "Does `screen` show an error message or a form validation warning?",
    },
}


def api_key():
    """The key from the environment, or from the Windows user environment when Monster was
    started from a shell that predates it."""
    key = os.environ.get("TYPESAFE_API_KEY", "").strip()
    if key or os.name != "nt":
        return key
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as handle:
            return str(winreg.QueryValueEx(handle, "TYPESAFE_API_KEY")[0]).strip()
    except OSError:
        return ""


async def on_thread(work):
    """Run blocking work on a bare thread. The loop's default executor (used by asyncio for
    DNS lookups too) is not importable inside job threads on this Python, so a hostname
    lookup must not go through it."""
    loop = asyncio.get_running_loop()
    future = loop.create_future()

    def deliver(setter, value):
        if not future.done():
            setter(value)

    def run():
        try:
            value = work()
        except BaseException as exc:  # noqa: BLE001 - Re-raised in the awaiting task.
            loop.call_soon_threadsafe(deliver, future.set_exception, exc)
        else:
            loop.call_soon_threadsafe(deliver, future.set_result, value)

    threading.Thread(target=run, name="monster-typesafe-call", daemon=True).start()
    return await future


def screen_asset(image):
    data, _ = shrink_image(image)
    kind = image_media_type(data)
    if kind not in {"image/png", "image/jpeg"}:
        raise ProviderError("TypeSafe accepts PNG or JPEG screenshots only.")
    return {"type": "image", "format": "png" if kind == "image/png" else "jpg",
            "data_base64": base64.b64encode(data).decode("ascii")}


def verdict(probability):
    if probability >= YES:
        return "succeeded"
    if probability <= NO:
        return "failed"
    return "uncertain"


class TypeSafeProvider:
    """Answers verify_action and verify_completion; everything else is for text models."""

    SUPPORTED = frozenset({"verify_action", "verify_completion", "judge_screen"})

    def __init__(self, key, transport=None, diagnostic_callback=None, timeout=TIMEOUT_S):
        if not key:
            raise ProviderError("TypeSafe needs TYPESAFE_API_KEY.")
        self.key, self.transport, self.timeout = key, transport, timeout
        self.diagnostic_callback = diagnostic_callback

    def diagnostic(self, event, details, content=None):
        if self.diagnostic_callback is not None:
            self.diagnostic_callback(event, details, content)

    async def ask(self, image, questions, state=None):
        payload = {"model": MODEL,
                   "state": {"screen": "screen-image", **(state or {})},
                   "assets": {"screen-image": screen_asset(image)},
                   "questions": questions}
        started = time.monotonic()

        def post():
            with httpx.Client(timeout=httpx.Timeout(self.timeout, connect=5),
                              transport=self.transport) as client:
                return client.post(ENDPOINT, json=payload, headers={
                    "Authorization": "Bearer " + self.key,
                    "TypeSafe-Danger-Zone-Images": "true"})

        try:
            response = await on_thread(post)
        except httpx.TimeoutException:
            raise ProviderError("TypeSafe request timed out.") from None
        except httpx.HTTPError as exc:
            raise ProviderError(f"Cannot reach TypeSafe: {type(exc).__name__}.") from None
        if response.status_code != 200:
            raise ProviderError(f"TypeSafe returned HTTP {response.status_code}: "
                                f"{response.text[:200]}")
        try:
            body = response.json()
            answers = {name: float(body["answers"][name]["noul"]) for name in questions}
        except (ValueError, KeyError, TypeError):
            raise ProviderError("TypeSafe returned an unexpected answer.") from None
        tokens = int((body.get("usage") or {}).get("input_tokens") or 0)
        self.diagnostic("provider_model_response", {
            "model": body.get("model", MODEL), "elapsed_s": time.monotonic() - started,
            "input_tokens": tokens, "cost_usd": tokens * PRICE_PER_TOKEN_USD,
        }, {"answers": answers})
        return answers

    @staticmethod
    def _evidence(main, label, answers):
        notes = [f"TypeSafe: P({label})={answers['main']:.2f}"]
        if answers.get("human_check", 0) >= YES:
            notes.append("a CAPTCHA / human check is on screen")
        if answers.get("error_shown", 0) >= YES:
            notes.append("an error or validation warning is on screen")
        return "; ".join(notes)[:300]

    async def verify_action(self, model, instruction, action, expected, image, width, height,
                            before_image=None):
        if type(expected) is not str or not expected.strip():
            raise ProviderError("Invalid visual verification observation.")
        answers = await self.ask(image, {
            "main": QUESTIONS["step"](expected.strip()),
            "human_check": QUESTIONS["human_check"],
            "error_shown": QUESTIONS["error_shown"],
        })
        status = verdict(answers["main"])
        if status == "succeeded" and answers["human_check"] >= YES:
            status = "uncertain"  # A challenge in the way is not the expected result.
        return Verification(status, self._evidence("main", "expected result visible", answers))

    async def judge_screen(self, image, criterion, expected=None, final=None):
        """After an input: one request, every screen question the controller's rules need.
        Returns {name: probability} with criterion, human_check, error_shown, and expected /
        task_done when given."""
        questions = {
            "criterion": QUESTIONS["step"](criterion.strip()),
            "human_check": QUESTIONS["human_check"],
            "error_shown": QUESTIONS["error_shown"],
        }
        if expected and expected.strip():
            questions["expected"] = QUESTIONS["step"](expected.strip())
        if final and final.strip():
            questions["task_done"] = QUESTIONS["task_done"](final.strip()[:600])
        return await self.ask(image, questions)

    async def verify_completion(self, model, instruction, image, width, height):
        answers = await self.ask(image, {
            "main": QUESTIONS["task_done"](instruction.strip()[:600]),
            "human_check": QUESTIONS["human_check"],
            "error_shown": QUESTIONS["error_shown"],
        })
        return Verification(verdict(answers["main"]),
                            self._evidence("main", "task finished", answers))

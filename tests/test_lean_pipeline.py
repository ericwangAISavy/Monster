"""Lean pipeline: the orchestrator gives one subtask at a time and is the independent check;
the executor makes one model call per step that also judges the previous step."""

import asyncio
from dataclasses import replace

from test_supervised import controller, observation

from monster.providers.base import Decision, Verification
from monster.providers.config import load


def ok(evidence="Done"):
    return {"status": "succeeded", "evidence": evidence}


def click(x, previous=None, summary="Click"):
    return Decision("action", summary, {"op": "click", "x": x, "y": 20}, risk="routine",
                    expected_result="It worked", previous_step=previous)


def verdict(status, evidence="seen", answer="", subtask="", criterion=""):
    return {"success_criteria": "Calculator shows 408", "status": status, "evidence": evidence,
            "answer": answer, "next_subtask": subtask, "success_criterion": criterion}


def lean(decisions, verdicts, **changes):
    engine, bridge, model = controller(decisions)
    engine.config = replace(engine.config, approve_each_step=False, hands_free=True,
                            pipeline="lean", **changes)
    calls = {"orchestrate": [], "verify": 0, "completion": 0}

    async def next_subtask(model_name, goal, criteria, history, *args, **kwargs):
        calls["orchestrate"].append((criteria, history))
        return verdicts.pop(0)

    async def verify(*args):
        calls["verify"] += 1
        return Verification("succeeded", "independent")

    async def completion(*args):
        calls["completion"] += 1
        return Verification("succeeded", "independent")

    model.next_subtask, model.verify_action, model.verify_completion = next_subtask, verify, completion
    engine.capture_requested.connect(lambda: engine.observation_ready(observation(), engine.generation))
    return engine, bridge, model, calls


def test_one_model_call_per_step_and_the_orchestrator_checks_each_subtask(qtbot):
    engine, bridge, _, calls = lean(
        [click(10), click(30, previous=ok("Menu open")),
         Decision("complete", "Result 408 visible", previous_step=ok("408 shown"))],
        [verdict("next", subtask="Compute 12*34 in Calculator", criterion="408 visible"),
         verdict("done", evidence="408 visible", answer="12 x 34 = 408")])
    finished = []
    engine.finished.connect(finished.append)
    try:
        engine.submit("calculate 12 times 34")
        qtbot.waitUntil(lambda: bool(finished), timeout=6000)
        assert [a[0]["x"] for a in bridge.executed] == [-90, -70]
        assert calls["verify"] == 0 and calls["completion"] == 0  # No separate checks at all.
        assert len(calls["orchestrate"]) == 2
        criteria, history = calls["orchestrate"][1]
        assert criteria == "Calculator shows 408"  # Fixed after the first call.
        assert history[0]["succeeded"] and history[0]["success_criterion"] == "408 visible"
        assert engine.completion_summary == "12 x 34 = 408" and "408" in finished[0]
    finally:
        engine.close()


def test_failed_step_is_noted_without_an_extra_check_and_work_continues(qtbot):
    engine, bridge, model, calls = lean(
        [click(10), click(60, previous={"status": "failed", "evidence": "Nothing changed"}),
         Decision("complete", "Done", previous_step=ok())],
        [verdict("next", subtask="Open the menu", criterion="Menu visible"),
         verdict("done", answer="Menu open")])
    finished = []
    engine.finished.connect(finished.append)
    try:
        engine.submit("open the menu")
        qtbot.waitUntil(lambda: bool(finished), timeout=6000)
        assert calls["verify"] == 0 and len(bridge.executed) == 2
        assert any("visual verification: failed" in line for line in model.history[-1])
    finally:
        engine.close()


def test_failed_subtask_returns_to_the_orchestrator_for_a_different_one(qtbot):
    engine, bridge, _, calls = lean(
        [Decision("unable", "No browser visible"), click(40), Decision("complete", "Open",
         previous_step=ok())],
        [verdict("next", subtask="Click the Chrome icon", criterion="Chrome in front"),
         verdict("next", subtask="Press WIN, type Chrome, press ENTER", criterion="Chrome in front"),
         verdict("done", answer="Chrome is open")])
    finished = []
    engine.finished.connect(finished.append)
    try:
        engine.submit("open chrome")
        qtbot.waitUntil(lambda: bool(finished), timeout=6000)
        history = calls["orchestrate"][1][1]
        assert history[0]["succeeded"] is False and "No browser" in history[0]["report"]
        assert len(bridge.executed) == 1
    finally:
        engine.close()


def test_repeated_subtask_failures_stop_the_task(qtbot):
    engine, bridge, _, calls = lean(
        [Decision("unable", "no")] * 4,
        [verdict("next", subtask=f"Try {i}", criterion="x") for i in range(4)] + [verdict("next", subtask="again", criterion="x")])
    failed = []
    engine.failed.connect(failed.append)
    try:
        engine.submit("impossible")
        qtbot.waitUntil(lambda: bool(failed), timeout=6000)
        assert "subtasks all failed" in failed[0] and not bridge.executed
    finally:
        engine.close()


def test_screen_is_watched_until_it_settles_before_planning(qtbot):
    engine, bridge, model, _ = lean(
        [click(10), Decision("complete", "Done", previous_step=ok())],
        [verdict("next", subtask="Click", criterion="done"), verdict("done", answer="ok")])
    # Orchestrator, plan and pre-input recheck see a white screen; after the click the screen
    # changes (black), then stays grey for two frames, which counts as settled.
    frames = iter([observation(), observation(), observation(), observation("#000000"),
                   observation("#888888"), observation("#888888")])
    phases = []
    engine.capture_requested.disconnect()
    engine.capture_requested.connect(lambda: phases.append(engine.phase) or engine.observation_ready(
        next(frames, observation("#888888")), engine.generation))
    finished = []
    engine.finished.connect(finished.append)
    try:
        engine.submit("click it")
        qtbot.waitUntil(lambda: bool(finished), timeout=6000)
        # After the click: changing frame, then two matching frames -> plan.
        assert phases.count("settling") >= 2
    finally:
        engine.close()


def test_saved_settings_default_to_the_lean_pipeline(tmp_path):
    assert load(tmp_path / "missing.json").pipeline == "lean"


def test_invalid_orchestrator_reply_is_retried_with_a_correction(qtbot):
    from monster.providers.base import ProviderError

    engine, bridge, model, calls = lean(
        [Decision("complete", "Page open")],
        [verdict("next", subtask="Open the Bidder management page", criterion="Page visible"),
         verdict("done", answer="Bidder management is open")])
    notes, valid = [], model.next_subtask

    async def flaky(model_name, goal, criteria, history, *args, **kwargs):
        notes.append(kwargs.get("note"))
        if len(notes) == 1:
            raise ProviderError("Model returned an invalid orchestration result: next needs a "
                                "subtask and its success criterion.")
        return await valid(model_name, goal, criteria, history, *args, **kwargs)

    model.next_subtask = flaky
    finished = []
    engine.finished.connect(finished.append)
    try:
        engine.submit("check the bidder management page")
        qtbot.waitUntil(lambda: bool(finished), timeout=6000)
        assert notes[0] is None and "next needs a subtask" in notes[1] and notes[2] is None
    finally:
        engine.close()


def test_orchestrator_replies_from_local_models_are_normalised():
    import pytest

    from monster.providers.base import ProviderError
    from monster.providers.ollama import NEXT_SCHEMA, parse_next

    assert list(NEXT_SCHEMA["properties"])[-1] == "status"  # Decide after reasoning.
    base = {"success_criteria": "Page visible", "evidence": "Dashboard open"}
    named = parse_next({**base, "status": "stop", "next_subtask": "Click Bidder management",
                        "success_criterion": "Bidder page visible"})
    assert named["status"] == "next"
    with pytest.raises(ProviderError, match="stop needs the specific reason"):
        parse_next({**base, "evidence": "none", "status": "stop", "next_subtask": "none",
                    "success_criterion": "none"})
    done = parse_next({**base, "status": "done", "next_subtask": "N/A", "success_criterion": "",
                       "answer": "3 bidders"})
    assert done["next_subtask"] == "" and done["status"] == "done"


def test_a_failed_capture_is_retried_before_the_task_fails(qtbot):
    engine, bridge, _, calls = lean(
        [click(10), Decision("complete", "Done")],
        [verdict("next", subtask="Click it", criterion="clicked"), verdict("done", evidence="408")])
    engine.capture_requested.disconnect()
    attempts = {"n": 0}

    def capture():
        attempts["n"] += 1
        if attempts["n"] == 2:  # The frame right after the first input fails once.
            engine.capture_failed("Capture failed: RuntimeError")
        else:
            engine.observation_ready(observation(), engine.generation)

    engine.capture_requested.connect(capture)
    events, record = [], engine._record
    engine._record = lambda event, **kw: (events.append(event), record(event, **kw))[1]
    reports = []
    engine.terminal_ready.connect(reports.append)
    try:
        engine.submit("Click it")
        qtbot.waitUntil(lambda: bool(reports), timeout=8000)
        assert "capture_retry" in events and engine.capture_retries == 0
        assert bridge.executed  # The task went on after the failed frame.
    finally:
        engine.close()


def test_after_an_app_launch_the_new_window_is_awaited(qtbot):
    launch = Decision("action", "Open Edge", {"op": "press", "key": "WIN"}, risk="routine",
                      expected_result="Edge opens", then=({"op": "text", "text": "Edge"},
                                                         {"op": "press", "key": "ENTER"}))
    engine, bridge, model, _ = lean(
        [launch, Decision("complete", "Done", previous_step=ok())],
        [verdict("next", subtask="Open Edge", criterion="Edge open"), verdict("done", answer="ok")])
    # The screen is still for a while after ENTER (old window, foreground 77) before the new
    # window (foreground 88) appears: planning must wait for it.
    settled_on = []
    frames = {"settling": 0}

    def capture():
        if engine.phase == "settling":
            frames["settling"] += 1
            fg = 77 if frames["settling"] < 5 else 88
            engine.observation_ready(observation(foreground=fg), engine.generation)
            if engine.phase != "settling":
                settled_on.append(engine.observation.foreground if engine.observation else fg)
        else:
            engine.observation_ready(observation(), engine.generation)

    engine.capture_requested.disconnect()
    engine.capture_requested.connect(capture)
    finished = []
    engine.finished.connect(finished.append)
    try:
        engine.submit("open edge")
        qtbot.waitUntil(lambda: bool(finished), timeout=10000)
        assert frames["settling"] >= 5  # Kept watching past the still frames of the old window.
    finally:
        engine.close()


def test_the_same_text_may_be_typed_into_another_field_after_a_click(qtbot):
    email = {"op": "text", "text": "thomas@example.com"}

    def act(action, summary):
        return Decision("action", summary, action, risk="routine", expected_result="ok",
                        previous_step=ok())

    engine, bridge, _, _ = lean(
        [act(email, "Type email in Sign In"),
         act({"op": "click", "x": 30, "y": 40}, "Focus Create Account email"),
         act(email, "Type email in Create Account"),
         act(email, "Type it again"),           # Same field, no click: a duplicate.
         Decision("complete", "Done", previous_step=ok())],
        [verdict("next", subtask="Fill the forms", criterion="filled"), verdict("done", answer="ok")])
    finished = []
    engine.finished.connect(finished.append)
    try:
        engine.submit("create the account")
        qtbot.waitUntil(lambda: bool(finished) or not engine.active, timeout=8000)
        typed = [a for a, *_ in bridge.executed if a["op"] == "text"]
        assert typed == [email, email]  # Once per field; the duplicate was rejected.
    finally:
        engine.close()


def jev_lean(decisions, verdicts, answers):
    """Lean engine routed through Auto, with a fake Jev returning `answers` in turn."""
    engine, bridge, model, calls = lean(decisions, verdicts, provider="router")
    calls["jev"] = []

    async def judge_screen(image, criterion, expected=None, final=None):
        calls["jev"].append({"criterion": criterion, "expected": expected, "final": final})
        value = answers.pop(0) if answers else None
        if isinstance(value, Exception):
            raise value
        return value

    model.judge_screen = judge_screen
    # Real executor calls take seconds and Jev about one: make the fake executor slower.
    decide = model.decide

    async def slow_decide(*args, **kwargs):
        await asyncio.sleep(0.15)
        return await decide(*args, **kwargs)

    model.decide = slow_decide
    return engine, bridge, model, calls


def test_jev_ends_a_subtask_without_an_executor_call(qtbot):
    engine, bridge, model, calls = jev_lean(
        [click(10)],  # No "complete" decision is needed.
        [verdict("next", subtask="Open the page", criterion="The job page shows Apply"),
         verdict("done", answer="ok")],
        [{"criterion": 0.95, "human_check": 0.0, "error_shown": 0.0, "expected": 0.9}])
    finished = []
    engine.finished.connect(finished.append)
    try:
        engine.submit("open the job page")
        qtbot.waitUntil(lambda: bool(finished), timeout=6000)
        assert len(bridge.executed) == 1 and calls["jev"][0]["criterion"] == "The job page shows Apply"
        assert engine.subtask_results[0]["succeeded"]
        assert "visible (p=0.95)" in engine.subtask_results[0]["report"]
    finally:
        engine.close()


def test_jev_confirms_steps_the_executor_was_unsure_about(qtbot):
    unsure = {"status": "uncertain", "evidence": "not sure"}
    engine, bridge, model, calls = jev_lean(
        [click(10), click(20, previous=unsure), click(30, previous=unsure),
         click(40, previous=unsure), Decision("complete", "Done", previous_step=unsure)],
        [verdict("next", subtask="Fill it", criterion="Form filled"), verdict("done", answer="ok")],
        [{"criterion": 0.1, "expected": 0.92, "human_check": 0.0, "error_shown": 0.0}] * 4)
    finished = []
    engine.finished.connect(finished.append)
    try:
        engine.submit("fill the form")
        qtbot.waitUntil(lambda: bool(finished), timeout=8000)
        # Without Jev, three "uncertain" judgements would have failed the subtask.
        assert len(bridge.executed) == 4 and engine.subtask_results[0]["succeeded"]
    finally:
        engine.close()


def test_jev_can_finish_the_whole_task(qtbot):
    engine, bridge, model, calls = jev_lean(
        [click(10)],
        [verdict("next", subtask="Submit", criterion="Confirmation shown")],  # One orchestrator call.
        [{"criterion": 0.9, "task_done": 0.95, "expected": 0.9, "human_check": 0.0, "error_shown": 0.0}])
    finished = []
    engine.finished.connect(finished.append)
    try:
        engine.submit("submit the application")
        qtbot.waitUntil(lambda: bool(finished), timeout=6000)
        assert len(calls["orchestrate"]) == 1 and calls["jev"][0]["final"] == "Calculator shows 408"
    finally:
        engine.close()


def test_without_jev_the_executor_decides_as_before(qtbot):
    engine, bridge, model, calls = jev_lean(
        [click(10), Decision("complete", "Done", previous_step=ok())],
        [verdict("next", subtask="Click", criterion="clicked"), verdict("done", answer="ok")],
        [None])  # No key, breaker open or daily limit: judge_screen returns None.
    finished = []
    engine.finished.connect(finished.append)
    try:
        engine.submit("check the weather")
        qtbot.waitUntil(lambda: bool(finished), timeout=6000)
        assert engine.subtask_results[0]["succeeded"] and len(bridge.executed) == 1
        assert calls["jev"][0]["final"] is None  # An information task needs a written answer.
    finally:
        engine.close()


def test_an_executor_reply_that_arrives_first_is_used_and_jev_is_dropped(qtbot):
    engine, bridge, model, calls = jev_lean(
        [click(10), Decision("complete", "Done", previous_step=ok())],
        [verdict("next", subtask="Click", criterion="clicked"), verdict("done", answer="ok")],
        [])
    judge = model.judge_screen

    async def slow_judge(*args, **kwargs):
        await asyncio.sleep(1.0)
        return {"criterion": 0.99, "expected": 0.99, "human_check": 0.0, "error_shown": 0.0}

    model.judge_screen = slow_judge
    finished = []
    engine.finished.connect(finished.append)
    try:
        engine.submit("click it")
        qtbot.waitUntil(lambda: bool(finished), timeout=6000)
        assert engine.subtask_results[0]["report"] == "Done"  # The executor's own completion.
    finally:
        engine.close()


def test_jev_is_not_asked_after_a_scroll(qtbot):
    scroll = Decision("action", "Scroll", {"op": "scroll", "x": 10, "y": 10, "delta": -480},
                      risk="routine", expected_result="More of the form")
    engine, bridge, model, calls = jev_lean(
        [scroll, click(10, previous=ok()), Decision("complete", "Done", previous_step=ok())],
        [verdict("next", subtask="Fill", criterion="Filled"), verdict("done", answer="ok")],
        [{"criterion": 0.1, "expected": 0.9, "human_check": 0.0, "error_shown": 0.0}])
    finished = []
    engine.finished.connect(finished.append)
    try:
        engine.submit("fill the form")
        qtbot.waitUntil(lambda: bool(finished), timeout=8000)
        assert len(calls["jev"]) == 1  # Only after the click, not after the scroll.
    finally:
        engine.close()


def test_a_failed_click_may_be_tried_again_once_the_screen_moved_on(qtbot):
    failed = {"status": "failed", "evidence": "nothing happened"}
    engine, bridge, _, _ = lean(
        [click(10), click(90, previous=failed), click(10, previous=ok()),
         Decision("complete", "Done", previous_step=ok())],
        [verdict("next", subtask="Use the dialog", criterion="Done"), verdict("done", answer="ok")])
    finished = []
    engine.finished.connect(finished.append)
    try:
        engine.submit("use the dialog")
        qtbot.waitUntil(lambda: bool(finished), timeout=8000)
        # The click at 10 failed on the first screen; after the click at 90 worked, the
        # screen is a different one and the same spot may be right there.
        xs = [a["x"] for a, *_ in bridge.executed]
        assert len(xs) == 3 and xs[0] == xs[2] != xs[1]
    finally:
        engine.close()


def test_forms_are_planned_one_screen_at_a_time():
    from monster.providers.ollama import CONTEXT_GUIDE

    assert "ONE SCREEN AT A TIME" in CONTEXT_GUIDE and "PAGEDOWN" in CONTEXT_GUIDE
    assert "Never plan a field you cannot see" in CONTEXT_GUIDE

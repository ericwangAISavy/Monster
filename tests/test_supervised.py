import hashlib
import time
from dataclasses import replace

import pytest
from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QObject, QTimer, Signal
from PySide6.QtGui import QColor, QImage

from monster.agent.controller import SupervisedController
from monster.agent.validation import prepare_action, scene_matches
from monster.computer.contracts import Bounds
from monster.computer.screenshot import Observation
from monster.providers.base import Decision, ProbeResult, Verification
from monster.providers.config import OllamaConfig


def observation(color="#ffffff", foreground=77, blink=None):
    image = QImage(100, 100, QImage.Format.Format_RGB32)
    image.fill(QColor(color))
    if blink is not None:
        image.setPixelColor(99, 99, QColor(blink % 255, 0, 0))
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, "PNG")
    png = bytes(data)
    bounds = Bounds(-100, 0, 100, 100)
    return Observation(
        "frame",
        time.monotonic(),
        bounds,
        (bounds,),
        png,
        hashlib.sha256(png).hexdigest(),
        foreground,
    )


class FakeInput(QObject):
    completed = Signal(int, object, str)
    interrupted = Signal()
    diagnostic = Signal(object)

    def __init__(self, cleanup=True):
        super().__init__()
        self.next_id = 0
        self.executed = []
        self.cleanup = cleanup
        self.stops = 0

    def submit(self, operation, action=None, focus=None, geometry=None):
        self.next_id += 1
        job = self.next_id
        if operation == "execute":
            self.executed.append((action, focus, geometry))
        value = {"status": "inserted", "events": 4} if operation == "execute" else True
        QTimer.singleShot(1, lambda: self.completed.emit(job, value, ""))
        return job

    def stop(self):
        self.stops += 1

    def close(self):
        self.next_id += 1
        job = self.next_id
        QTimer.singleShot(1, lambda: self.completed.emit(job, self.cleanup, ""))
        return job

    def shutdown(self):
        self.stop()


class FakeModel:
    def __init__(self, decisions):
        self.decisions = list(decisions)
        self.history = []

    async def probe(self, model):
        return ProbeResult(model, "abc", "test", True, True)

    async def verify_draft_target(self, *args):
        from monster.providers.base import DraftTargetCheck
        return DraftTargetCheck("ready", "Simulated requested app and composer are ready")

    async def verify_action(self, *args):
        return Verification("succeeded", "Simulated expected visual result is present")

    async def verify_completion(self, *args):
        # Inconclusive by default: a completion claim after a failed step stays rejected.
        return Verification("uncertain", "Simulated whole-task check is inconclusive")

    async def decide(self, *args, history=(), **kwargs):
        self.history.append(history)
        return self.decisions.pop(0) if self.decisions else Decision("unable", "No more steps")


def controller(decisions, cleanup=True):
    input_bridge = FakeInput(cleanup)
    model = FakeModel(decisions)
    config = OllamaConfig(model="vision", local_server_confirmed=True, mode="supervised")
    engine = SupervisedController(
        config, provider_factory=lambda _: model, input_bridge=input_bridge
    )
    return engine, input_bridge, model


def test_supervised_approval_execution_and_user_verified_completion(qtbot):
    engine, bridge, model = controller(
        [
            Decision("action", "Type hello", {"op": "text", "text": "Hello"}),
            Decision("complete", "The note is visible"),
        ]
    )
    questions, finished, owners = [], [], []
    engine.capture_requested.connect(
        lambda: engine.observation_ready(observation(), engine.generation)
    )
    engine.approval_requested.connect(lambda rid, text: questions.append((rid, text)))
    engine.finished.connect(finished.append)
    engine.worker_owned.connect(owners.append)
    try:
        assert engine.submit("Write hello in the open Notepad")
        qtbot.waitUntil(lambda: len(questions) == 1)
        assert not bridge.executed
        engine.respond("stale-id", "approve")
        assert not bridge.executed
        engine.respond(questions[-1][0], "approve")
        qtbot.waitUntil(lambda: len(questions) == 2)
        assert len(bridge.executed) == 1
        assert bridge.executed[0][1] == 77
        assert model.history[-1] and "text" in model.history[-1][0]
        assert not finished
        engine.respond(questions[-1][0], "approve")
        qtbot.waitUntil(lambda: bool(finished))
        assert "confirmed by you" in finished[0]
        assert owners == [True, False]
    finally:
        engine.close()


def test_decline_and_expiry_never_execute(qtbot):
    for decline in (True, False):
        engine, bridge, _ = controller(
            [Decision("action", "Click", {"op": "click", "x": 30, "y": 30})]
        )
        questions = []
        engine.capture_requested.connect(
            lambda e=engine: e.observation_ready(observation(), e.generation)
        )
        engine.approval_requested.connect(lambda rid, text, q=questions: q.append(rid))
        try:
            engine.submit("test")
            qtbot.waitUntil(lambda q=questions: bool(q))
            if decline:
                engine.respond(questions[0], "reject")
            else:
                engine.approval_timer.start(1)
            qtbot.waitUntil(lambda e=engine: e.phase == "idle")
            engine.respond(questions[0], "approve")
            assert not bridge.executed
        finally:
            engine.close()


def test_screen_change_discards_approved_action(qtbot):
    engine, bridge, _ = controller(
        [
            Decision("action", "Click", {"op": "click", "x": 30, "y": 30}),
            Decision("unable", "Screen changed"),
        ]
    )
    questions = []
    captures = []

    def capture():
        captures.append(True)
        engine.observation_ready(
            observation("white" if len(captures) == 1 else "black"), engine.generation
        )

    engine.capture_requested.connect(capture)
    engine.approval_requested.connect(lambda rid, text: questions.append(rid))
    try:
        engine.submit("test")
        qtbot.waitUntil(lambda: bool(questions))
        engine.respond(questions[0], "approve")
        qtbot.waitUntil(lambda: engine.phase == "idle")
        assert not bridge.executed and engine.stale == 1
    finally:
        engine.close()


def test_cancel_during_capture_and_cleanup_failure_blocks_rearming(qtbot):
    engine, bridge, _ = controller([], cleanup=False)
    requested = []
    engine.capture_requested.connect(lambda: requested.append(engine.generation))
    try:
        engine.submit("test")
        qtbot.waitUntil(lambda: bool(requested))
        engine.cancel()
        engine.observation_ready(observation(), requested[-1])
        qtbot.waitUntil(lambda: engine.phase == "idle")
        assert engine.cleanup_blocked and not engine.submit("new task")
        assert not bridge.executed
    finally:
        engine.close()


def test_image_binding_focus_and_policy():
    before = observation()
    assert scene_matches(before, observation(), {"op": "text", "text": "a"})
    assert not scene_matches(before, observation("black"), {"op": "click", "x": 30, "y": 30})
    assert not scene_matches(before, observation(foreground=88), {"op": "text", "text": "a"})
    mapped = prepare_action({"op": "click", "x": 30, "y": 20}, before)
    assert mapped["x"] == -70 and mapped["y"] == 20
    for action in (
        {"op": "text", "text": "powershell"},
        {"op": "chord", "keys": ["WIN", "R"]},
        {"op": "press", "key": "DELETE"},
    ):
        with pytest.raises(ValueError):
            prepare_action(action, before)
    with pytest.raises(ValueError):
        prepare_action({"op": "text", "text": "a"}, replace(before, foreground=0))


def test_gui_worker_shortcut_handoff_and_stale_prompt_cleanup(qtbot, qapp, tmp_path):
    from monster.app import CompanionApp
    from monster.lifecycle import MockTaskController
    from monster.native import parse_hotkey

    ui = CompanionApp(qapp, MockTaskController(), tmp_path / "companion.json", enable_tray=False)
    engine, _, _ = controller([])
    registrations = []
    ui.hotkeys.register = lambda bindings: registrations.append(bindings) or []
    try:
        ui.switch_controller(engine)
        engine.worker_owned.emit(True)
        assert all(parse_hotkey(value[0]) != (3, ord("X")) for value in registrations[-1].values())
        ui.question("old", "Approve?", True)
        engine.active_changed.emit(False)
        assert ui.pending_question is None and not ui.pill.isVisible()
        engine.worker_owned.emit(False)
        assert "Emergency stop" in registrations[-1]
    finally:
        ui.shutdown()
        qapp.aboutToQuit.disconnect(ui.shutdown)


def test_real_bridge_discards_cancelled_startup_and_disarms_after_action(qtbot):
    import threading

    from monster.agent.input_bridge import InputBridge

    created = []
    gate = threading.Event()

    class Session:
        def __init__(self, event_callback=None):
            self.callback = event_callback
            self.executions = self.disarms = self.closes = 0
            created.append(self)
            gate.wait(1)

        def arm(self):
            pass

        def execute(self, action, **kwargs):
            self.executions += 1
            return {"status": "inserted"}

        def disarm(self):
            self.disarms += 1

        def stop(self):
            pass

        def close(self):
            self.closes += 1
            return True

    bridge = InputBridge(factory=Session)
    receipts = []
    bridge.completed.connect(lambda job, value, error: receipts.append((job, value, error)))
    try:
        bridge.submit("open")
        qtbot.waitUntil(lambda: bool(created))
        bridge.stop()
        closing = bridge.close()
        gate.set()
        qtbot.waitUntil(lambda: any(r[0] == closing for r in receipts))
        assert created[0].executions == 0 and created[0].closes == 1
        opening = bridge.submit("open")
        qtbot.waitUntil(lambda: any(r[0] == opening for r in receipts))
        action = bridge.submit("execute", {"op": "press", "key": "A"})
        qtbot.waitUntil(lambda: any(r[0] == action for r in receipts))
        assert created[-1].executions == 1 and created[-1].disarms == 1
    finally:
        gate.set()
        bridge.shutdown()
    assert not bridge.thread.is_alive()


def test_post_approval_exception_has_stage_and_never_dispatches(qtbot, monkeypatch):
    import monster.agent.controller as module

    engine, bridge, _ = controller([Decision("action", "Type", {"op": "text", "text": "Hello"})])
    questions, failures = [], []
    engine.capture_requested.connect(
        lambda: engine.observation_ready(observation(), engine.generation)
    )
    engine.approval_requested.connect(lambda rid, text: questions.append(rid))
    engine.failed.connect(failures.append)

    def broken_compare(*args):
        raise TypeError("PRIVATE SCREEN OR TYPED CONTENT must never be displayed")

    monkeypatch.setattr(module, "scene_matches", broken_compare)
    try:
        engine.submit("test")
        qtbot.waitUntil(lambda: bool(questions))
        engine.respond(questions[0], "approve")
        qtbot.waitUntil(lambda: bool(failures))
        assert "Screen recheck after approval" in failures[0]
        assert "TypeError" in failures[0]
        assert "PRIVATE" not in failures[0]
        assert not bridge.executed
        assert engine.phase == "idle"
    finally:
        engine.close()


def test_automatic_routine_step_rechecks_then_executes_without_step_prompt(qtbot):
    engine, bridge, _ = controller(
        [
            Decision("action", "Type hello", {"op": "text", "text": "Hello"}),
            Decision("complete", "Hello is visible"),
        ]
    )
    engine.config = replace(engine.config, approve_each_step=False)
    captures, questions, finished = [], [], []

    def capture():
        captures.append(engine.phase)
        # Automatic mode must not restore a window over human focus changes.
        assert engine.restore_focus is None
        engine.observation_ready(observation(), engine.generation)

    engine.capture_requested.connect(capture)
    engine.approval_requested.connect(lambda rid, text: questions.append((rid, text)))
    engine.finished.connect(finished.append)
    try:
        engine.submit("Write hello")
        qtbot.waitUntil(lambda: engine.phase == "confirming")
        assert len(bridge.executed) == 1
        assert captures[:2] == ["observing", "rechecking"]
        assert len(questions) == 1 and "Confirm the visible result" in questions[0][1]
        assert not finished
        engine.respond(questions[0][0], "approve")
        qtbot.waitUntil(lambda: bool(finished))
    finally:
        engine.close()


@pytest.mark.parametrize(
    "decision",
    [
        Decision("action", "Click the editor", {"op": "click", "x": 30, "y": 30}),
        Decision("action", "Submit", {"op": "press", "key": "ENTER"}),
        Decision("action", "Send a message", {"op": "text", "text": "Hello"}),
    ],
)
def test_automatic_mode_retains_ambiguous_and_sensitive_review(qtbot, decision):
    engine, bridge, _ = controller([decision])
    engine.config = replace(engine.config, approve_each_step=False)
    questions = []
    engine.capture_requested.connect(
        lambda: engine.observation_ready(observation(), engine.generation)
    )
    engine.approval_requested.connect(lambda rid, text: questions.append(rid))
    try:
        engine.submit("test")
        qtbot.waitUntil(lambda: bool(questions))
        assert not bridge.executed
        engine.respond(questions[0], "reject")
        qtbot.waitUntil(lambda: engine.phase == "idle")
    finally:
        engine.close()


def test_automatic_mode_cannot_dispatch_when_fresh_screen_focus_changed(qtbot):
    engine, bridge, _ = controller(
        [
            Decision("action", "Type hello", {"op": "text", "text": "Hello"}),
            Decision("unable", "Need user intervention"),
        ]
    )
    engine.config = replace(engine.config, approve_each_step=False)
    frames = []

    def capture():
        frames.append(True)
        engine.observation_ready(
            observation(foreground=77 if len(frames) == 1 else 88), engine.generation
        )

    engine.capture_requested.connect(capture)
    try:
        engine.submit("test")
        qtbot.waitUntil(lambda: engine.phase == "idle")
        assert not bridge.executed and engine.stale == 1
    finally:
        engine.close()


@pytest.mark.parametrize(
    "action",
    [
        {"op": "click", "x": 30, "y": 30, "button": "left", "count": 1},
        {"op": "press", "key": "ENTER"},
    ],
)
def test_automatic_mode_runs_classified_routine_click_and_enter(qtbot, action):
    engine, bridge, _ = controller(
        [
            Decision(
                "action",
                "Focus the editor" if action["op"] == "click" else "Insert a newline",
                action,
                risk="routine",
            ),
            Decision("complete", "Visible result"),
        ]
    )
    engine.config = replace(engine.config, approve_each_step=False)
    questions = []
    engine.capture_requested.connect(
        lambda: engine.observation_ready(observation(), engine.generation)
    )
    engine.approval_requested.connect(lambda rid, text: questions.append(text))
    try:
        engine.submit("Work in the open Notepad")
        qtbot.waitUntil(lambda: engine.phase == "confirming")
        assert len(bridge.executed) == 1
        assert len(questions) == 1 and "Confirm the visible result" in questions[0]
    finally:
        engine.close()


@pytest.mark.parametrize(
    "risk, summary",
    [
        ("sensitive", "Click the control"),
        ("uncertain", "Click the control"),
        ("routine", "Send the email"),
        ("routine", "Confirm payment"),
    ],
)
def test_automatic_mode_explains_retained_risk_review(qtbot, risk, summary):
    engine, bridge, _ = controller(
        [Decision("action", summary, {"op": "click", "x": 30, "y": 30}, risk=risk)]
    )
    engine.config = replace(engine.config, approve_each_step=False)
    questions = []
    engine.capture_requested.connect(
        lambda: engine.observation_ready(observation(), engine.generation)
    )
    engine.approval_requested.connect(lambda rid, text: questions.append(text))
    try:
        engine.submit("test")
        qtbot.waitUntil(lambda: bool(questions))
        assert not bridge.executed
        assert any(word in questions[0] for word in ("sensitive", "uncertain"))
    finally:
        engine.close()


def test_slack_draft_blocks_send_and_never_types_same_message_twice(qtbot):
    content = "Hello, this is a draft for the team."
    engine, bridge, model = controller(
        [
            Decision("action", "Press Enter", {"op": "press", "key": "ENTER"}, risk="routine"),
            Decision(
                "action",
                "Type draft",
                {"op": "text", "text": content},
                risk="routine",
                expected_result="Requested text is visible in the Slack composer, unsent.",
            ),
            Decision("action", "Type draft again", {"op": "text", "text": content}, risk="routine"),
            Decision("complete", "The draft is visible"),
        ]
    )
    engine.config = replace(engine.config, approve_each_step=False)
    questions, finished = [], []
    engine.capture_requested.connect(
        lambda: engine.observation_ready(observation(), engine.generation)
    )
    engine.approval_requested.connect(lambda rid, text: questions.append(rid))
    engine.finished.connect(finished.append)
    try:
        engine.submit(f'Type "{content}" in the current Slack message panel. Do not send.')
        qtbot.waitUntil(lambda: engine.phase == "confirming")
        assert len(bridge.executed) == 1
        assert bridge.executed[0][0] == {"op": "text", "text": content}
        feedback = " ".join(model.history[-1])
        assert content in feedback and "succeeded" in feedback
        assert "already inserted" in feedback
        assert not finished
        engine.respond(questions[-1], "approve")
        qtbot.waitUntil(lambda: bool(finished))
    finally:
        engine.close()


def test_wrong_click_cannot_repeat_despite_changed_screenshot_and_coordinate_jitter(qtbot):
    engine, bridge, model = controller(
        [
            Decision("action", "Focus composer", {"op": "click", "x": 10, "y": 10}, risk="routine"),
            Decision("action", "Focus composer", {"op": "click", "x": 13, "y": 12}, risk="routine"),
            Decision("action", "Focus composer", {"op": "click", "x": 11, "y": 10}, risk="routine"),
            Decision(
                "action", "Focus actual composer", {"op": "click", "x": 70, "y": 70}, risk="routine"
            ),
            Decision("action", "Type hello", {"op": "text", "text": "Hello"}, risk="routine"),
            Decision("complete", "Draft visible"),
        ]
    )
    engine.config = replace(engine.config, approve_each_step=False)
    checks = []
    frames = []

    async def verify(*args):
        checks.append(args)
        last_input = bridge.executed[-1][0]
        correct = last_input["op"] == "text" or last_input.get("x") == -30
        return Verification(
            "succeeded" if correct else "failed",
            "Expected result visible" if correct else "Composer unchanged",
        )

    model.verify_action = verify

    def capture():
        # Every screenshot's bytes/hash differ, as happens with clocks/carets.
        frames.append(True)
        engine.observation_ready(observation(blink=len(frames)), engine.generation)

    engine.capture_requested.connect(capture)
    try:
        engine.submit('Type "Hello" in the open Notepad editor')
        qtbot.waitUntil(lambda: engine.phase == "confirming")
        actions = [entry[0] for entry in bridge.executed]
        assert len(actions) == 3
        assert actions[0]["x"] == -90 and actions[1]["x"] == -30
        assert actions[2] == {"op": "text", "text": "Hello"}
        # The failed click gets one later look (no input) before it is accepted as failed.
        assert engine.verification_calls == 4
        assert any("different" in line or "rejected" in line for line in engine.history)
    finally:
        engine.close()


def test_uncertain_typing_needs_human_review_without_replay_or_private_diagnostics(qtbot):
    content = "PRIVATE_TYPED_CANARY_8372"
    engine, bridge, model = controller(
        [
            Decision("action", "Type draft", {"op": "text", "text": content}, risk="routine"),
        ]
    )
    engine.config = replace(engine.config, approve_each_step=False)
    failures, finished = [], []

    async def verify(*args):
        return Verification("uncertain", "PRIVATE_SCREEN_CANARY: cannot see intended composer")

    model.verify_action = verify
    engine.capture_requested.connect(
        lambda: engine.observation_ready(observation(), engine.generation)
    )
    engine.failed.connect(failures.append)
    engine.finished.connect(finished.append)
    try:
        engine.submit("Type my supplied message in current Slack composer")
        qtbot.waitUntil(lambda: engine.phase == "confirming")
        assert not finished and not failures
        engine.respond(engine.question_id, "reject")
        qtbot.waitUntil(lambda: bool(failures))
        assert len(bridge.executed) == 1
        assert "Stopped incomplete" in failures[0]
        assert not finished
        diagnostics = engine.failure_diagnostics()
        assert content not in diagnostics and "PRIVATE_SCREEN_CANARY" not in diagnostics
        assert "uncertain" in diagnostics
    finally:
        engine.close()


def test_repeated_bad_proposals_stop_incomplete_before_action_limit(qtbot):
    bad = Decision(
        "action", "Click unchanged target", {"op": "click", "x": 20, "y": 20}, risk="routine"
    )
    engine, bridge, model = controller([bad] * 6)
    engine.config = replace(engine.config, approve_each_step=False)
    failures, finished = [], []

    async def verify(*args):
        return Verification("failed", "Target did not focus")

    model.verify_action = verify
    engine.capture_requested.connect(
        lambda: engine.observation_ready(observation(), engine.generation)
    )
    engine.failed.connect(failures.append)
    engine.finished.connect(finished.append)
    try:
        engine.submit("Focus current Slack composer")
        qtbot.waitUntil(lambda: bool(failures))
        assert len(bridge.executed) == 1 and engine.calls < 20
        assert "Stopped incomplete" in failures[0] and not finished
    finally:
        engine.close()


def test_task_limit_is_failure_not_completed(qtbot):
    engine, bridge, _ = controller([])
    failures, finished = [], []

    def capture():
        engine.calls = 20
        engine.observation_ready(observation(), engine.generation)

    engine.capture_requested.connect(capture)
    engine.failed.connect(failures.append)
    engine.finished.connect(finished.append)
    try:
        engine.submit("Type in current composer")
        qtbot.waitUntil(lambda: bool(failures))
        assert "limit" in failures[0] and "incomplete" in failures[0]
        assert not finished and not bridge.executed
    finally:
        engine.close()


def test_uncertain_draft_can_only_complete_after_explicit_user_verification(qtbot):
    engine, bridge, model = controller(
        [
            Decision("action", "Type hello", {"op": "text", "text": "Hello"}, risk="routine"),
        ]
    )
    engine.config = replace(engine.config, approve_each_step=False)
    finished = []

    async def verify(*args):
        return Verification("uncertain", "Cannot read the small composer text")

    model.verify_action = verify
    engine.capture_requested.connect(
        lambda: engine.observation_ready(observation(), engine.generation)
    )
    engine.finished.connect(finished.append)
    try:
        engine.submit('Type "Hello" in the current Slack message panel; leave unsent')
        qtbot.waitUntil(lambda: engine.phase == "confirming")
        assert len(bridge.executed) == 1 and not finished
        engine.respond(engine.question_id, "approve")
        qtbot.waitUntil(lambda: bool(finished))
        assert "confirmed by you" in finished[0] and len(bridge.executed) == 1
    finally:
        engine.close()


def test_draft_policy_is_revalidated_at_dispatch_after_approval(qtbot):
    engine, bridge, _ = controller(
        [Decision("action", "Type hello", {"op": "text", "text": "Hello"}, risk="routine")]
    )
    failures = []
    engine.capture_requested.connect(
        lambda: engine.observation_ready(observation(), engine.generation)
    )
    engine.failed.connect(failures.append)
    try:
        engine.submit('Type "Hello" in the current Slack composer. Do not send.')
        qtbot.waitUntil(lambda: engine.phase == "approval")
        request_id = engine.question_id
        # An altered pending proposal must not bypass dispatch-side policy checks.
        engine.pending = Decision(
            "action", "Press Enter", {"op": "press", "key": "ENTER"}, risk="routine"
        )
        engine.respond(request_id, "approve")
        qtbot.waitUntil(lambda: bool(failures))
        assert not bridge.executed
        assert "incomplete" in failures[0]
    finally:
        engine.close()


def test_current_slack_task_never_redirects_typing_to_new_foreground_window(qtbot):
    engine, bridge, _ = controller(
        [Decision("action", "Type hello", {"op": "text", "text": "Hello"}, risk="routine")]
    )
    engine.config = replace(engine.config, approve_each_step=False)
    frames, failures = [], []

    def capture():
        frames.append(True)
        engine.observation_ready(
            observation(foreground=77 if len(frames) == 1 else 88), engine.generation
        )

    engine.capture_requested.connect(capture)
    engine.failed.connect(failures.append)
    try:
        engine.submit('Type "Hello" in the current Slack message panel')
        qtbot.waitUntil(lambda: bool(failures))
        assert not bridge.executed
        assert "target window changed" in failures[0]
    finally:
        engine.close()


def test_repeat_identity_normalizes_defaults_unicode_and_nearby_coordinates():
    from monster.agent.progress import action_signature, equivalent_action

    assert equivalent_action(
        {"op": "click", "x": 10, "y": 10},
        {"op": "click", "x": 12, "y": 14, "button": "left", "count": 1},
    )
    assert action_signature({"op": "text", "text": "café "}) == action_signature(
        {"op": "text", "text": "cafe\u0301"}
    )


@pytest.mark.parametrize("approve_each_step", [True, False])
@pytest.mark.parametrize(
    "followup",
    [
        {"op": "text", "text": "Hello from Monster!"},
        {"op": "text", "text": " from Monster"},
        {"op": "press", "key": "BACKSPACE"},
        {"op": "chord", "keys": ["SHIFT", "ENTER"]},
    ],
)
def test_draft_insertion_cannot_be_followed_by_more_input(qtbot, approve_each_step, followup):
    engine, bridge, model = controller(
        [
            Decision("action", "Type draft", {"op": "text", "text": "Hello from Monster"}),
            Decision("action", "Adjust draft", followup, risk="routine"),
            Decision("complete", "Requested draft is visible and unsent"),
        ]
    )
    engine.config = replace(engine.config, approve_each_step=approve_each_step)
    engine.capture_requested.connect(
        lambda: engine.observation_ready(observation(), engine.generation)
    )
    # Approve input reviews as a user would. Final confirmation stays unanswered.
    engine.approval_requested.connect(
        lambda rid, text: QTimer.singleShot(0, lambda: engine.respond(rid, "approve"))
        if engine.phase == "approval" else None
    )
    try:
        engine.submit('Type "Hello from Monster" into the current Slack composer. Do not send.')
        qtbot.waitUntil(lambda: engine.phase == "confirming")
        assert [entry[0] for entry in bridge.executed] == [
            {"op": "text", "text": "Hello from Monster"}
        ]
        assert engine.actions == 1 and engine.verification_calls == 1
        assert "rejected" in " ".join(model.history[-1]).lower()
    finally:
        engine.close()


@pytest.mark.parametrize("target", [77, 0, "owned"])
@pytest.mark.parametrize("restored", [True, False])
def test_initial_pill_focus_handoff_is_explicit_before_task_start(
    qtbot, qapp, tmp_path, monkeypatch, restored, target
):
    import monster.app as app_module
    import monster.computer.windows as windows_module
    from monster import native
    from monster.lifecycle import MockTaskController

    engine, bridge, _ = controller([])
    ui = app_module.CompanionApp(
        qapp, MockTaskController(), tmp_path / "companion.json", enable_tray=False
    )
    ui.switch_controller(engine)
    foreground = [int(ui.pill.winId()) if target == "owned" else target]
    restores = []
    starts = []

    class Api:
        GetForegroundWindow = staticmethod(lambda: foreground[0])

    class Windows:
        def restore_foreground(self, target):
            assert not ui.pill.isVisible()
            restores.append(target)
            if restored:
                foreground[0] = target
            return restored

    # Stand in for native focus infrastructure, never target text or UI semantics.
    monkeypatch.setattr(native, "user32", lambda: Api())
    monkeypatch.setattr(windows_module, "WindowsInput", Windows)
    monkeypatch.setattr(app_module, "focus_window", lambda window: foreground.__setitem__(0, 999))
    monkeypatch.setattr(ui, "register_hotkeys", list)
    real_submit = engine.submit

    def submit(instruction):
        starts.append(foreground[0])
        return real_submit(instruction)

    monkeypatch.setattr(engine, "submit", submit)
    try:
        ui.activate()
        assert foreground[0] == 999
        # Reopening an already-visible input pill must not replace the saved target.
        ui.activate()
        ui.submit('Type "Hello from Monster" into the current Slack composer. Do not send.')
        assert restores == ([77] if target == 77 else [])
        assert starts == ([77] if restored and target == 77 else [])
        if restored and target == 77:
            assert engine.task_foreground == 77
        else:
            assert "No task was started" in ui.last_failure
            assert ui.last_failure_snapshot.data["task"] == (
                'Type "Hello from Monster" into the current Slack composer. Do not send.'
            )
            assert ui.last_failure_snapshot.data["summary"]["accepted_transactions"] == 0
        assert not bridge.executed
    finally:
        ui.shutdown()
        qapp.aboutToQuit.disconnect(ui.shutdown)


@pytest.mark.parametrize("approve_each_step", [True, False])
def test_pre_pill_target_is_enforced_on_first_capture_after_probe(qtbot, approve_each_step):
    import asyncio
    import threading

    engine, bridge, model = controller(
        [Decision("action", "Type draft", {"op": "text", "text": "Hello from Monster"})]
    )
    engine.config = replace(engine.config, approve_each_step=approve_each_step)
    probing = threading.Event()
    release_probe = threading.Event()
    failures, questions = [], []

    async def probe(model_name):
        probing.set()
        while not release_probe.is_set():
            await asyncio.sleep(0.001)
        return ProbeResult(model_name, "abc", "test", True, True)

    model.probe = probe
    # The GUI pins the pre-pill target immediately after submit. While its model
    # probe is pending, a user changes foreground to another window.
    engine.capture_requested.connect(
        lambda: engine.observation_ready(observation(foreground=88), engine.generation)
    )
    engine.failed.connect(failures.append)
    engine.approval_requested.connect(lambda rid, text: questions.append(rid))
    try:
        assert engine.submit(
            'Type "Hello from Monster" into the currently open Slack composer. Do not send.'
        )
        engine.task_foreground = 77
        qtbot.waitUntil(probing.is_set)
        release_probe.set()
        qtbot.waitUntil(lambda: engine.phase == "idle")
        assert len(failures) == 1 and "target window changed" in failures[0]
        assert not model.history  # No planning request went to the new foreground.
        assert not bridge.executed and not questions
        assert engine.calls == 0 and engine.actions == 0
    finally:
        release_probe.set()
        engine.close()


def test_task_timings_survive_completion_without_private_payloads(qtbot):
    content = "PRIVATE_DRAFT_CANARY_2918"
    engine, bridge, _ = controller(
        [
            Decision("action", "Type draft", {"op": "text", "text": content}),
            Decision("complete", "Draft is visible"),
        ]
    )
    engine.config = replace(engine.config, approve_each_step=False)
    finished = []
    engine.capture_requested.connect(
        lambda: engine.observation_ready(observation(), engine.generation)
    )
    engine.finished.connect(finished.append)
    try:
        engine.submit(f'Type "{content}" into the current Slack composer. Do not send.')
        qtbot.waitUntil(lambda: engine.phase == "confirming")
        engine.respond(engine.question_id, "approve")
        qtbot.waitUntil(lambda: bool(finished))
        report = engine.failure_diagnostics()
        assert engine.last_verified_proposal.action == {"op": "text", "text": content}
        assert "Planning: completed 2, failed 0, cancelled 0" in report
        assert "Visual verification: completed 1" in report
        assert "Input dispatch: completed 1" in report
        assert "Input startup: completed 1" in report
        assert "Screenshot capture: completed 5" in report
        assert "Draft target check: completed 1" in report
        assert "Input cleanup: completed 1" in report
        assert content not in report and "Simulated expected" not in report
        assert len(bridge.executed) == 1
    finally:
        engine.close()


def test_cancelled_model_wait_is_reported_and_does_not_finish_late(qtbot):
    import asyncio
    import threading

    engine, bridge, model = controller([])
    probing = threading.Event()

    async def probe(model_name):
        probing.set()
        await asyncio.sleep(30)
        return ProbeResult(model_name, "abc", "test", True, True)

    model.probe = probe
    try:
        assert engine.submit("Type a harmless draft in Slack. Do not send.")
        qtbot.waitUntil(probing.is_set)
        engine.cancel()
        qtbot.waitUntil(lambda: engine.phase == "idle")
        report = engine.failure_diagnostics()
        assert "Model compatibility check: completed 0, failed 0, cancelled 1" in report
        assert "Input cleanup: completed 1" in report
        assert not bridge.executed
    finally:
        engine.close()


@pytest.mark.parametrize("scheduled_from", ["screenshot", "inserted"])
def test_cancelled_capture_timer_cannot_capture_during_next_probe(qtbot, scheduled_from):
    import asyncio
    import threading

    decisions = (
        [Decision("action", "Observe again", {"op": "screenshot"})]
        if scheduled_from == "screenshot"
        else [Decision("action", "Type", {"op": "text", "text": "Hello"})]
    )
    engine, bridge, model = controller(decisions)
    engine.config = replace(engine.config, approve_each_step=False)
    captures = []
    pending = threading.Event()

    def capture():
        captures.append((engine.generation, engine.phase))
        engine.observation_ready(observation(), engine.generation)

    async def slow_probe(model_name):
        pending.set()
        await asyncio.sleep(30)
        return ProbeResult(model_name, "abc", "test", True, True)

    engine.capture_requested.connect(capture)
    try:
        engine.submit("Write Hello in the open Notepad")
        if scheduled_from == "screenshot":
            qtbot.waitUntil(lambda: bool(engine.pending))
        else:
            qtbot.waitUntil(lambda: engine.phase == "verifying_capture")
        engine.cancel()
        qtbot.waitUntil(lambda: engine.phase == "idle")
        model.probe = slow_probe
        engine.submit("Write Hello in the open Notepad")
        qtbot.waitUntil(pending.is_set)
        count = len(captures)
        input_count = len(bridge.executed)
        qtbot.wait(450)  # Pass the old task's 350ms capture deadline.
        assert len(captures) == count
        assert len(bridge.executed) == input_count
        assert engine.phase == "probing"
    finally:
        engine.close()


@pytest.mark.parametrize("cancel", [True, False])
def test_capture_wait_distinguishes_cancel_from_backend_failure(qtbot, cancel):
    engine, bridge, _ = controller([])
    captures = []
    engine.capture_requested.connect(lambda: captures.append(engine.generation))
    try:
        engine.submit("Write a harmless note")
        qtbot.waitUntil(lambda: bool(captures))
        if cancel:
            engine.cancel()
        else:
            # A failed capture is retried twice before the task fails.
            engine.capture_requested.connect(
                lambda: engine.capture_failed("Capture backend unavailable"))
            engine.capture_failed("Capture backend unavailable")
        qtbot.waitUntil(lambda: engine.phase == "idle", timeout=6000)
        expected = "completed 0, failed 0, cancelled 1" if cancel else (
            "completed 0, failed 3, cancelled 0"
        )
        assert f"Screenshot capture: {expected}" in engine.failure_diagnostics()
        assert not bridge.executed
        report = engine.failure_diagnostics()
        engine.observation_ready(observation(), captures[0])
        assert engine.failure_diagnostics() == report
    finally:
        engine.close()


@pytest.mark.parametrize("approve_each_step", [True, False])
@pytest.mark.parametrize("focus_result", ["failed", "uncertain"])
def test_human_focus_confirmation_recovers_without_more_clicks_or_false_completion(
    qtbot, approve_each_step, focus_result
):
    engine, bridge, model = controller(
        [
            Decision("action", "Focus composer", {"op": "click", "x": 10, "y": 10}, risk="routine"),
            Decision("action", "Focus elsewhere", {"op": "click", "x": 70, "y": 70}, risk="routine"),
            Decision("complete", "Focus means done"),
            Decision("action", "Type draft", {"op": "text", "text": "Hello from Monster"}),
            Decision("complete", "Draft visible"),
        ]
    )
    engine.config = replace(engine.config, approve_each_step=approve_each_step)
    captures, finished = [], []

    async def verify(*args):
        if bridge.executed[-1][0]["op"] == "click":
            return Verification(focus_result, "Cannot recognize the caret")
        return Verification("succeeded", "Requested text is visible in the editable composer")

    def capture():
        captures.append((engine.phase, engine.restore_focus))
        engine.restore_focus = None  # Simulate the GUI's one-time focus restoration.
        engine.observation_ready(observation(), engine.generation)

    def approve_input(rid, text):
        if engine.phase == "approval":
            QTimer.singleShot(0, lambda: engine.respond(rid, "approve"))

    model.verify_action = verify
    engine.capture_requested.connect(capture)
    engine.approval_requested.connect(approve_input)
    engine.finished.connect(finished.append)
    try:
        engine.submit('Type "Hello from Monster" into the current Slack composer. Do not send.')
        qtbot.waitUntil(lambda: engine.phase == "focus_review")
        assert len(bridge.executed) == 1 and not finished
        engine.respond("stale-focus-question", "approve")
        assert engine.phase == "focus_review"
        engine.respond(engine.question_id, "approve")
        qtbot.waitUntil(lambda: engine.phase == "confirming")
        assert [item[0]["op"] for item in bridge.executed] == ["click", "text"]
        assert ("observing", 77) in captures
        assert any("user confirmed" in " ".join(history).lower() for history in model.history)
        assert "visual verification " + focus_result in engine.failure_diagnostics()
        assert "User confirmed composer focus" in engine.failure_diagnostics()
        assert not finished
        engine.respond(engine.question_id, "approve")
        qtbot.waitUntil(lambda: bool(finished))
    finally:
        engine.close()


@pytest.mark.parametrize("intervention", ["decline", "expiry", "stop"])
def test_focus_review_never_continues_without_explicit_confirmation(qtbot, intervention):
    engine, bridge, model = controller(
        [Decision("action", "Focus composer", {"op": "click", "x": 10, "y": 10}, risk="routine")]
    )
    engine.config = replace(engine.config, approve_each_step=False)

    async def verify(*args):
        return Verification("failed", "Cannot see caret")

    model.verify_action = verify
    engine.capture_requested.connect(
        lambda: engine.observation_ready(observation(), engine.generation)
    )
    finished = []
    engine.finished.connect(finished.append)
    try:
        engine.submit('Type "Hello" in the current Slack composer. Do not send.')
        qtbot.waitUntil(lambda: engine.phase == "focus_review")
        rid = engine.question_id
        if intervention == "decline":
            engine.respond(rid, "reject")
        elif intervention == "expiry":
            engine.approval_timer.start(1)
        else:
            engine.cancel()
        qtbot.waitUntil(lambda: engine.phase == "idle")
        engine.respond(rid, "approve")
        assert len(bridge.executed) == 1 and not finished
        assert engine.calls == 1
    finally:
        engine.close()


def test_focus_confirmation_does_not_override_failed_text_verification(qtbot):
    engine, bridge, model = controller(
        [
            Decision("action", "Focus composer", {"op": "click", "x": 10, "y": 10}, risk="routine"),
            Decision("action", "Type draft", {"op": "text", "text": "Hello"}),
        ]
    )
    engine.config = replace(engine.config, approve_each_step=False)
    failures, finished = [], []

    async def verify(*args):
        return Verification("failed", "Expected result not visible")

    def review(rid, text):
        if engine.phase == "focus_review":
            QTimer.singleShot(0, lambda: engine.respond(rid, "approve"))

    model.verify_action = verify
    engine.capture_requested.connect(
        lambda: engine.observation_ready(observation(), engine.generation)
    )
    engine.approval_requested.connect(review)
    engine.failed.connect(failures.append)
    engine.finished.connect(finished.append)
    try:
        engine.submit('Type "Hello" in the current Slack composer. Do not send.')
        qtbot.waitUntil(lambda: bool(failures))
        assert [entry[0]["op"] for entry in bridge.executed] == ["click", "text"]
        assert "Typed text could not be verified" in failures[0]
        assert not finished
    finally:
        engine.close()


def test_focus_confirmation_still_rejects_changed_foreground(qtbot):
    engine, bridge, model = controller(
        [Decision("action", "Focus composer", {"op": "click", "x": 10, "y": 10}, risk="routine")]
    )
    engine.config = replace(engine.config, approve_each_step=False)
    failures = []

    async def verify(*args):
        return Verification("failed", "Caret not recognized")

    def capture():
        engine.observation_ready(
            observation(foreground=88 if engine.human_confirmed_focus else 77), engine.generation
        )

    model.verify_action = verify
    engine.capture_requested.connect(capture)
    engine.failed.connect(failures.append)
    try:
        engine.submit('Type "Hello" in the current Slack composer. Do not send.')
        qtbot.waitUntil(lambda: engine.phase == "focus_review")
        engine.respond(engine.question_id, "approve")
        qtbot.waitUntil(lambda: bool(failures))
        assert "target window changed" in failures[0]
        assert len(bridge.executed) == 1 and engine.calls == 1
    finally:
        engine.close()


@pytest.mark.parametrize("mutation", ["replace", "in_place"])
@pytest.mark.parametrize("when", ["before_approval", "during_recheck"])
def test_approval_cannot_authorize_a_changed_valid_text_proposal(qtbot, mutation, when):
    engine, bridge, _ = controller(
        [Decision("action", "Type reviewed text", {"op": "text", "text": "Hello"})]
    )
    questions, failures = [], []

    def alter():
        if mutation == "replace":
            engine.pending = Decision("action", "Type different text", {"op": "text", "text": "Other"})
        else:
            engine.pending.action["text"] = "Other"

    def capture():
        if engine.phase == "rechecking" and when == "during_recheck":
            alter()
        engine.observation_ready(observation(), engine.generation)

    engine.capture_requested.connect(capture)
    engine.approval_requested.connect(lambda rid, text: questions.append(rid))
    engine.failed.connect(failures.append)
    try:
        engine.submit('Type "Hello" into the current Slack composer. Do not send.')
        qtbot.waitUntil(lambda: engine.phase == "approval")
        if when == "before_approval":
            alter()
        engine.respond(questions[-1], "approve")
        qtbot.waitUntil(lambda: bool(failures))
        assert not bridge.executed
        assert "proposal changed" in failures[0].lower()
    finally:
        engine.close()


def test_clarification_restores_reviewed_window_before_fresh_observation(qtbot):
    engine, bridge, _ = controller(
        [
            Decision("clarify", "What exact text should I type?"),
            Decision("action", "Type reply", {"op": "text", "text": "Hello"}),
            Decision("complete", "Draft is visible"),
        ]
    )
    engine.config = replace(engine.config, approve_each_step=False)
    current = [77]
    restores, failures = [], []

    def capture():
        if engine.restore_focus is not None:
            restores.append(engine.restore_focus)
            current[0] = engine.restore_focus
            engine.restore_focus = None
        engine.observation_ready(observation(foreground=current[0]), engine.generation)

    engine.capture_requested.connect(capture)
    engine.clarification_requested.connect(lambda rid, text: current.__setitem__(0, 999))
    engine.failed.connect(failures.append)
    try:
        engine.submit("Type a message into the current Slack composer. Do not send.")
        qtbot.waitUntil(lambda: engine.phase == "clarifying")
        engine.respond(engine.question_id, "Hello")
        qtbot.waitUntil(lambda: engine.phase == "confirming" or bool(failures))
        assert not failures
        assert restores == [77]
        assert [item[0] for item in bridge.executed] == [{"op": "text", "text": "Hello"}]
    finally:
        engine.close()


def test_dismissing_clarification_cancels_without_a_reply_or_new_capture(
    qtbot, qapp, tmp_path, monkeypatch
):
    from monster.app import CompanionApp
    from monster.lifecycle import MockTaskController

    engine, bridge, _ = controller([Decision("clarify", "What text should I type?")])
    ui = CompanionApp(qapp, MockTaskController(), tmp_path / "prefs.json", enable_tray=False)
    captures = []

    def capture():
        captures.append(engine.generation)
        engine.observation_ready(observation(), engine.generation)

    monkeypatch.setattr(ui, "_capture_for_preview", capture)
    ui.switch_controller(engine)
    try:
        engine.submit("Type a message in the current Slack composer. Do not send.")
        qtbot.waitUntil(lambda: engine.phase == "clarifying")
        count = len(captures)
        ui.dismiss()
        qtbot.waitUntil(lambda: engine.phase == "idle")
        assert len(captures) == count
        assert not bridge.executed
    finally:
        ui.shutdown()
        qapp.aboutToQuit.disconnect(ui.shutdown)


def test_automatic_step_keeps_exact_proposal_binding_through_recheck(qtbot):
    engine, bridge, _ = controller(
        [Decision("action", "Type planned text", {"op": "text", "text": "Hello"})]
    )
    engine.config = replace(engine.config, approve_each_step=False)
    failures = []

    def capture():
        if engine.phase == "rechecking":
            engine.pending.action["text"] = "Other"
        engine.observation_ready(observation(), engine.generation)

    engine.capture_requested.connect(capture)
    engine.failed.connect(failures.append)
    try:
        engine.submit('Type "Hello" into the current Slack composer. Do not send.')
        qtbot.waitUntil(lambda: bool(failures))
        assert not bridge.executed
        assert "proposal changed" in failures[0].lower()
    finally:
        engine.close()


@pytest.mark.parametrize("instruction", [
    "Close the current Chrome browser", "Please close the active window.",
])
def test_explicit_window_close_requires_review_even_in_automatic_mode(qtbot, instruction):
    close = {"op": "chord", "keys": ["ALT", "F4"]}
    engine, bridge, _ = controller([
        Decision("action", "Close current window", close, risk="routine"),
        Decision("complete", "Requested window is closed"),
    ])
    engine.config = replace(engine.config, approve_each_step=False)
    questions = []

    def capture():
        # Closing the reviewed window intentionally changes foreground.
        engine.observation_ready(
            observation(foreground=88 if bridge.executed else 77), engine.generation
        )

    engine.capture_requested.connect(capture)
    engine.approval_requested.connect(lambda rid, text: questions.append((rid, text)))
    try:
        engine.submit(instruction)
        qtbot.waitUntil(lambda: bool(questions))
        assert not bridge.executed
        assert "unsaved" in questions[0][1].lower()
        engine.respond(questions[0][0], "approve")
        qtbot.waitUntil(lambda: engine.phase == "confirming")
        assert [item[0] for item in bridge.executed] == [close]
        assert bridge.executed[0][1] == 77
        assert "chord ALT+F4" in engine.failure_diagnostics()
    finally:
        engine.close()


def test_close_shortcut_is_blocked_for_unrelated_or_negated_tasks():
    for instruction in ["Open Chrome", "Do not close the current Chrome browser", "Close all windows"]:
        engine, _, _ = controller([])
        try:
            engine.instruction = instruction
            with pytest.raises(ValueError):
                engine._prepare_action({"op": "chord", "keys": ["ALT", "F4"]}, observation())
        finally:
            engine.close()


def test_non_draft_rejections_report_policy_category_without_composer_advice(qtbot):
    bad = Decision("action", "Click target", {"op": "click", "x": 500, "y": 500})
    engine, bridge, _ = controller([bad] * 3)
    failures = []
    engine.capture_requested.connect(
        lambda: engine.observation_ready(observation(), engine.generation)
    )
    engine.failed.connect(failures.append)
    try:
        engine.submit("Open Sticky Notes")
        qtbot.waitUntil(lambda: bool(failures))
        assert "composer" not in failures[0].lower()
        assert "tool/action validation" in engine.failure_diagnostics()
        assert not bridge.executed
    finally:
        engine.close()


@pytest.mark.parametrize("intervention", ["decline", "changed_focus", "repeated_close"])
def test_window_closing_does_not_redirect_repeat_or_bypass_decline(qtbot, intervention):
    close = Decision("action", "Close current window", {"op": "chord", "keys": ["ALT", "F4"]})
    engine, bridge, _ = controller([close] * 4)
    engine.config = replace(engine.config, approve_each_step=False)
    questions, failures = [], []

    def capture():
        foreground = 88 if intervention == "changed_focus" and engine.phase == "rechecking" else 77
        engine.observation_ready(observation(foreground=foreground), engine.generation)

    engine.capture_requested.connect(capture)
    engine.approval_requested.connect(lambda rid, text: questions.append(rid))
    engine.failed.connect(failures.append)
    try:
        engine.submit("Close the current Chrome browser")
        qtbot.waitUntil(lambda: bool(questions))
        engine.respond(questions[0], "reject" if intervention == "decline" else "approve")
        qtbot.waitUntil(lambda: engine.phase == "idle")
        assert len(bridge.executed) == (1 if intervention == "repeated_close" else 0)
        if intervention == "changed_focus":
            assert "target window changed" in failures[0]
        if intervention == "repeated_close":
            assert "tool/action validation" in engine.failure_diagnostics()
    finally:
        engine.close()


def test_named_key_diagnostics_omit_unknown_payloads():
    from monster.agent.progress import action_description

    assert action_description({"op": "press", "key": "WIN"}) == "press WIN"
    assert action_description({"op": "chord", "keys": ["ALT", "F4"]}) == "chord ALT+F4"
    assert "PRIVATE" not in action_description({"op": "press", "key": "PRIVATE_PAYLOAD"})
    assert "PRIVATE" not in action_description({"op": "chord", "keys": ["ALT", "PRIVATE_PAYLOAD"]})


def test_full_run_report_preserves_instruction_geometry_and_paired_results(qtbot):
    instruction = 'Type "Hello" into the current Slack composer. Do not send.'
    engine, bridge, _ = controller([
        Decision("action", "Focus composer", {"op": "click", "x": 30, "y": 20},
                 risk="routine", expected_result="Composer focused"),
        Decision("action", "Type Hello", {"op": "text", "text": "Hello"},
                 expected_result="Hello is visible in composer"),
        Decision("complete", "Draft visible"),
    ])
    engine.config = replace(engine.config, approve_each_step=False)
    engine.capture_requested.connect(
        lambda: engine.observation_ready(observation(), engine.generation)
    )
    try:
        engine.submit(instruction)
        qtbot.waitUntil(lambda: engine.phase == "confirming")
        engine.respond(engine.question_id, "approve")
        qtbot.waitUntil(lambda: engine.phase == "idle")
        snapshot = engine.diagnostic_snapshot()
        data = snapshot.data
        assert data["task"] == instruction
        assert data["outcome"]["status"] == "complete"
        assert data["outcome"]["cleanup_confirmed"] is True
        dispatches = [event for event in data["events"] if event["event"] == "dispatch_requested"]
        assert dispatches[0]["content"]["image_action"]["x"] == 30
        assert dispatches[0]["content"]["physical_action"]["x"] == -70
        assert dispatches[0]["details"]["observation"]
        checks = [event for event in data["events"] if event["event"] == "verification_result"]
        assert checks[0]["content"]["expected_result"] == "Composer focused"
        assert checks[1]["content"]["action"] == {"op": "text", "text": "Hello"}
        assert data["summary"]["accepted_transactions"] == len(bridge.executed) == 2
        assert snapshot.images
        assert "Hello" not in engine.failure_diagnostics()
    finally:
        engine.close()


def test_full_failure_report_contains_rejected_proposal_and_exact_reason(qtbot):
    bad = Decision("action", "Unsupported shortcut", {"op": "chord", "keys": ["CTRL", "W"]})
    engine, bridge, _ = controller([bad] * 3)
    engine.capture_requested.connect(
        lambda: engine.observation_ready(observation(), engine.generation)
    )
    try:
        engine.submit("Open Sticky Notes")
        qtbot.waitUntil(lambda: engine.phase == "idle")
        data = engine.diagnostic_snapshot().data
        assert data["task"] == "Open Sticky Notes"
        assert data["outcome"]["stage"] == "deciding"
        rejected = [event for event in data["events"] if event["event"] == "proposal_rejected"]
        assert len(rejected) == 3
        assert "Shortcut" in rejected[0]["content"]["reason"]
        assert rejected[0]["content"]["proposal"]["action"]["keys"] == ["CTRL", "W"]
        assert not bridge.executed
    finally:
        engine.close()


def test_diagnostic_report_preserves_primary_failure_when_cleanup_also_fails(qtbot):
    engine, _, _ = controller([Decision("unable", "Cannot identify target")], cleanup=False)
    engine.capture_requested.connect(
        lambda: engine.observation_ready(observation(), engine.generation)
    )
    try:
        engine.submit("Open Sticky Notes")
        qtbot.waitUntil(lambda: engine.phase == "idle")
        outcome = engine.diagnostic_snapshot().data["outcome"]
        assert outcome["stage"] == "closing" and outcome["cleanup_failed"] is True
        assert outcome["primary"]["stage"] == "deciding"
        assert "Model could not continue" in outcome["primary"]["reason"]
    finally:
        engine.close()


def test_report_logs_original_and_effective_instruction_when_execution_truncates(qtbot):
    original = "Open Sticky Notes " + "x" * 2300
    engine, _, _ = controller([Decision("unable", "Unable")])
    engine.capture_requested.connect(
        lambda: engine.observation_ready(observation(), engine.generation)
    )
    try:
        engine.submit(original)
        qtbot.waitUntil(lambda: engine.phase == "idle")
        data = engine.diagnostic_snapshot().data
        assert data["task"] == original
        start = data["events"][0]
        assert start["details"]["instruction_truncated_for_execution"] is True
        assert start["content"]["effective_instruction"] == original[:2000]
    finally:
        engine.close()


def test_provider_diagnostics_remain_bound_to_their_original_run():
    import asyncio

    import httpx

    from monster.agent.diagnostics import RunDiagnostics
    from monster.providers.ollama import OllamaProvider

    engine, _, _ = controller([])
    engine.provider_factory = lambda config: OllamaProvider(
        config, httpx.MockTransport(lambda request: httpx.Response(200, json={"version": "test"}))
    )
    first = RunDiagnostics("FIRST", engine.config)
    try:
        provider = engine._provider(first, "probing")
        engine.run_diagnostics = RunDiagnostics("SECOND", engine.config)
        asyncio.run(provider.health())
        assert [event["event"] for event in first.snapshot().data["events"]] == [
            "provider_request_started", "provider_http_result",
        ]
        assert not engine.run_diagnostics.snapshot().data["events"]
    finally:
        engine.close()


def test_late_worker_and_background_diagnostics_do_not_contaminate_new_run(qtbot):
    engine, bridge, _ = controller([])
    try:
        engine.submit("FIRST TASK")
        qtbot.waitUntil(lambda: engine.phase == "observing")
        old_run = engine.run_diagnostics.run_id
        old_open = 1
        old_model = engine.jobs.next_id
        engine.cancel()
        qtbot.waitUntil(lambda: engine.phase == "idle")
        engine.submit("SECOND TASK")
        qtbot.waitUntil(lambda: engine.phase == "observing")
        engine.jobs.diagnostic.emit({"job": old_model, "evidence": {"exception_class": "PRIVATE_OLD_EXCEPTION"}})
        bridge.diagnostic.emit({"event": "ready", "source_open_job": old_open,
                                "runtime": {"source_sha256": "0" * 64}})
        snapshot = engine.diagnostic_snapshot()
        assert snapshot.data["task"] == "SECOND TASK"
        assert "PRIVATE_OLD_EXCEPTION" not in snapshot.text()
        assert snapshot.data["runtime_consistency"]["source_mismatch"] is None
        ignored = [event for event in snapshot.data["events"] if event["event"] == "diagnostic_ignored"]
        assert len(ignored) == 2
        assert all(event["details"]["source_run_id"] == old_run for event in ignored)
    finally:
        engine.close()


def test_worker_diagnostic_reports_known_stop_reason_without_arbitrary_message(qtbot):
    from monster.agent.input_bridge import InputBridge

    bridge = InputBridge()
    events = []
    bridge.diagnostic.connect(events.append)
    try:
        bridge._worker_event({"event": "disarmed", "reason": "Keyboard focus changed."}, 1, 0)
        bridge._worker_event({"event": "disarmed", "reason": "PRIVATE_UNKNOWN_REASON"}, 1, 0)
        assert events[0]["reason"] == "Keyboard focus changed."
        assert events[1]["reason"] == "unclassified worker stop reason"
        assert "PRIVATE_UNKNOWN_REASON" not in str(events)
    finally:
        bridge.shutdown()


def test_window_task_failure_does_not_instruct_model_or_user_to_focus_composer(qtbot):
    engine, _, model = controller([
        Decision("action", "Switch app", {"op": "click", "x": x, "y": 50}, risk="routine")
        for x in (10, 40, 70)
    ])
    engine.config = replace(engine.config, approve_each_step=False)
    failures = []

    async def verify(*args):
        return Verification("failed", "Requested app did not gain foreground")

    model.verify_action = verify
    engine.capture_requested.connect(
        lambda: engine.observation_ready(observation(), engine.generation)
    )
    engine.failed.connect(failures.append)
    try:
        engine.submit("Go to the already open Slack window")
        qtbot.waitUntil(lambda: bool(failures))
        assert "composer" not in failures[0].lower()
        assert "composer" not in " ".join(engine.history).lower()
    finally:
        engine.close()


@pytest.mark.parametrize("approve_each_step", [False, True])
@pytest.mark.parametrize("status", ["failed", "uncertain", "succeeded"])
def test_explicit_click_once_never_dispatches_second_input(qtbot, approve_each_step, status):
    engine, bridge, model = controller([
        Decision("action", "Click Start", {"op": "click", "x": 44, "y": 70}, risk="routine"),
        Decision("action", "Try another position", {"op": "click", "x": 15, "y": 99}, risk="routine"),
        Decision("action", "Try keyboard", {"op": "press", "key": "WIN"}, risk="routine"),
    ])
    engine.config = replace(engine.config, approve_each_step=approve_each_step)
    failures = []

    async def verify(*args):
        return Verification(status, "Simulated result")

    model.verify_action = verify
    engine.capture_requested.connect(
        lambda: engine.observation_ready(observation(), engine.generation)
    )
    engine.approval_requested.connect(
        lambda rid, text: QTimer.singleShot(0, lambda: engine.respond(rid, "approve"))
    )
    engine.failed.connect(failures.append)
    try:
        engine.submit("go to startup btn and click once")
        qtbot.waitUntil(lambda: bool(failures))
        assert len(bridge.executed) == 1
        # A failed/uncertain click gets one later look; still exactly one input.
        assert engine.verification_calls == (1 if status == "succeeded" else 2)
        if status != "succeeded":
            assert engine.calls == 1
            assert "one-click" in failures[0].lower()
    finally:
        engine.close()


def test_click_once_rejects_double_click_before_dispatch(qtbot):
    engine, bridge, _ = controller([
        Decision("action", "Click Start", {"op": "click", "x": 44, "y": 70, "count": 2}, risk="routine"),
    ])
    engine.config = replace(engine.config, approve_each_step=False)
    failures = []
    engine.capture_requested.connect(
        lambda: engine.observation_ready(observation(), engine.generation)
    )
    engine.failed.connect(failures.append)
    try:
        engine.submit("Click the Start button once")
        qtbot.waitUntil(lambda: bool(failures))
        assert bridge.executed == []
    finally:
        engine.close()


def test_click_once_success_requires_confirmation_and_budget_resets(qtbot):
    engine, bridge, model = controller([])
    engine.config = replace(engine.config, approve_each_step=False)
    questions, finished = [], []
    engine.capture_requested.connect(
        lambda: engine.observation_ready(observation(), engine.generation)
    )
    engine.approval_requested.connect(lambda rid, text: questions.append(rid))
    engine.finished.connect(finished.append)
    try:
        for trial in range(2):
            model.decisions = [
                Decision("action", "Click Start", {"op": "click", "x": 44, "y": 70}, risk="routine"),
                Decision("complete", "Start menu is visible"),
            ]
            engine.submit("Click Start once")
            qtbot.waitUntil(lambda trial=trial: len(questions) == trial + 1)
            assert engine.phase == "confirming"
            assert len(finished) == trial
            assert len(bridge.executed) == trial + 1
            engine.respond(questions[-1], "approve")
            qtbot.waitUntil(lambda trial=trial: len(finished) == trial + 1)
    finally:
        engine.close()


def test_one_click_budget_is_checked_at_dispatch_preparation():
    engine, _, _ = controller([])
    engine.instruction = "click Start once"
    engine.single_click_policy = True
    engine.single_click_dispatched = True
    try:
        with pytest.raises(ValueError, match="no further input"):
            engine._prepare_action({"op": "press", "key": "WIN"}, observation())
    finally:
        engine.close()


@pytest.mark.parametrize("approve_each_step", [False, True])
@pytest.mark.parametrize("action", [
    {"op": "press", "key": "WIN"},
    {"op": "text", "text": "Start"},
    {"op": "scroll", "x": 44, "y": 70, "delta": -1},
])
def test_one_click_request_rejects_initial_input_substitutes(qtbot, approve_each_step, action):
    engine, bridge, _ = controller([Decision("action", "Open Start", action, risk="routine")])
    engine.config = replace(engine.config, approve_each_step=approve_each_step)
    failures = []
    engine.capture_requested.connect(
        lambda: engine.observation_ready(observation(), engine.generation)
    )
    engine.failed.connect(failures.append)
    try:
        engine.submit("click Start once")
        qtbot.waitUntil(lambda: bool(failures))
        assert not bridge.executed
    finally:
        engine.close()


@pytest.mark.parametrize("instruction, expected", [
    ("go to startup btn and click once", True),
    ("Click the Start button once.", True),
    ("click once, then type hello", False),
    ("Click twice", False),
    ("Open Slack", False),
])
def test_explicit_single_click_policy_scope(instruction, expected):
    from monster.agent.validation import single_click_requested
    assert single_click_requested(instruction) is expected


@pytest.mark.parametrize("clarify_after_click", [False, True])
def test_clarification_cannot_relax_original_one_click_budget(qtbot, clarify_after_click):
    click = Decision("action", "Click Start", {"op": "click", "x": 44, "y": 70}, risk="routine")
    decisions = [click] if clarify_after_click else []
    decisions += [Decision("clarify", "Which button?"), click, click]
    engine, bridge, _ = controller(decisions)
    engine.config = replace(engine.config, approve_each_step=False)
    failures = []
    engine.capture_requested.connect(
        lambda: engine.observation_ready(observation(), engine.generation)
    )
    engine.clarification_requested.connect(
        lambda rid, text: QTimer.singleShot(0, lambda: engine.respond(rid, "the taskbar button"))
    )
    engine.failed.connect(failures.append)
    try:
        engine.submit("click Start once")
        qtbot.waitUntil(lambda: bool(failures))
        assert len(bridge.executed) == 1
    finally:
        engine.close()


def test_supervised_activity_distinguishes_capture_thinking_acting_and_verification(qtbot):
    engine, bridge, _ = controller([
        Decision("action", "Click target", {"op": "click", "x": 44, "y": 70}, risk="routine"),
        Decision("complete", "Expected panel is visible"),
    ])
    engine.config = replace(engine.config, approve_each_step=False)
    stages, finished = [], []
    engine.stage_changed.connect(stages.append)
    engine.capture_requested.connect(
        lambda: engine.observation_ready(observation(), engine.generation)
    )
    engine.approval_requested.connect(
        lambda rid, text: QTimer.singleShot(0, lambda: engine.respond(rid, "approve"))
    )
    engine.finished.connect(finished.append)
    try:
        engine.submit("Open the visible panel")
        qtbot.waitUntil(lambda: bool(finished))
        assert len(bridge.executed) == 1
        for label in ("Model check", "Capturing", "Thinking", "Rechecking", "Acting", "Verifying"):
            assert label in stages
        assert stages.index("Capturing") < stages.index("Thinking") < stages.index("Acting")
        assert stages.index("Acting") < stages.index("Verifying")
    finally:
        engine.close()


@pytest.mark.parametrize("approve_each_step", [False, True])
def test_draft_rejects_character_press_before_any_input_or_review(qtbot, approve_each_step):
    engine, bridge, _ = controller([
        Decision("action", "Type hello into composer", {"op": "press", "key": "H"},
                 risk="routine", expected_result="H appears"),
    ])
    engine.config = replace(engine.config, approve_each_step=approve_each_step)
    failures, questions = [], []
    engine.capture_requested.connect(lambda: engine.observation_ready(observation(), engine.generation))
    engine.approval_requested.connect(lambda *args: questions.append(args))
    engine.failed.connect(failures.append)
    try:
        engine.submit("now write the hello msg on current slack msg panel")
        qtbot.waitUntil(lambda: bool(failures))
        assert not bridge.executed and not questions
        assert any('"op": "text"' in item for item in engine.history)
    finally:
        engine.close()


@pytest.mark.parametrize("approve_each_step", [False, True])
def test_draft_wrong_application_check_prevents_typing(qtbot, approve_each_step):
    from types import SimpleNamespace

    engine, bridge, model = controller([
        Decision("action", "Type hello", {"op": "text", "text": "hello"}, risk="routine"),
    ])
    engine.config = replace(engine.config, approve_each_step=approve_each_step)
    failures = []

    async def check(*args):
        return SimpleNamespace(status="wrong_target", evidence="Visible app is ChatGPT, not Slack")

    model.verify_draft_target = check
    engine.capture_requested.connect(lambda: engine.observation_ready(observation(), engine.generation))
    engine.approval_requested.connect(
        lambda rid, text: QTimer.singleShot(0, lambda: engine.respond(rid, "approve")))
    engine.failed.connect(failures.append)
    try:
        engine.submit("Write hello in the current Slack message composer")
        qtbot.waitUntil(lambda: bool(failures))
        assert not bridge.executed
        assert "target" in failures[0].lower()
        assert any(event["event"] == "draft_target_result"
                   for event in engine.run_diagnostics.snapshot().data["events"])
    finally:
        engine.close()


@pytest.mark.parametrize("approve_each_step", [False, True])
def test_draft_target_focus_confirmation_is_bound_and_not_completion(qtbot, approve_each_step):
    from monster.providers.base import DraftTargetCheck
    engine, bridge, model = controller([
        Decision("action", "Type hello", {"op": "text", "text": "hello"}, risk="routine"),
        Decision("complete", "Draft visible"),
    ])
    engine.config = replace(engine.config, approve_each_step=approve_each_step)
    checks, finished, focus_questions = [], [], []

    async def check(*args):
        checks.append(args)
        return DraftTargetCheck("needs_focus", "Slack composer visible; caret unclear")

    def approve(rid, text):
        if engine.phase == "target_focus_review":
            assert not bridge.executed and not finished
            focus_questions.append(rid)
        if engine.phase != "confirming":
            QTimer.singleShot(0, lambda: engine.respond(rid, "approve"))

    model.verify_draft_target = check
    engine.capture_requested.connect(lambda: engine.observation_ready(observation(), engine.generation))
    engine.approval_requested.connect(approve)
    engine.finished.connect(finished.append)
    try:
        engine.submit("Write hello in the current Slack composer")
        qtbot.waitUntil(lambda: engine.phase == "confirming")
        assert len(focus_questions) == len(checks) == len(bridge.executed) == 1
        assert not finished and engine.last_verification.status == "succeeded"
        engine.respond(engine.question_id, "approve")
        qtbot.waitUntil(lambda: bool(finished))
    finally:
        engine.close()


def test_draft_target_change_after_vision_wait_invalidates_ready_proof(qtbot):
    from monster.providers.base import DraftTargetCheck
    engine, bridge, model = controller([
        Decision("action", "Type hello", {"op": "text", "text": "hello"}, risk="routine"),
        Decision("action", "Type hello", {"op": "text", "text": "hello"}, risk="routine"),
    ])
    engine.config = replace(engine.config, approve_each_step=False)
    checks, failures = [], []

    async def check(*args):
        checks.append(args)
        return DraftTargetCheck("ready" if len(checks) == 1 else "wrong_target", "Changed application contents")

    model.verify_draft_target = check
    engine.capture_requested.connect(lambda: engine.observation_ready(
        observation("#000000" if checks else "#ffffff"), engine.generation))
    engine.failed.connect(failures.append)
    try:
        engine.submit("Write hello in the current Slack composer")
        qtbot.waitUntil(lambda: bool(failures))
        assert len(checks) == 2
        assert not bridge.executed
    finally:
        engine.close()


@pytest.mark.parametrize("intervention", ["cancel", "mutate"])
def test_draft_target_result_cannot_survive_cancel_or_proposal_mutation(qtbot, intervention):
    import asyncio

    from monster.providers.base import DraftTargetCheck
    engine, bridge, model = controller([
        Decision("action", "Type hello", {"op": "text", "text": "hello"}, risk="routine"),
    ])
    engine.config = replace(engine.config, approve_each_step=False)
    started, failures = [], []

    async def check(*args):
        started.append(True)
        await asyncio.sleep(.08)
        return DraftTargetCheck("ready", "Simulated target")

    model.verify_draft_target = check
    engine.capture_requested.connect(lambda: engine.observation_ready(observation(), engine.generation))
    engine.failed.connect(failures.append)
    try:
        engine.submit("Write hello in the current Slack composer")
        qtbot.waitUntil(lambda: bool(started))
        if intervention == "cancel":
            engine.cancel()
            qtbot.wait(150)
        else:
            engine.pending = Decision("action", "Type changed", {"op": "text", "text": "different"}, risk="routine")
            qtbot.waitUntil(lambda: bool(failures))
        assert not bridge.executed
    finally:
        engine.close()


def test_invalid_target_status_fails_closed_without_input(qtbot):
    from monster.providers.base import DraftTargetCheck
    engine, bridge, model = controller([
        Decision("action", "Type hello", {"op": "text", "text": "hello"}, risk="routine"),
    ])
    engine.config = replace(engine.config, approve_each_step=False)
    failures = []

    async def check(*args):
        return DraftTargetCheck(["ready"], "Invalid status type")

    model.verify_draft_target = check
    engine.capture_requested.connect(lambda: engine.observation_ready(observation(), engine.generation))
    engine.failed.connect(failures.append)
    try:
        engine.submit("Write hello in Slack")
        qtbot.waitUntil(lambda: bool(failures))
        assert not bridge.executed
    finally:
        engine.close()


def test_slow_draft_target_check_uses_fresh_capture_before_dispatch(qtbot):
    import asyncio

    engine, bridge, model = controller([
        Decision("action", "Type hello", {"op": "text", "text": "hello"}, risk="routine"),
        Decision("complete", "Draft visible"),
    ])
    engine.config = replace(engine.config, approve_each_step=False)
    from monster.providers.base import DraftTargetCheck

    async def check(*args):
        await asyncio.sleep(2.1)
        return DraftTargetCheck("ready", "Simulated requested composer")

    model.verify_draft_target = check
    engine.capture_requested.connect(lambda: engine.observation_ready(observation(), engine.generation))
    try:
        engine.submit("Write hello in the current Slack composer")
        qtbot.waitUntil(lambda: engine.phase == "confirming", timeout=5000)
        events = engine.diagnostic_snapshot().data["events"]
        checked = next(e for e in events if e["event"] == "draft_target_requested")
        dispatched = next(e for e in events if e["event"] == "dispatch_requested")
        assert checked["details"]["observation"] != dispatched["details"]["observation"]
        assert dispatched["details"]["observation_age_s"] < 2
        assert len(bridge.executed) == 1
    finally:
        engine.close()


@pytest.mark.parametrize('action', [
    {'op': 'click', 'x': 29, 'y': 1041},
    {'op': 'press', 'key': 'L'},
    {'op': 'chord', 'keys': ['WIN', 'L']},
])
def test_start_menu_navigation_rejects_guessed_clicks_and_wrong_key(action):
    from monster.agent.validation import validate_proposal_intent
    proposal = Decision('action', 'Open the Windows Start menu', action, risk='routine',
                        expected_result='The Windows Start menu should open.')
    with pytest.raises(ValueError, match='WIN'):
        validate_proposal_intent(proposal, 'now open fresh terminal window')


def test_windows_key_claim_cannot_dispatch_letter_even_after_human_review(qtbot):
    bad = Decision('action', 'Use the Windows key to open the Start menu',
                   {'op': 'press', 'key': 'L'}, risk='routine',
                   expected_result='The Start menu should open.')
    engine, bridge, model = controller([bad, Decision('unable', 'Need a valid launcher action')])
    approvals = []
    engine.approval_requested.connect(lambda *args: approvals.append(args))
    engine.capture_requested.connect(lambda: engine.observation_ready(observation(), engine.generation))
    engine.submit('now open fresh terminal window')
    qtbot.waitUntil(lambda: not engine.active and engine.phase == 'idle', timeout=5000)
    assert bridge.executed == [] and approvals == []
    assert any('WIN' in entry for history in model.history for entry in history)


@pytest.mark.parametrize('instruction,proposal', [
    ('open fresh terminal window', Decision('action', 'Open the Start menu',
        {'op': 'press', 'key': 'WIN'}, expected_result='The Start menu opens.')),
    ('Click the Windows Start button once', Decision('action', 'Click Start',
        {'op': 'click', 'x': 20, 'y': 20}, expected_result='The Start menu opens.')),
    ('Type L', Decision('action', 'Type the letter L', {'op': 'press', 'key': 'L'},
        expected_result='L is visible in the editor.')),
    ('Dismiss Start menu', Decision('action', 'Close the Start menu',
        {'op': 'press', 'key': 'ESC'}, expected_result='The Start menu closes.')),
])
def test_launcher_guard_preserves_correct_key_explicit_pointer_and_unrelated_actions(instruction, proposal):
    from monster.agent.validation import validate_proposal_intent
    validate_proposal_intent(proposal, instruction)


def test_typing_in_already_open_start_menu_is_not_mistaken_for_launching_it():
    from monster.agent.validation import validate_proposal_intent
    decision = Decision('action', 'Type Terminal into the visible search field',
                        {'op': 'text', 'text': 'Terminal'}, risk='routine',
                        expected_result='The Start menu remains open and shows Terminal search results.')
    validate_proposal_intent(decision, 'now open fresh terminal window')


@pytest.mark.parametrize('approve_each_step', [True, False])
def test_report_launcher_sequence_dispatches_only_a_fresh_valid_win_proposal(qtbot, approve_each_step):
    proposals = [
        Decision('action', 'Click the Windows Start button', {'op': 'click', 'x': 29, 'y': 90},
                 risk='routine', expected_result='The Start menu will open.'),
        Decision('action', 'Use the Windows key', {'op': 'press', 'key': 'L'},
                 risk='routine', expected_result='The Start menu should open.'),
        Decision('action', 'Open Start with the Windows key', {'op': 'press', 'key': 'WIN'},
                 risk='routine', expected_result='The Start menu opens.'),
        Decision('unable', 'Further work is outside this simulated launcher test'),
    ]
    engine, bridge, _model = controller(proposals)
    engine.config = replace(engine.config, approve_each_step=approve_each_step)
    engine.capture_requested.connect(lambda: engine.observation_ready(observation(), engine.generation))
    reviews = []

    def review(rid, text):
        reviews.append(text)
        QTimer.singleShot(0, lambda: engine.respond(rid, 'approve'))

    engine.approval_requested.connect(review)
    try:
        engine.submit('now open fresh terminal window')
        qtbot.waitUntil(lambda: not engine.active and engine.phase == 'idle', timeout=6000)
        assert [entry[0] for entry in bridge.executed] == [{'op': 'press', 'key': 'WIN'}]
        assert bridge.executed[0][1] == 77
        assert len(reviews) == int(approve_each_step)
        assert engine.verification_calls == 1
    finally:
        engine.close()


@pytest.mark.parametrize('summary,action', [
    ('Click Terminal in the Start menu', {'op': 'click', 'x': 50, 'y': 50}),
    ('Open Terminal from the Start menu', {'op': 'click', 'x': 50, 'y': 50}),
    ('Click the Start button', {'op': 'click', 'x': 50, 'y': 50}),
])
def test_launcher_guard_does_not_confuse_menu_contents_or_generic_app_buttons(summary, action):
    from monster.agent.validation import validate_proposal_intent
    validate_proposal_intent(Decision('action', summary, action,
                            expected_result='The selected application opens.'), 'Open the application')


def test_unrelated_click_in_compound_task_does_not_authorize_guessed_start_click():
    from monster.agent.validation import validate_proposal_intent
    decision = Decision('action', 'Click the Windows Start button',
                        {'op': 'click', 'x': 29, 'y': 1041},
                        expected_result='The Start menu opens.')
    with pytest.raises(ValueError, match='WIN'):
        validate_proposal_intent(decision, 'Open a fresh terminal window, then click Settings')


@pytest.mark.parametrize('key', ['A', '7', 'ESC'])
def test_classified_routine_keys_do_not_prompt_in_automatic_mode(key):
    from monster.agent.validation import approval_reason
    decision = Decision('action', 'Routine keyboard input', {'op': 'press', 'key': key}, risk='routine')
    assert approval_reason(decision) is None
    assert approval_reason(replace(decision, risk='uncertain')) is not None


def test_modifier_tap_and_tab_window_mismatch_are_rejected_before_review():
    from monster.agent.validation import validate_proposal_intent
    with pytest.raises(ValueError, match='chord'):
        validate_proposal_intent(Decision('action', 'Use Ctrl+Shift+N',
                                {'op': 'press', 'key': 'CTRL'}), 'open new fresh terminal window')
    with pytest.raises(ValueError, match='tab'):
        validate_proposal_intent(Decision('action', 'Click plus to open a new tab',
                                {'op': 'click', 'x': 50, 'y': 30},
                                expected_result='A new empty PowerShell tab opens.'),
                                'open new fresh terminal window')


def test_terminal_new_window_shortcut_is_task_scoped_and_routine():
    from monster.agent.validation import approval_reason, validate_proposal_intent
    decision = Decision('action', 'Open a new Windows Terminal window',
                        {'op': 'chord', 'keys': ['CTRL', 'SHIFT', 'N']}, risk='routine',
                        expected_result='A new terminal window opens.')
    engine, _, _ = controller([])
    engine.instruction = 'open new fresh terminal window'
    engine.pending = decision
    assert engine._prepare_action(decision.action, observation()) == decision.action
    assert approval_reason(decision, engine.instruction) is None
    assert approval_reason(decision, 'write a note') is not None
    engine.instruction = 'write a note'
    with pytest.raises(ValueError):
        engine._prepare_action(decision.action, observation())
    validate_proposal_intent(decision, 'open new fresh terminal window')
    engine.close()


def test_normal_letter_must_not_masquerade_as_a_complete_shortcut():
    from monster.agent.validation import validate_proposal_intent
    decision = Decision('action', 'Use Ctrl+Shift+N to open a new window',
                        {'op': 'press', 'key': 'N'}, risk='routine')
    with pytest.raises(ValueError, match='chord'):
        validate_proposal_intent(decision, 'open new fresh terminal window')


@pytest.mark.parametrize('approve_each_step', [False, True])
def test_report_terminal_window_sequence_runs_complete_chord_with_correct_review_policy(qtbot, approve_each_step):
    decisions = [
        Decision('action', 'Click plus to open a new tab', {'op': 'click', 'x': 40, 'y': 10},
                 risk='routine', expected_result='A new empty PowerShell tab opens.'),
        Decision('action', 'Use Ctrl+Shift+T', {'op': 'press', 'key': 'CTRL'},
                 risk='routine', expected_result='A new terminal tab opens.'),
        Decision('action', 'Use Ctrl+Shift+N', {'op': 'chord', 'keys': ['CTRL', 'SHIFT', 'N']},
                 risk='routine', expected_result='A new terminal window opens.'),
        Decision('unable', 'This simulated test verifies routing only'),
    ]
    engine, bridge, _ = controller(decisions)
    engine.config = replace(engine.config, approve_each_step=approve_each_step)
    engine.capture_requested.connect(lambda: engine.observation_ready(observation(), engine.generation))
    reviews = []

    def review(rid, text):
        reviews.append(text)
        QTimer.singleShot(0, lambda: engine.respond(rid, 'approve'))

    engine.approval_requested.connect(review)
    try:
        engine.submit('open new fresh terminal window')
        qtbot.waitUntil(lambda: not engine.active and engine.phase == 'idle', timeout=6000)
        assert [entry[0] for entry in bridge.executed] == [{'op': 'chord', 'keys': ['CTRL', 'SHIFT', 'N']}]
        assert len(reviews) == int(approve_each_step)
    finally:
        engine.close()


def test_word_typing_claim_cannot_emit_only_its_first_key():
    from monster.agent.validation import validate_proposal_intent
    bad = Decision('action', "Type 'Notepad' into the search box", {'op': 'press', 'key': 'N'}, risk='routine')
    with pytest.raises(ValueError, match='text'):
        validate_proposal_intent(bad, 'open new notepad document')
    validate_proposal_intent(replace(bad, action={'op': 'text', 'text': 'Notepad'}), 'open new notepad document')


@pytest.mark.parametrize("geometry_changed", [False, True])
def test_verification_receives_the_actual_pre_input_frame(qtbot, geometry_changed):
    engine, _bridge, model = controller([
        Decision('action', 'Open Start', {'op': 'press', 'key': 'WIN'}, risk='routine',
                 expected_result='The Start menu opens.'), Decision('unable', 'End simulated test')])
    engine.config = replace(engine.config, approve_each_step=False)
    before, after = observation('#ffffff'), observation('#dddddd')
    if geometry_changed:
        after = replace(after, bounds=Bounds(0, 0, 100, 100), displays=(Bounds(0, 0, 100, 100),))
    checks = []

    async def verify(*args):
        checks.append(args)
        return Verification('succeeded', 'Intermediate result verified, not overall task completion')

    model.verify_action = verify
    engine.capture_requested.connect(lambda: engine.observation_ready(
        after if engine.phase == 'verifying_capture' else before, engine.generation))
    try:
        engine.submit('open new notepad document')
        qtbot.waitUntil(lambda: not engine.active and engine.phase == 'idle', timeout=5000)
        assert checks[0][4] == after.png
        assert checks[0][7] == (None if geometry_changed else before.png)
    finally:
        engine.close()


@pytest.mark.parametrize('text', ["don't forget", "John's notes", "l'été"])
def test_quoted_typing_guard_preserves_apostrophes_inside_words(text):
    from monster.agent.validation import validate_proposal_intent
    validate_proposal_intent(Decision('action', f"Type '{text}' into the document",
                            {'op': 'text', 'text': text}), 'Write the requested text')


@pytest.mark.parametrize('instruction', [
    'close current upfront explorer window', 'close the current File Explorer window',
    'please close the frontmost explorer window', 'close current Windows Explorer window',
])
def test_explicit_foreground_explorer_close_is_recognized_and_rejects_digit(instruction):
    from monster.agent.validation import window_close_requested
    assert window_close_requested(instruction)
    engine, _, _ = controller([])
    engine.instruction = instruction
    engine.pending = Decision('action', 'Close current File Explorer window', {'op': 'press', 'key': '0'})
    with pytest.raises(ValueError, match='Alt\\+F4'):
        engine._prepare_action(engine.pending.action, observation())
    engine.pending = replace(engine.pending, action={'op': 'chord', 'keys': ['ALT', 'F4']})
    assert engine._prepare_action(engine.pending.action, observation()) == engine.pending.action
    engine.close()


@pytest.mark.parametrize('instruction', ['close all explorer windows', 'close explorer',
                                       'close current folder and delete it', 'close current upfront file'])
def test_explorer_close_recognition_does_not_expand_to_ambiguous_or_destructive_requests(instruction):
    from monster.agent.validation import window_close_requested
    assert not window_close_requested(instruction)


def test_report_explorer_close_rejects_zero_then_executes_one_reviewed_alt_f4(qtbot):
    engine, bridge, _ = controller([
        Decision('action', 'Close the current File Explorer window', {'op': 'press', 'key': '0'}, risk='sensitive'),
        Decision('action', 'Close the current File Explorer window using Alt+F4',
                 {'op': 'chord', 'keys': ['ALT', 'F4']}, risk='sensitive', expected_result='Explorer closes.'),
        Decision('complete', 'The original foreground window is closed'),
    ])
    engine.config = replace(engine.config, approve_each_step=False)
    reviews, finished = [], []
    engine.capture_requested.connect(lambda: engine.observation_ready(observation(), engine.generation))

    def review(rid, text):
        reviews.append(text)
        QTimer.singleShot(0, lambda: engine.respond(rid, 'approve'))

    engine.approval_requested.connect(review)
    engine.finished.connect(finished.append)
    try:
        engine.submit('close current upfront explorer window')
        qtbot.waitUntil(lambda: engine.phase == 'idle' and not engine.active, timeout=6000)
        assert [item[0] for item in bridge.executed] == [{'op': 'chord', 'keys': ['ALT', 'F4']}]
        assert bridge.executed[0][1] == 77
        assert len(reviews) == 2 and 'discard' in reviews[0]
        assert finished
    finally:
        engine.close()


def test_terminal_receipt_only_after_cleanup_and_requires_visual_and_human(qtbot):
    from monster.providers.base import Verification
    engine, _bridge, _ = controller([])
    reports = []
    engine.terminal_ready.connect(reports.append)
    assert engine.submit('Type harmless test text')
    engine.last_verification = Verification('succeeded', 'fake evidence')
    engine.human_result_confirmed = True
    engine._terminate('complete', 'test')
    assert reports == []
    qtbot.waitUntil(lambda: bool(reports))
    assert reports[0].cleanup_confirmed
    assert reports[0].visual_verified and reports[0].human_confirmed
    assert reports[0].run_generation < engine.generation
    engine.close()


def test_mission_effect_gate_prevents_execute_before_durable_ack(qtbot):
    engine,bridge,_=controller([])
    requests=[]
    engine.effect_requested.connect(requests.append)
    engine.action_gate=True
    assert engine.submit('Type harmless text')
    engine.job=None
    engine.observation=observation()
    engine.pending=Decision('action','type',{'op':'text','text':'safe'},'benign')
    engine._request_effect('dispatch',action={'op':'text','text':'safe'})
    assert requests and bridge.executed==[]
    engine.effect_reply({'nonce':requests[-1]['nonce'],'operation':'dispatch','allowed':False})
    qtbot.waitUntil(lambda:engine.phase=='idle')
    assert bridge.executed==[]
    engine.close()


def test_mission_provider_diagnostics_drop_denied_sensitive_proposals(qtbot):
    from monster.providers.ollama import OllamaProvider
    engine,_bridge,_=controller([])
    engine.action_gate=True
    assert engine.submit('Safe scratch instruction')
    engine.provider_factory=lambda config:OllamaProvider(config)
    provider=engine._provider(engine.run_diagnostics,'deciding')
    provider.diagnostic_callback('provider_structured_response',{},
        content={'action':{'op':'text','text':'password=private-test-value'},'summary':'private-test-value'})
    assert 'private-test-value' not in engine.diagnostic_snapshot().text()
    engine.cancel()
    qtbot.waitUntil(lambda:engine.phase=='idle')
    engine.close()


def test_report_new_notepad_document_chord_is_supported_and_requires_review():
    from monster.agent.validation import approval_reason, validate_proposal_intent

    decision = Decision('action', 'Create a new document using CTRL+N',
                        {'op': 'chord', 'keys': ['CTRL', 'N']}, risk='routine',
                        expected_result='A new empty Notepad document opens.')
    validate_proposal_intent(decision, 'create a new Notepad document and type hello')
    assert prepare_action(decision.action, observation()) == decision.action
    assert approval_reason(decision) is not None


def test_report_contradictory_shortcut_in_expected_result_is_rejected():
    from monster.agent.validation import validate_proposal_intent

    decision = Decision('action', 'Create a new document using a keyboard shortcut',
                        {'op': 'chord', 'keys': ['CTRL', 'HOME']}, risk='routine',
                        expected_result='I will use CTRL+N to create a new document.')
    with pytest.raises(ValueError, match='chord'):
        validate_proposal_intent(decision, 'create a new document and type hello')


def test_report_new_document_rejects_wrong_chord_then_dispatches_reviewed_ctrl_n(qtbot):
    decisions = [
        Decision('action', 'Create a new document using a keyboard shortcut',
                 {'op': 'chord', 'keys': ['CTRL', 'HOME']}, risk='routine',
                 expected_result='Use CTRL+N to create a new document.'),
        Decision('action', 'Create a new document using CTRL+N',
                 {'op': 'chord', 'keys': ['CTRL', 'N']}, risk='routine',
                 expected_result='A new empty Notepad document opens.'),
        Decision('unable', 'Simulation verifies shortcut routing only'),
    ]
    engine, bridge, _ = controller(decisions)
    engine.config = replace(engine.config, approve_each_step=False)
    engine.capture_requested.connect(lambda: engine.observation_ready(observation(), engine.generation))
    reviews = []

    def review(rid, text):
        reviews.append(text)
        QTimer.singleShot(0, lambda: engine.respond(rid, 'approve'))

    engine.approval_requested.connect(review)
    try:
        engine.submit('create new document in currently opening notepade and type hellow')
        qtbot.waitUntil(lambda: not engine.active and engine.phase == 'idle', timeout=6000)
        assert [entry[0] for entry in bridge.executed] == [{'op': 'chord', 'keys': ['CTRL', 'N']}]
        assert len(reviews) == 1
    finally:
        engine.close()


def test_information_task_completion_reports_model_answer(qtbot):
    engine, bridge, _ = controller(
        [Decision("complete", "Yiwu: 61F, cloudy, high 67F, low 58F")]
    )
    questions, finished = [], []
    engine.capture_requested.connect(
        lambda: engine.observation_ready(observation(), engine.generation)
    )
    engine.approval_requested.connect(lambda rid, text: questions.append((rid, text)))
    engine.finished.connect(finished.append)
    try:
        engine.submit("read today's forecast in the open Weather app")
        qtbot.waitUntil(lambda: len(questions) == 1)
        assert "61F, cloudy" in questions[0][1] and not bridge.executed
        engine.respond(questions[0][0], "approve")
        qtbot.waitUntil(lambda: bool(finished))
        assert "confirmed by you" in finished[0] and "61F, cloudy" in finished[0]
        assert engine.completion_summary == "Yiwu: 61F, cloudy, high 67F, low 58F"
    finally:
        engine.close()


def test_rejection_stop_names_the_last_rejection_reason(qtbot):
    bad = Decision(
        "action", "Click unchanged target", {"op": "click", "x": 20, "y": 20}, risk="routine"
    )
    engine, _, model = controller([bad] * 6)
    engine.config = replace(engine.config, approve_each_step=False)
    failures = []

    async def verify(*args):
        return Verification("failed", "Target did not respond")

    model.verify_action = verify
    engine.capture_requested.connect(
        lambda: engine.observation_ready(observation(), engine.generation)
    )
    engine.failed.connect(failures.append)
    try:
        engine.submit("click the target button")
        qtbot.waitUntil(lambda: bool(failures))
        assert "Last rejection:" in failures[0]
    finally:
        engine.close()


def _painted(rect_color_region=None, foreground_rect=None):
    image = QImage(100, 100, QImage.Format.Format_RGB32)
    image.fill(QColor("#ffffff"))
    if rect_color_region:
        x, y, w, h = rect_color_region
        for px in range(x, x + w):
            for py in range(y, y + h):
                image.setPixelColor(px, py, QColor("#000000"))
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, "PNG")
    png = bytes(data)
    bounds = Bounds(-100, 0, 100, 100)
    return Observation("frame", time.monotonic(), bounds, (bounds,), png,
                       hashlib.sha256(png).hexdigest(), 77, foreground_rect)


def test_activity_outside_the_target_window_does_not_block_the_recheck():
    window = Bounds(-100, 0, 50, 100)  # Left half of the capture, in physical pixels.
    action = {"op": "click", "x": 20, "y": 20}
    before = _painted(foreground_rect=window)
    spinner = _painted((70, 40, 25, 25), foreground_rect=window)  # Right half changed.
    details = {}
    assert scene_matches(before, spinner, action, diagnostics=details)
    assert details["reason"] == "target_unchanged"
    # Live content elsewhere inside the target window no longer blocks a click; a change
    # at the click target does.
    inside = _painted((5, 60, 25, 25), foreground_rect=window)
    assert scene_matches(before, inside, action)
    at_target = _painted((10, 10, 20, 20), foreground_rect=window)
    assert not scene_matches(before, at_target, action)
    moved = _painted(foreground_rect=Bounds(-90, 0, 50, 100))
    details = {}
    assert not scene_matches(before, moved, action, diagnostics=details)
    assert details["reason"] == "foreground_window_moved"
    # Without a known window rectangle the whole capture is still compared.
    assert not scene_matches(_painted(), _painted((70, 40, 25, 25)), action)


def test_repeat_rejection_tells_planner_to_check_whether_the_effect_already_happened(qtbot):
    click = Decision("action", "Select Full Screen", {"op": "click", "x": 20, "y": 20},
                     risk="routine")
    engine, bridge, model = controller([click, click, Decision("complete", "Full Screen selected")])
    engine.config = replace(engine.config, approve_each_step=False)
    verdicts = iter(["failed", "failed"])

    async def verify(*args):
        return Verification(next(verdicts, "succeeded"), "Radio state unclear")

    async def whole_task(*args):
        completion_checks.append(args)
        return Verification("succeeded", "Full Screen is selected")

    completion_checks = []
    model.verify_action = verify
    model.verify_completion = whole_task
    engine.capture_requested.connect(
        lambda: engine.observation_ready(observation(), engine.generation)
    )
    try:
        engine.submit("Select the Full Screen option in the open Screen Recorder window")
        qtbot.waitUntil(lambda: engine.phase == "confirming", timeout=5000)
        assert len(bridge.executed) == 1  # The repeated click was never dispatched.
        assert len(completion_checks) == 1  # Completion after a failed check was rechecked.
        assert any("intended effect of that action is already visible" in line
                   for line in model.history[-1])
    finally:
        engine.close()



def test_completion_after_failed_check_is_rejected_when_independent_check_disagrees(qtbot):
    click = Decision("action", "Select option", {"op": "click", "x": 20, "y": 20}, risk="routine")
    engine, bridge, model = controller([click, Decision("complete", "Done"),
                                        Decision("complete", "Done again")])
    engine.config = replace(engine.config, approve_each_step=False)
    failures = []

    async def verify(*args):
        return Verification("failed", "Option not selected")

    async def whole_task(*args):
        return Verification("failed", "Option still unselected")

    model.verify_action, model.verify_completion = verify, whole_task
    engine.capture_requested.connect(
        lambda: engine.observation_ready(observation(), engine.generation)
    )
    engine.failed.connect(failures.append)
    try:
        engine.submit("Select the option in the open window")
        qtbot.waitUntil(lambda: bool(failures), timeout=6000)
        assert len(bridge.executed) == 1 and not engine.human_result_confirmed
        assert any("independent whole-task check did not confirm" in line
                   for line in engine.history)
    finally:
        engine.close()


def test_win_key_is_not_held_back_by_activity_in_the_current_window():
    before, after = observation(), observation("#000000", foreground=88)
    details = {}
    assert scene_matches(before, after, {"op": "press", "key": "WIN"}, diagnostics=details)
    assert details["reason"] == "screen_independent_key"
    assert not scene_matches(before, after, {"op": "press", "key": "ENTER"})


def test_click_outside_a_busy_front_window_only_needs_its_target_unchanged():
    front = Bounds(-100, 0, 40, 100)  # Left part of the capture is the busy front window.
    before = replace(observation(), foreground_rect=front)
    image = QImage(100, 100, QImage.Format.Format_RGB32)
    image.fill(QColor("#ffffff"))
    for px in range(0, 40):
        for py in range(0, 100):
            image.setPixelColor(px, py, QColor("#000000"))  # The front window changed a lot.
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, "PNG")
    after = replace(before, png=bytes(data), sha256=hashlib.sha256(bytes(data)).hexdigest())
    details = {}
    assert scene_matches(before, after, {"op": "click", "x": 80, "y": 50}, diagnostics=details)
    assert details["reason"] == "target_outside_foreground"
    assert not scene_matches(before, after, {"op": "click", "x": 20, "y": 50})


def _painted_full(base, rect_pixels):
    image = QImage(100, 100, QImage.Format.Format_RGB32)
    image.fill(QColor("#ffffff"))
    for px, py in rect_pixels:
        image.setPixelColor(px, py, QColor("#000000"))
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, "PNG")
    return replace(base, png=bytes(data), sha256=hashlib.sha256(bytes(data)).hexdigest())


def test_live_content_in_the_target_window_does_not_block_input():
    # A browser new-tab feed animates much of the window between planning and input. What
    # the input needs is checked instead: the click target, or the same window in front.
    before = replace(observation(), foreground_rect=Bounds(-100, 0, 100, 100))
    feed = _painted_full(before, [(px, py) for px in range(50, 100) for py in range(50, 100)])  # 25%
    typing = {"op": "text", "text": "kla.example.com"}
    details = {}
    assert scene_matches(before, feed, {"op": "click", "x": 10, "y": 10}, diagnostics=details)
    assert details["reason"] == "target_unchanged"
    assert scene_matches(before, feed, typing)
    assert not scene_matches(before, feed, {"op": "click", "x": 75, "y": 75})  # Target changed.
    other = replace(feed, foreground=88)
    assert not scene_matches(before, other, typing)  # Another window came to the front.
    moved = replace(feed, foreground_rect=Bounds(-90, 0, 90, 100))
    assert not scene_matches(before, moved, typing)

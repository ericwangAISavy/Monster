"""Live workflow log and the console viewer."""

import json
import re

from monster.agent import live_log
from monster.agent.diagnostics import RunDiagnostics
from monster.providers.config import OllamaConfig
from monster.watch import Formatter

ANSI = re.compile(r"\033\[[0-9;]*m")


def plain(lines):
    return [ANSI.sub("", line) for line in lines]


def test_every_diagnostics_event_is_appended_to_the_live_log(tmp_path, monkeypatch):
    path = tmp_path / "logs" / "live.jsonl"
    monkeypatch.setattr(live_log, "SINK", live_log.LiveLog(path))
    run = RunDiagnostics("open notepad", OllamaConfig())
    run.add("subtask_started", "executing", index=0,
            content={"subtask": {"instruction": "Open Notepad", "done_when": "Notepad open"}})
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [r["event"] for r in records] == ["run_started", "subtask_started"]
    assert records[0]["instruction"] == "open notepad" and records[1]["run"] == run.run_id


def test_without_a_sink_nothing_is_written(tmp_path, monkeypatch):
    monkeypatch.setattr(live_log, "SINK", None)
    RunDiagnostics("x", OllamaConfig()).add("proposal", "deciding")
    assert not list(tmp_path.iterdir())


def test_the_viewer_shows_the_workflow_and_a_cost_summary():
    f = Formatter()
    shown = []
    for record in [
        {"event": "run_started", "instruction": "apply for the job", "provider": "router", "run": "abcdef123"},
        {"event": "orchestration_result", "elapsed_s": 6.1, "content": {
            "status": "next", "evidence": "Edge open", "next_subtask": "Click Apply",
            "success_criterion": "Sign In form visible"}},
        {"event": "model_routed", "elapsed_s": 6.1, "details": {
            "role": "orchestrate", "model": "haiku", "reason": "primary", "elapsed_s": 5.9,
            "spent_today_usd": 0.3}},
        {"event": "provider_model_response", "elapsed_s": 7.0, "details": {"elapsed_s": 1.2, "cost_usd": 0.0001},
         "content": {"answers": {"main": 0.93, "human_check": 0.0}}},
        {"event": "proposal", "elapsed_s": 11.0, "content": {"proposal": {
            "kind": "action", "summary": "Click Apply", "action": {"op": "click", "x": 300, "y": 780},
            "previous_step": {"status": "succeeded", "evidence": "page loaded"}}}},
        {"event": "scene_recheck_result", "elapsed_s": 11.1, "details": {
            "matched": False, "comparison": {"reason": "target_patch_changed"}}},
        {"event": "task_terminated", "elapsed_s": 40.0, "details": {"status": "error"},
         "content": {"reason": "Stopped incomplete: sign-in needed"}},
    ]:
        shown += plain(f.lines(record))
    text = "\n".join(shown)
    assert "TASK  apply for the job" in text
    assert "orchestrator → next" in text and "next: Click Apply" in text
    assert "orchestrate haiku" in text and "5.9s" in text
    assert "jev 1.2s  main=0.93" in text
    assert "previous step succeeded: page loaded" in text and "click (300,780)" in text
    assert "screen changed before input (target_patch_changed)" in text
    assert "■ error" in text and "orchestrate 1× 6s" in text and "task cost $0.0001" in text

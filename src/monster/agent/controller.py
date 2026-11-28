"""Experimental visual loop with configurable step review and human-confirmed completion."""

import json
import re
from pathlib import Path
import time
import uuid
from collections import OrderedDict
from copy import deepcopy
from dataclasses import asdict, is_dataclass, replace

from PySide6.QtCore import QTimer, Signal

from monster.agent.diagnostics import RunDiagnostics
from monster.agent.input_bridge import InputBridge
from monster.agent.keyboard import terminal_window_requested
from monster.agent.metrics import OperationTimings
from monster.agent.progress import (
    action_description,
    action_signature,
    app_activation_candidate,
    application_search_query,
    draft_only,
    drawing_requested,
    equivalent_action,
    history_window,
    needs_text_target_check,
    validate_draft_action,
)
from monster.agent.validation import (
    approval_reason,
    prepare_action,
    scene_matches,
    single_click_requested,
    validate_proposal_intent,
    window_close_requested,
)
from monster.context.secrets import Secrets
from monster.lifecycle import State, TaskController
from monster.providers.jobs import ProviderJobs
from monster.providers.claude_code import provider_for
from monster.providers.ollama import OllamaProvider


VERIFY_RETAKES = 1  # Later looks at a failed/uncertain step before accepting it.
LAUNCH_RETAKES = 2  # App windows can take longer to appear.
DRAWING_TARGET_RETRIES = 2  # Re-plans after an uncertain canvas check before stopping.
# Orchestrator budgets: a planned task gets more room overall, each subtask less.
ORCHESTRATED_TASK_MS = 1200000  # 20 minutes: long forms
MAX_SUBTASKS = 20
MAX_PLAN_REVISIONS = 2
MAX_TASK_ACTIONS = 80
MAX_TASK_CALLS = 150
SUBTASK_ACTIONS = 12
SUBTASK_CALLS = 20
PLANNER_CHECK_DELAY_MS = 700  # Let the UI settle before the planner judges a routine step.
BATCH_STEP_DELAY_MS = 300  # Between keyboard follow-ups (Start search, address bar, ...).
# Lean pipeline: watch the screen locally until it stops changing instead of fixed waits
# and extra model "look again" calls.
SETTLE_FIRST_MS = 150
SETTLE_INTERVAL_MS = 150
SETTLE_MAX_S = 1.5
LAUNCH_SETTLE_MAX_S = 6.0  # After launching an app, wait this long for its window.
MAX_CONSECUTIVE_FAILED_SUBTASKS = 3
ORCHESTRATION_RETRIES = 2  # Re-ask after an invalid orchestrator reply before stopping.
CONTEXT_CHARS = 6000  # Context handed to one subtask's planning calls.
# Jev's screen answers: at least YES reads as yes, at most NO as no, between is unsettled.
JEV_YES, JEV_NO = 0.7, 0.3
# Tasks whose result is information to report need the orchestrator's written answer.
INFORMATION_TASK = re.compile(
    r"(?i)\b(check|read|look up|lookup|find out|what|which|how many|how much|tell me|"
    r"report|summari[sz]e|list|show me|get me|search for)\b")
CAPTURE_RETRIES = 2  # A failed screen capture is retried this many times...
CAPTURE_RETRY_MS = 500  # ...after this pause, before the task fails.
SHORT_TEXT_CHARS = 2500  # A project text this short is passed whole, not searched.
SHORT_TEXT_BUDGET = 4000  # At most this much whole short text per subtask.
UNCERTAIN_REVIEW = "The model is uncertain about this action's target or effect."


class SupervisedController(TaskController):
    effect_requested = Signal(object)
    terminal_ready = Signal(object)  # ExecutionReport, emitted only after cleanup.
    capture_requested = Signal()
    preview_ready = Signal(object)
    worker_owned = Signal(bool)
    is_supervised = True

    def __init__(self, config, provider_factory=provider_for, input_bridge=None, parent=None):
        super().__init__(parent)
        self.config, self.provider_factory = config, provider_factory
        self.timings = OperationTimings()
        self.run_diagnostics = None
        self.log_frame = self.planned_frame = None
        self.scene_details = {}
        self.model_diagnostic_origins = OrderedDict()
        self.input_diagnostic_origins = OrderedDict()
        self.jobs = ProviderJobs(self)
        self.jobs.completed.connect(self._model_result)
        self.jobs.diagnostic.connect(self._background_diagnostic)
        self.input = input_bridge or InputBridge(parent=self)
        self.input.completed.connect(self._input_result)
        self.input.interrupted.connect(self.cancel)
        if hasattr(self.input, "diagnostic"):
            self.input.diagnostic.connect(self._worker_diagnostic)
        self.approval_requested.connect(
            lambda rid, text: self._record("review_requested", request_id=rid,
                                          content={"question": text})
        )
        self.clarification_requested.connect(
            lambda rid, text: self._record("clarification_requested", request_id=rid,
                                          content={"question": text})
        )
        self.active = self.paused = False
        self.generation = 0
        self.phase = "idle"
        self.mission_cancel_event = None
        self.action_gate = False
        self.mission_review_limit = None
        self.review_count = 0
        self.effect_action_id = None
        self.effect_review_id = None
        self.effect_wait_nonce = None
        self.job = self.input_job = None
        self.question_id = None
        self.observation = self.pending = None
        self.history = []
        self.actions = self.calls = self.stale = 0
        self.cleanup_blocked = False
        self.failed_actions = []
        self.inserted_text = set()
        self.typed_since_click = set()
        self.launch_query_pending = None
        self.launch_activation_attempted = False
        self.launch_reconciliations = 0
        self.verification_launch_activation = False
        self.verification_expected = None
        self.last_verification = None
        self.verification_retakes = 0
        self.verification_before = self.verification_before_frame = None
        self.verification_retry_scene = None
        self.last_verified_proposal = None
        self.reviewed_proposal = None
        self.draft_target_proposal = None
        self.drawing_target_proposal = None
        self.task_foreground = None
        self.human_confirmed_focus = False
        self.close_dispatched = False
        self.single_click_policy = False
        self.single_click_dispatched = False
        self.recovery_attempts = self.rejected_proposals = self.verification_calls = 0
        self.trace = []
        self.restore_focus = None
        self.scheduled_capture = None
        self.capture_timer = QTimer(self)
        self.capture_timer.setSingleShot(True)
        self.capture_timer.timeout.connect(self._delayed_capture)
        self.deadline = QTimer(self)
        self.deadline.setSingleShot(True)
        self.deadline.timeout.connect(lambda: self.fail("Five-minute task limit reached."))
        self.approval_timer = QTimer(self)
        self.approval_timer.setSingleShot(True)
        self.approval_timer.timeout.connect(
            lambda: self.fail("Review expired; no additional input was authorized.")
        )
        self.terminal = None
        self.terminal_report = None
        self.human_result_confirmed = False
        self.input_may_have_occurred = False
        self.instruction = ""
        self.goal = ""
        self.orchestrated = False
        self.lean = False
        self.criteria = None
        # Context: the store (installed by the app), this command's temporary bundle (set by
        # the remote bridge before submit) and the projects the orchestrator chose.
        self.context_store = None
        self.context_bundle_id = None
        self.context_projects = []
        self.secrets = Secrets()  # Stored passwords: models see placeholders only.
        self.settle_prev = None
        self.settle_started = 0.0
        self.plan = None
        # Callable(physical_action, foreground, task) -> protected app name or None.
        # The app installs the native guard; tests run without one.
        self.window_guard = None
        self.unverified = None  # Routine step awaiting the planner's merged check.
        self.canvas_cache = None  # Last canvas verified ready: window, rect, canvas box.
        self.batch = []  # Keyboard follow-ups still to send for the current decision.
        self.batch_follow_up = False  # True while a batched follow-up is checked and sent.

    def submit(self, instruction):
        if (
            self.active
            or self.phase == "closing"
            or self.cleanup_blocked
            or not instruction.strip()
        ):
            return False
        self.effect_action_id = self.effect_review_id = self.effect_wait_nonce = None
        self.review_count = 0
        self.timings.reset()
        self.instruction = instruction.strip()[:2000]
        self.single_click_policy = single_click_requested(self.instruction)
        self.run_diagnostics = RunDiagnostics(instruction.strip(), self.config, content_free=self.action_gate)
        self.log_frame = self.planned_frame = None
        self.run_diagnostics.add(
            "task_started", "opening", draft_policy=draft_only(self.instruction),
            content={"effective_instruction": self.instruction},
            instruction_truncated_for_execution=instruction.strip() != self.instruction,
            close_policy=window_close_requested(self.instruction),
            single_click_policy=self.single_click_policy,
            limits={"input_transactions": 10, "planning_calls": 20, "task_seconds": 300,
                    "review_seconds": 60, "invalid_proposals": 3},
        )
        self.active, self.paused = True, False
        self.generation += 1
        self.run_generation = self.generation
        self._reset_step_state()
        self.verification_calls = 0
        self.trace = []
        self.actions = self.calls = self.stale = 0
        self.terminal = None
        self.terminal_report = None
        self.human_result_confirmed = False
        self.input_may_have_occurred = False
        # Orchestrator: plan the whole task as subtasks, then run each with the step loop.
        self.goal = self.instruction
        self.lean = getattr(self.config, "pipeline", "classic") == "lean" and not self.action_gate
        self.orchestrated = self.lean or (
            bool(getattr(self.config, "orchestrate", False)) and not self.action_gate)
        self.criteria = None
        self.consecutive_failures = 0
        self.orchestration_retries = 0
        self.orchestration_note = None
        self.context_projects = []
        self.secrets.clear()
        self.plan = None
        self.plan_index = 0
        self.subtask_results = []
        self.plan_revisions = self.subtasks_started = 0
        self.subtask_base_actions = self.subtask_base_calls = 0
        self.final_summary = None
        self.active_changed.emit(True)
        self.paused_changed.emit(False)
        self.state_changed.emit(State.THINKING)
        self.stage_changed.emit("Starting")
        self.deadline.start(ORCHESTRATED_TASK_MS if self.orchestrated else 300000)
        self.phase = "opening"
        # GUI releases its stop registration before the child registers it. No
        # automated input can be armed before the child reports ready.
        self.worker_owned.emit(True)
        self.input_job = self._start_input("open")
        return True

    def _reset_step_state(self):
        """Everything the step loop learns while working on one (sub)task."""
        self.history = []
        self.failed_actions = []
        self.inserted_text = set()
        self.typed_since_click = set()
        self.launch_query_pending = None
        self.launch_activation_attempted = False
        self.launch_reconciliations = 0
        self.verification_launch_activation = False
        self.verification_expected = None
        self.last_verification = None
        self.verification_retakes = 0
        self.verification_before = self.verification_before_frame = None
        self.verification_retry_scene = None
        self.last_verified_proposal = None
        self.reviewed_proposal = None
        self.draft_target_proposal = None
        self.drawing_target_proposal = None
        self.task_foreground = None
        self.human_confirmed_focus = False
        self.close_dispatched = False
        self.single_click_dispatched = False
        self.recovery_attempts = self.rejected_proposals = 0
        self.completion_summary = None
        self.last_rejection = None
        self.completion_recheck = self.completion_recheck_used = False
        self.drawing_target_retries = 0
        self.stale = 0
        self.launch_from = self.last_dispatched = None
        self.screen_check_due = False
        self.screen_check_observation = None
        self.jev_job = self.jev_for = self.jev_step_ok = None
        self.unverified = None
        self.canvas_cache = None
        self.batch = []
        self.batch_follow_up = False

    # ---- orchestrator -------------------------------------------------------
    @property
    def plan_active(self):
        return self.orchestrated and self.plan is not None

    def _plan_text(self):
        return "\n".join(f"{i + 1}. {item['instruction']} (done when: {item['done_when']})"
                         for i, item in enumerate(self.plan or ()))

    def _start_subtask(self, index):
        if (self.subtasks_started >= MAX_SUBTASKS or self.actions >= MAX_TASK_ACTIONS
                or self.calls >= MAX_TASK_CALLS):
            self._end_plan("error", "Stopped incomplete: the task's overall step budget was used "
                                    "up before it finished.")
            return
        self.plan_index = index
        self.subtasks_started += 1
        item = self.plan[index]
        self._reset_step_state()
        self.instruction = item["instruction"]
        self.single_click_policy = single_click_requested(self.instruction)
        self.subtask_base_actions, self.subtask_base_calls = self.actions, self.calls
        self._record("subtask_started", index=index, total=len(self.plan),
                     content={"subtask": item})
        self.trace.append(f"Subtask {index + 1}/{len(self.plan)}: {item['instruction'][:120]}")
        self.stage_changed.emit(f"Step {index + 1}/{len(self.plan)}")
        self.phase = "observing"
        self._capture()

    def _subtask_finished(self, succeeded, message):
        """Record a subtask's outcome; continue the plan or ask the orchestrator what next."""
        item = self.plan[self.plan_index]
        outcome = {"subtask": item["instruction"], "succeeded": succeeded,
                   "report": (self.completion_summary if succeeded else message) or message}
        if self.lean:
            outcome["success_criterion"] = item["done_when"]
            self.consecutive_failures = 0 if succeeded else self.consecutive_failures + 1
        self.subtask_results.append(outcome)
        self._record("subtask_finished", index=self.plan_index, succeeded=succeeded,
                     content={"result": outcome})
        if self.lean:
            # The orchestrator's next look is the independent check of this subtask.
            self.phase = "orchestrating_capture"
            self.stage_changed.emit("Orchestrating")
            self._capture()
            return
        if succeeded and self.plan_index + 1 < len(self.plan):
            self._start_subtask(self.plan_index + 1)
            return
        self.phase = "assessing_capture"
        self.stage_changed.emit("Reviewing")
        self._capture()

    def _plan_assessed(self, result):
        decision, summary = result["decision"], result["summary"]
        self._record("plan_assessed", decision=decision,
                     content={"summary": summary, "subtasks": result["subtasks"]})
        if decision == "next" and self.plan_index + 1 < len(self.plan):
            self._start_subtask(self.plan_index + 1)
        elif decision == "revise":
            if self.plan_revisions >= MAX_PLAN_REVISIONS:
                self._end_plan("error", "Stopped incomplete: the plan was already revised "
                                        f"{MAX_PLAN_REVISIONS} times. Last finding: " + summary)
                return
            self.plan_revisions += 1
            self.plan = self.plan[:self.plan_index + 1] + result["subtasks"]
            self._record("plan_revised", revision=self.plan_revisions,
                         content={"plan": self.plan})
            self._start_subtask(self.plan_index + 1)
        elif decision == "done" or (decision == "next" and self.subtask_results
                                    and self.subtask_results[-1]["succeeded"]):
            self.final_summary = summary
            if self.hands_free:
                self._end_plan("complete", "Completed · plan finished and checked")
            else:
                self.phase = "final_confirming"
                self.question_id = uuid.uuid4().hex
                self.state_changed.emit(State.WAITING)
                self.approval_requested.emit(
                    self.question_id,
                    "Confirm the visible result meets your task:\n" + self.goal
                    + "\nMonster reports: " + summary + "\nApprove only after inspecting it.")
                self.approval_timer.start(60000)
        else:
            self._end_plan("error", "Stopped incomplete: " + summary)

    def _orchestrated_next(self, result):
        """Lean orchestrator verdict: finished, one next subtask, or stop."""
        self.criteria = self.criteria or result["success_criteria"]
        self.orchestration_retries, self.orchestration_note = 0, None
        self._record("orchestration_result", status=result["status"], content=result)
        if not self.context_projects and result.get("projects") and self.context_store is not None:
            known = {p["id"] for p in self.context_store.list_projects()}
            self.context_projects = [pid for pid in result["projects"] if pid in known][:5]
            self._record("context_projects_chosen", projects=self.context_projects)
        if result["status"] == "done":
            self._finish_with_answer(result["answer"] or result["evidence"])
        elif result["status"] == "stop":
            self._end_plan("error", "Stopped incomplete: " + result["evidence"])
        elif self.consecutive_failures >= MAX_CONSECUTIVE_FAILED_SUBTASKS:
            self._end_plan("error", "Stopped incomplete: the last "
                                    f"{MAX_CONSECUTIVE_FAILED_SUBTASKS} subtasks all failed. "
                                    "Last finding: " + result["evidence"])
        else:
            item = {"instruction": result["next_subtask"], "done_when": result["success_criterion"]}
            item.update(self._fetch_context(result))
            self.plan = (self.plan or []) + [item]
            self._start_subtask(len(self.plan) - 1)

    # ---- context --------------------------------------------------------------
    def _bundle_documents(self):
        if self.context_store is None or not self.context_bundle_id:
            return []
        return self.context_store.documents(bundle_id=self.context_bundle_id)

    def _context_overview(self):
        """What the orchestrator sees: the project catalog (until it chose projects, then
        only those) and this command's temporary context, plus up to two of its images."""
        store = self.context_store
        if store is None:
            return None, []
        overview = {}
        projects = store.catalog()
        self._collect_secrets([p["id"] for p in projects])
        redact = self.secrets.redact
        if self.context_projects:
            projects = [p for p in projects if p["id"] in self.context_projects]
        if projects:
            key = "selected_projects" if self.context_projects else "projects"
            overview[key] = [
                {"id": p["id"], "name": p["name"], "instructions": redact(p["instructions"][:400]),
                 "files": [{"name": f["name"], "kind": f["kind"], "summary": redact(f["summary"][:160])}
                           for f in p["files"][:15]]}
                for p in projects[:20]]
            if self.context_projects:
                # Answer sheets are small: plan with the real values, not just a summary.
                overview["project_texts"] = [
                    {"name": d["name"], "text": d["text"]} for d in self._short_project_texts()]
        temporary, images = [], []
        for document in self._bundle_documents():
            entry = {"name": document["name"], "kind": document["kind"],
                     "summary": redact(document["summary"][:160])}
            if document["kind"] in {"text", "file"}:
                entry["text"] = redact((store.document_text(document["id"]) or "")[:1500])
            temporary.append(entry)
            if document["kind"] == "image" and len(images) < 2:
                images.append(self._document_image(document))
        if temporary:
            overview["temporary"] = temporary
        if overview and self.secrets.note():
            overview["stored_password"] = self.secrets.note()
        return (overview or None), [image for image in images if image]

    def _collect_secrets(self, project_ids=None):
        """Learn stored passwords before any text reaches a model (so search snippets that
        cut a password line are redacted too)."""
        store = self.context_store
        documents = self._bundle_documents()
        for project_id in project_ids if project_ids is not None else self.context_projects:
            documents += store.documents(project_id=project_id)
        for document in documents:
            if document["kind"] in {"text", "file"}:
                self.secrets.collect(store.document_text(document["id"]) or "")

    def _short_project_texts(self):
        """Full text of the chosen projects' short documents (answer sheets, notes)."""
        store = self.context_store
        if store is None or not self.context_projects:
            return []
        result, budget = [], SHORT_TEXT_BUDGET
        for project_id in self.context_projects:
            for document in store.documents(project_id=project_id):
                if document["kind"] not in {"text", "file"}:
                    continue
                text = (store.document_text(document["id"]) or "").strip()
                if text and len(text) <= SHORT_TEXT_CHARS and len(text) <= budget:
                    result.append({"name": document["name"], "text": self.secrets.redact(text)})
                    budget -= len(text)
        return result

    @staticmethod
    def _document_image(document):
        try:
            return (document["name"], Path(document["path"]).read_bytes())
        except (OSError, TypeError):
            return None

    def _fetch_context(self, result):
        """Local lookup (no model call) of what the next subtask needs."""
        store = self.context_store
        if store is None or not (self.context_projects or self.context_bundle_id):
            return {}
        bundle_ids = [self.context_bundle_id] if self.context_bundle_id else []
        self._collect_secrets()
        parts, images = [], []
        for project in store.list_projects():
            if project["id"] in self.context_projects and project["instructions"].strip():
                parts.append("[" + project["name"] + " / instructions] "
                             + project["instructions"][:600])
        for document in self._short_project_texts():
            parts.append("[" + document["name"] + "] " + document["text"])
        query = (result.get("context_query") or "").strip()
        if query:
            for hit in store.search(query, project_ids=self.context_projects,
                                    bundle_ids=bundle_ids, limit=4):
                parts.append("[" + hit["name"] + "] " + hit["text"])
        wanted = {name.lower() for name in result.get("use_documents") or ()}
        if wanted:
            documents = self._bundle_documents() + [
                d for pid in self.context_projects for d in store.documents(project_id=pid)]
            for document in documents:
                if document["name"].lower() not in wanted:
                    continue
                if document["kind"] == "image":
                    image = self._document_image(document) if len(images) < 2 else None
                    if image:
                        images.append(image)
                else:
                    text = store.document_text(document["id"]) or ""
                    parts.append("[" + document["name"] + "] " + text[:2500])
        context_text = self.secrets.redact("\n".join(parts))[:CONTEXT_CHARS]
        if self.secrets.note():
            context_text = self.secrets.note() + "\n" + context_text
        uploads = []
        for name, document_id in store.uploadable(project_ids=self.context_projects,
                                                  bundle_ids=bundle_ids)[:8]:
            try:
                uploads.append(f"{name} -> {store.upload_path(document_id)}")
            except (OSError, ValueError):
                continue
        if uploads:
            # Listed after the snippets so the trimming above never cuts a path off.
            context_text += ("\nFiles you can upload (in the Open dialog, type the full path "
                             "into the File name box and press ENTER):\n" + "\n".join(uploads))
        if context_text or images:
            self._record("context_fetched", characters=len(context_text), images=len(images),
                         content={"query": query, "documents": sorted(wanted)})
        return {"context_text": context_text, "context_images": images}

    def _finish_with_answer(self, summary):
        self.final_summary = summary
        if self.hands_free:
            self._end_plan("complete", "Completed · task criteria met")
            return
        self.phase = "final_confirming"
        self.question_id = uuid.uuid4().hex
        self.state_changed.emit(State.WAITING)
        self.approval_requested.emit(
            self.question_id,
            "Confirm the visible result meets your task:\n" + self.goal
            + "\nMonster reports: " + summary + "\nApprove only after inspecting it.")
        self.approval_timer.start(60000)

    def _end_plan(self, kind, message):
        if kind == "complete":
            self.completion_summary = self.final_summary
            self._terminate("complete", self._completion_message(message))
        else:
            self._terminate("error", message)
    def _record(self, event, *, content=None, **details):
        if self.action_gate:
            content = None  # Mission audit is content-free even before a proposal is denied.
        if self.run_diagnostics is not None:
            self.run_diagnostics.add(event, self.phase, content=content,
                                     planning_call=self.calls, step=self.actions,
                                     generation=self.generation, **details)

    def _remember_diagnostic_origin(self, origins, job):
        if self.run_diagnostics is None:
            return
        origins[job] = (self.run_diagnostics.run_id, self.phase, self.calls,
                        self.actions, self.generation)
        while len(origins) > 128:
            origins.popitem(last=False)

    def _bound_diagnostic(self, event, origins, source_job, channel):
        if self.run_diagnostics is None:
            return
        origin = origins.get(source_job)
        if origin is None or origin[0] != self.run_diagnostics.run_id:
            self._record("diagnostic_ignored", channel=channel, source_job=source_job,
                         source_run_id=origin[0] if origin else None,
                         reason="stale_run" if origin else "unknown_source_job")
            return
        run_id, stage, call, step, generation = origin
        field = "evidence" if channel == "model" else "worker"
        name = "background_exception" if channel == "model" else "worker_event"
        self.run_diagnostics.add(
            name, stage if channel == "model" else self.phase,
            source_run_id=run_id, source_job=source_job, source_stage=stage,
            planning_call=call, step=step, generation=generation,
            delivery_phase=self.phase, **{field: event},
        )

    def _background_diagnostic(self, event):
        self._bound_diagnostic(event, self.model_diagnostic_origins, event.get("job"), "model")

    def _worker_diagnostic(self, event):
        if self.action_gate and event.get("event") == "dispatch_to_worker" and event.get("job") == self.input_job:
            self._effect_event("started")
        self._bound_diagnostic(event, self.input_diagnostic_origins,
                               event.get("job", event.get("source_open_job")), "input")

    def diagnostic_snapshot(self, *, include_content=True):
        if self.run_diagnostics is None:
            return None
        return self.run_diagnostics.snapshot(include_content=include_content, summary={
            "accepted_transactions": self.actions, "planning_calls": self.calls,
            "visual_checks": self.verification_calls, "scene_rejections": self.stale,
            "phase_at_snapshot": self.phase, "active": self.active,
            "cleanup_blocked": self.cleanup_blocked, "timings": deepcopy(self.timings.totals),
            "pending_model_job": self.job, "pending_input_job": self.input_job,
            "pending_review_id": self.question_id,
        })

    def record_start_failure(self, instruction, reason, *, stage="initial_focus"):
        if self.active or self.phase == "closing":
            return
        self.timings.reset()
        self.actions = self.calls = self.verification_calls = self.stale = 0
        self.trace = []
        self.run_diagnostics = RunDiagnostics(instruction.strip(), self.config)
        self.run_diagnostics.add("startup_failed", stage, content={"reason": reason}, worker_started=False)
        self.run_diagnostics.end("error", stage, reason, cleanup_confirmed=None)

    def _start_model(self, operation):
        stage = {
            "probing": "probe", "deciding": "planning",
            "comparing": "recheck", "verifying": "verification",
            "checking_target": "target_check", "checking_completion": "verification",
            "checking_drawing_target": "target_check", "checking_launch": "verification",
            "planning": "orchestration", "assessing": "orchestration",
            "orchestrating": "orchestration", "screen_check": "verification",
        }[self.phase]
        job = self.jobs.start(operation)
        self._remember_diagnostic_origin(self.model_diagnostic_origins, job)
        self.timings.begin(("model", job), stage)
        self._record("model_requested", job=job, operation=stage)
        return job

    def _start_input(self, operation, *args):
        if operation == "execute":
            self.input_may_have_occurred = True
        job = self.input.submit(operation, *args)
        self._remember_diagnostic_origin(self.input_diagnostic_origins, job)
        self.timings.begin(("input", job), "startup" if operation == "open" else "dispatch")
        self._record("input_requested", job=job, operation=operation)
        return job

    def _input_result(self, job, result, error):
        if job != self.input_job:
            self._record("input_result_ignored", source_job=job)
            return
        receipt = (
            {key: result[key] for key in ("status", "events", "error", "error_source", "cleanup_ok", "cursor_physical_after", "cursor_observation_error") if key in result}
            if isinstance(result, dict) else {"confirmed": bool(result)}
        )
        self._record("input_result", job=job, receipt=receipt,
                     content={"error": error} if error else None)
        successful = not error and bool(result)
        if self.phase == "executing" and self.action_gate:
            self._effect_event("receipt", inserted=not error and isinstance(result, dict)
                               and result.get("status") == "inserted")
        if self.phase == "executing":
            successful = successful and result.get("status") == "inserted"
        self.timings.finish(("input", job), "completed" if successful else "failed")
        self.input_job = None
        if self.phase == "closing":
            self.phase = "idle"
            self.cleanup_blocked = bool(error or not result)
            if self.run_diagnostics is not None:
                self.run_diagnostics.outcome["cleanup_confirmed"] = not self.cleanup_blocked
                self.run_diagnostics.outcome["cleanup_failed"] = self.cleanup_blocked
                if self.cleanup_blocked:
                    self.run_diagnostics.outcome["primary"] = {
                        key: self.run_diagnostics.outcome[key] for key in ("status", "stage", "reason")
                    }
                    self.run_diagnostics.outcome.update(
                        status="error", stage="closing", reason="Input cleanup unconfirmed. Inspect held input and restart Monster."
                    )
            self._record("cleanup_result", confirmed=not self.cleanup_blocked)
            self.worker_owned.emit(False)
            if self.cleanup_blocked:
                self.state_changed.emit(State.ERROR)
                self.failed.emit(
                    "Input cleanup unconfirmed. Inspect held input and restart Monster."
                )
            elif self.terminal:
                kind, text = self.terminal
                self.state_changed.emit(
                    State.COMPLETED
                    if kind == "complete"
                    else State.ERROR
                    if kind == "error"
                    else State.IDLE
                )
                (
                    self.finished
                    if kind == "complete"
                    else self.failed
                    if kind == "error"
                    else self.status
                ).emit(text)
            if self.terminal_report is not None:
                report = replace(self.terminal_report, cleanup_confirmed=not self.cleanup_blocked)
                self.terminal_report = None
                self.terminal_ready.emit(report)
            return
        if not self.active or self.paused:
            return
        if error:
            self.fail(error)
        elif self.phase == "opening":
            self._probe()
        elif self.phase == "executing":
            if result.get("status") != "inserted":
                self.fail(
                    "Input outcome is partial/unknown. Inspect the desktop; no automatic retry."
                )
                return
            self.actions += 1
            self.batch_follow_up = False
            self.verification_retakes = 0
            self.verification_before = self.observation
            self.verification_before_frame = self.log_frame
            self.verification_retry_scene = None
            action = dict(self.pending.action)
            query = application_search_query(self.instruction, action)
            if query:
                self.launch_query_pending = query
                self._record('app_launch_stage', stage_name='query_inserted')
            self.verification_launch_activation = bool(
                self.launch_query_pending and app_activation_candidate(self.pending)
            )
            if self.verification_launch_activation:
                self.launch_activation_attempted = True
            if action == {"op": "chord", "keys": ["ALT", "F4"]}:
                self.close_dispatched = True
            if action["op"] == "click":
                self.single_click_dispatched = True
                self.typed_since_click = set()  # Focus may now be in another field.
            if action["op"] == "text":
                self.inserted_text.add(action_signature(action))
                self.typed_since_click.add(action_signature(action))
            self.history.append(
                f"Step {self.actions}: input inserted, not yet visually verified. "
                f"Action: {json.dumps(action, ensure_ascii=False)}. "
                f"Expected: {self.pending.expected_result or self.pending.summary}"
            )
            self.trace.append(f"Step {self.actions}: {action_description(action)}; input inserted.")
            if action["op"] != "drag":
                self.canvas_cache = None  # A tool or window change may follow any other input.
            if self.batch:
                follow_up = self.batch.pop(0)
                self.batch_follow_up = True
                self.pending = replace(self.pending, action=follow_up, then=())
                self._record("batch_step", remaining=len(self.batch), content={"action": follow_up})
                self.phase = "batch_capture"
                self._schedule_capture(BATCH_STEP_DELAY_MS)
                return
            if self.lean:
                self.unverified = deepcopy(self.pending)
                self.settle_prev = None
                self.settle_started = time.monotonic()
                self.phase = "settling"
                self._schedule_capture(SETTLE_FIRST_MS)
                return
            if self._planner_can_check(action):
                self.unverified = deepcopy(self.pending)
                self._record("verification_deferred", action=action["op"])
                self.phase = "observing"
                self._schedule_capture(PLANNER_CHECK_DELAY_MS)
                return
            self.phase = "verifying_capture"
            self._schedule_capture()

    def _provider(self, diagnostics, stage, call=0, step=0):
        provider = self.provider_factory(self.config)
        if isinstance(provider, OllamaProvider):
            provider.diagnostic_callback = lambda event, details, content=None: diagnostics.add(
                event, stage, content=content, planning_call=call, step=step, **details
            )
        if hasattr(provider, "hints"):
            provider.hints = self._routing_hints()
        return provider

    def _routing_hints(self):
        """How hard the current work is, for a provider that picks models per call."""
        item = self.plan[self.plan_index] if self.plan_active and self.plan else {}
        context = item.get("context_text") or ""
        return {
            "failures": self.recovery_attempts + self.rejected_proposals,
            "subtask_retry": bool(self.lean and self.consecutive_failures),
            "orchestration_retry": bool(self.lean and self.orchestration_retries),
            "drawing": bool(self.instruction and self._drawing_task()),
            "large_context": len(context) > 1500,
            "upload": "Files you can upload" in context and any(
                word in (self.instruction or "").lower() for word in ("attach", "upload", "resume")),
        }

    def _probe(self):
        self.phase = "probing"
        self.state_changed.emit(State.THINKING)
        self.stage_changed.emit("Model check")
        diagnostics = self.run_diagnostics
        self.job = self._start_model(
            lambda: self._provider(diagnostics, "probing").probe(self.config.model)
        )

    def _schedule_capture(self, delay_ms=350):
        self.scheduled_capture = (self.generation, self.phase)
        self.capture_timer.start(delay_ms)

    def _delayed_capture(self):
        expected = self.scheduled_capture
        self.scheduled_capture = None
        if expected == (self.generation, self.phase):
            self._capture()

    @property
    def hands_free(self):
        return self.config.hands_free and not self.action_gate

    def _capture(self):
        if self.active and not self.paused and self.phase in {
            "observing", "rechecking", "verifying_capture", "completion_capture",
            "planning_capture", "assessing_capture", "batch_capture",
            "orchestrating_capture", "settling",
        }:
            self.timings.begin(("capture", self.generation), "capture")
            self.state_changed.emit(State.WORKING)
            self.stage_changed.emit("Capturing")
            self.capture_requested.emit()

    def observation_ready(self, observation, generation):
        if not self.active or self.paused or generation != self.generation:
            self._record("observation_ignored", source_generation=generation)
            return
        previous_frame = self.log_frame
        self.log_frame = self.run_diagnostics.observe(observation, self.phase)
        self.timings.finish(("capture", generation), "completed")
        self.capture_retries = 0
        if self._draft() or (
            window_close_requested(self.instruction) and not self.close_dispatched
        ):
            if self.task_foreground is None:
                self.task_foreground = observation.foreground
            elif self.task_foreground != observation.foreground:
                self.fail(
                    "Current-composer target window changed. Focus the intended composer "
                    "and start a new task; no input was redirected to another window."
                    if self._draft() else
                    "Close target window changed before dispatch. Focus the intended window "
                    "and start a new task; no close shortcut was redirected."
                )
                return
        if self.phase == "settling":
            # Lean: keep looking (no model call) until two frames match, then plan from it.
            previous, self.settle_prev = self.settle_prev, observation
            settled = previous is not None and scene_matches(previous, observation, {"op": "press"})
            last = getattr(self, "last_dispatched", None) or {}
            launch_from = getattr(self, "launch_from", None)
            # An app launch commits with ENTER or a click on the Start result: until its
            # window replaces the one we started from, a still screen is not settled.
            launching = launch_from is not None and (
                last.get("op") == "click" or (last.get("op") == "press" and last.get("key") == "ENTER"))
            waiting = launching and observation.foreground == launch_from
            limit = LAUNCH_SETTLE_MAX_S if launching else SETTLE_MAX_S
            if (not settled or waiting) and time.monotonic() - self.settle_started < limit:
                self._schedule_capture(SETTLE_INTERVAL_MS)
                return
            if launching:
                self.launch_from = None
            self._record("screen_settled", settled=settled, launch=launching,
                         waited_s=round(time.monotonic() - self.settle_started, 3))
            self.settle_prev = None
            self.phase = "observing"  # Falls through to planning from this frame.
            if self._screen_check_wanted():
                self._start_screen_check(observation)  # Runs alongside the executor call.
        if self.phase == "orchestrating_capture":
            self.observation = observation
            self.phase = "orchestrating"
            self.state_changed.emit(State.THINKING)
            self.stage_changed.emit("Orchestrating")
            diagnostics, call, step = self.run_diagnostics, self.calls, self.actions
            goal, criteria, history = self.goal, self.criteria, deepcopy(self.subtask_results)
            context, context_images = self._context_overview()
            self._record("orchestration_requested", observation=self.log_frame,
                         content={"criteria": criteria, "history": history,
                                  "context_projects": len((context or {}).get("projects", ())),
                                  "temporary_items": len((context or {}).get("temporary", ()))})
            extra = {"context": context, "context_images": context_images} if context else {}
            if self.orchestration_note:
                extra["note"] = self.orchestration_note
            self.job = self._start_model(
                lambda: self._provider(diagnostics, "orchestrating", call, step).next_subtask(
                    self.config.model, goal, criteria, history, observation.png,
                    observation.bounds.width, observation.bounds.height, **extra))
            return
        if self.phase == "batch_capture":
            # A follow-up key goes to whatever is focused now, so re-check against a fresh
            # screenshot (foreground, protected apps, policy) without a model call.
            self.observation = observation
            self.phase = "comparing"
            self._check_and_dispatch()
            return
        if self.phase in {"planning_capture", "assessing_capture"}:
            self.observation = observation
            planning = self.phase == "planning_capture"
            self.phase = "planning" if planning else "assessing"
            self.state_changed.emit(State.THINKING)
            diagnostics, call, step = self.run_diagnostics, self.calls, self.actions
            goal, plan, results = self.goal, deepcopy(self.plan), deepcopy(self.subtask_results)
            self._record("plan_requested" if planning else "assessment_requested",
                         observation=self.log_frame, content={"goal": goal, "results": results})
            self.job = self._start_model(
                (lambda: self._provider(diagnostics, "planning", call, step).plan(
                    self.config.model, goal, observation.png,
                    observation.bounds.width, observation.bounds.height))
                if planning else
                (lambda: self._provider(diagnostics, "assessing", call, step).assess(
                    self.config.model, goal, plan, results, observation.png,
                    observation.bounds.width, observation.bounds.height))
            )
            return
        if self.phase == "completion_capture":
            self.observation = observation
            self.phase = "checking_completion"
            diagnostics, call, step = self.run_diagnostics, self.calls, self.actions
            instruction = self._subtask_goal()
            self.job = self._start_model(
                lambda: self._provider(diagnostics, "checking_completion", call, step).verify_completion(
                    self.config.model, instruction, observation.png,
                    observation.bounds.width, observation.bounds.height,
                )
            )
            return
        if self.phase == "rechecking":
            before, action = self.observation, dict(self.pending.action)
            self.observation = observation
            self.phase = "comparing"
            self.stage_changed.emit("Rechecking")
            details = {}
            self.scene_details = details
            self._record("scene_recheck_requested", before=previous_frame, after=self.log_frame)

            async def compare():
                # ProviderJobs already executes off the Qt thread. A second
                # thread pool is unnecessary for this bounded comparison.
                return scene_matches(before, observation, action, diagnostics=details)

            self.job = self._start_model(compare)
            return
        if self.phase == "verifying_capture":
            retry_scene = self.verification_retry_scene
            # A click or key that opens a window legitimately changes the front window while
            # Monster looks again; only typed text must stay in the window it was typed into.
            typed = self.pending is not None and self.pending.action.get("op") == "text"
            if retry_scene is not None and (
                (retry_scene.foreground != observation.foreground
                 and typed and not self.verification_launch_activation)
                or retry_scene.bounds != observation.bounds
                or retry_scene.displays != observation.displays
            ):
                self.fail('Verification target or display changed during observation. '
                          'Inspect the result; no input was retried.', recoverable=not typed)
                return
            before = self.verification_before
            before_image = before.png if (before is not None and before.bounds == observation.bounds
                                          and before.displays == observation.displays) else None
            self.observation = observation
            self.phase = "verifying"
            action = dict(self.pending.action)
            expected = self.pending.expected_result or self.pending.summary
            query = application_search_query(self.instruction, action)
            if query:
                expected = (f'Windows Start/Search visibly contains the app query {query!r} '
                            'and shows a matching application result. This is search readiness '
                            'only; the application does not need to be open yet.')
            if self.verification_launch_activation:
                expected = (f'The requested application {self.launch_query_pending} is visibly open '
                            'in its own usable foreground window, not merely a Start/Search result '
                            'or app-details panel.')
            self.verification_expected = expected
            instruction = self._task_context()
            self.verification_calls += 1
            self._record("verification_requested", observation=self.log_frame,
                         before=self.verification_before_frame if before_image is not None else None,
                         comparison_scope="before_after" if before_image is not None else "after_only_geometry_changed",
                         content={"action": action, "expected_result": expected,
                                  "task_context": instruction})
            self.state_changed.emit(State.THINKING)
            self.stage_changed.emit("Verifying")
            diagnostics, call, step = self.run_diagnostics, self.calls, self.actions
            self.job = self._start_model(
                lambda: self._provider(diagnostics, "verifying", call, step).verify_action(
                    self.config.model,
                    instruction,
                    action,
                    expected,
                    observation.png,
                    observation.bounds.width,
                    observation.bounds.height,
                    before_image,
                )
            )
            return
        if self.phase != "observing":
            return
        if self.plan_active and self.calls - self.subtask_base_calls >= SUBTASK_CALLS:
            self.fail(f"Subtask limit reached ({SUBTASK_CALLS} planning calls).", recoverable=True)
            return
        if self.calls >= (MAX_TASK_CALLS if self.plan_active else 20):
            self.fail(
                "Task limit reached (20 planning calls). The task is incomplete, not completed."
            )
            return
        self.observation = observation
        self.calls += 1
        self.planned_frame = self.log_frame
        self.phase = "deciding"
        instruction, history = self._task_context(), history_window(self.history)
        self._record("planning_requested", observation=self.log_frame,
                     draft_policy=draft_only(self.instruction),
                     close_policy=window_close_requested(self.instruction),
                     single_click_policy=self.single_click_policy,
                     content={"task_context": instruction, "history": history})
        self.state_changed.emit(State.THINKING)
        self.stage_changed.emit("Thinking")
        diagnostics, call, step = self.run_diagnostics, self.calls, self.actions
        previous = ({"action": self.unverified.action,
                     "expected_result": self.unverified.expected_result or self.unverified.summary}
                    if self.unverified is not None else None)
        extra = {"previous_step": previous} if previous else {}
        if self.plan_active and self.plan[self.plan_index].get("context_images"):
            extra["context_images"] = self.plan[self.plan_index]["context_images"]
        self.job = self._start_model(
            lambda: self._provider(diagnostics, "deciding", call, step).decide(
                self.config.model,
                instruction,
                observation.png,
                observation.bounds.width,
                observation.bounds.height,
                history=history,
                **extra,
            )
        )

    def _model_result(self, job, result, error):
        if self.mission_cancel_event is not None and self.mission_cancel_event.is_set():
            self.cancel()
            return
        if job is not None and job == getattr(self, "jev_job", None):
            self.jev_job = None
            self.jobs.futures.pop(job, None)
            self.timings.finish(("model", job), "failed" if error else "completed")
            if self.active and not self.paused:
                self._screen_checked(None if error else result, error)
            return
        if job != self.job or not self.active or self.paused:
            self._record("model_result_ignored", source_job=job)
            return
        self.jobs.futures.pop(job, None)
        self.timings.finish(("model", job), "failed" if error else "completed")
        self._record("model_result", job=job, completed=not bool(error),
                     content={"error": error} if error else None)
        self.job = None
        if error:
            if (self.phase == "orchestrating" and error.startswith("Model returned an invalid")
                    and self.orchestration_retries < ORCHESTRATION_RETRIES):
                self.orchestration_retries += 1
                self.orchestration_note = error
                self._record("orchestration_retry", attempt=self.orchestration_retries,
                             content={"error": error})
                self.phase = "orchestrating_capture"
                self._capture()
                return
            if self.phase == "deciding" and error.startswith(
                (
                    "Model returned an invalid",
                    "Model decision contains",
                    "Unsupported model action",
                    "Model action failed validation",
                    "Model did not return valid structured JSON",
                )
            ):
                self._reject_proposal(error, "model_response")
                return
            stage = {
                "probing": "Model compatibility check",
                "comparing": "Screen recheck after approval",
                "deciding": "Model decision",
                "verifying": "Visual action verification",
                "checking_target": "Draft target check",
                "checking_completion": "Whole-task visual check",
                "checking_drawing_target": "Drawing target check",
                "checking_launch": "App window check",
                "planning": "Task planning",
                "orchestrating": "Task orchestration",
                "assessing": "Plan review",
            }.get(self.phase, "Background operation")
            self.fail(f"{stage} failed: {error}")
        elif self.phase == "planning":
            self.plan = list(result)
            self._record("plan_created", subtasks=len(self.plan), content={"plan": self.plan})
            self.trace.append(f"Plan: {len(self.plan)} subtasks.")
            if self.hands_free:
                self._start_subtask(0)
                return
            self.phase = "plan_review"
            self.question_id = uuid.uuid4().hex
            self.state_changed.emit(State.WAITING)
            self.approval_requested.emit(
                self.question_id,
                "Monster's plan for: " + self.goal[:300] + "\n" + self._plan_text()
                + "\nApprove to start. Each step still follows your approval setting.")
            self.approval_timer.start(60000)
        elif self.phase == "assessing":
            self._plan_assessed(result)
        elif self.phase == "orchestrating":
            self._orchestrated_next(result)
        elif self.phase == "probing":
            self._record("model_compatibility", metadata=asdict(result) if is_dataclass(result) else {})
            self.phase = ("orchestrating_capture" if self.lean else
                          "planning_capture" if self.orchestrated else "observing")
            if self.orchestrated:
                self.stage_changed.emit("Planning")
            self._capture()
        elif self.phase == "checking_launch":
            self._record("launch_state_observed", observation=self.log_frame,
                         content={"status": result.status, "evidence": result.evidence},
                         input_repeated=False)
            if result.status != "succeeded":
                self._reject_proposal(
                    "App search is not completion. The requested app window is still not "
                    "verified; do not select drawing tools or edit another target.", "completion",
                )
                return
            self.launch_query_pending = None
            self.launch_activation_attempted = False
            self.last_verification = result
            self.last_verified_proposal = None
            self.recovery_attempts = self.rejected_proposals = 0
            self.history.append(
                "A separate read-only observation now verifies the actual requested app window. "
                "The earlier input failure remains recorded; no input was retried. "
                "Continue the original task from the current visible canvas/editor."
            )
            self.phase = "observing"
            self._capture()
        elif self.phase == "checking_drawing_target":
            if not self._reviewed_proposal_matches():
                return
            status, evidence = getattr(result, "status", None), getattr(result, "evidence", None)
            self._record("drawing_target_result", observation=self.log_frame,
                         content={"status": status, "evidence": evidence})
            if (type(status) is not str or status not in {"ready", "wrong_target", "uncertain"}
                    or type(evidence) is not str or not 1 <= len(evidence.strip()) <= 300):
                self.fail("Invalid drawing target assessment; no input was dispatched.")
                return
            if (result.status in {"uncertain", "wrong_target"}
                    and self.drawing_target_retries < DRAWING_TARGET_RETRIES):
                # No input was sent. Let the planner fix what the check found (e.g. select
                # the pencil) instead of ending the task on the first uncertain look.
                self.drawing_target_retries += 1
                self._reject_proposal(
                    "Drawing target not established yet, so the stroke was not drawn: "
                    + result.evidence.strip() + " Fix that first (for example select the "
                    "Pencil or Brush tool, or keep every point well inside the canvas), then "
                    "propose the stroke again.",
                    "drawing_target",
                )
                return
            if result.status != "ready":
                self.fail("Drawing target could not be established: " + result.evidence,
                          recoverable=True)
                return
            self.drawing_target_proposal = deepcopy(self.pending)
            region = getattr(result, "region", None)
            self.canvas_cache = ({"foreground": self.observation.foreground,
                                  "rect": getattr(self.observation, "foreground_rect", None),
                                  "box": region} if region else None)
            self._begin_recheck(restore=False)
        elif self.phase == "checking_completion":
            self._record("completion_verification", observation=self.log_frame,
                         content={"status": result.status, "evidence": result.evidence})
            recheck, self.completion_recheck = self.completion_recheck, False
            if result.status != "succeeded":
                if recheck:
                    self.completion_summary = None
                    self._reject_proposal(
                        "Completion is unsupported: the last action failed visual verification "
                        "and an independent whole-task check did not confirm it: " + result.evidence,
                        "completion",
                    )
                    return
                self.fail("Task completion could not be verified: " + result.evidence,
                          recoverable=True)
                return
            if recheck and not self.hands_free and not self.plan_active:
                self.last_verification = result
                self._ask_completion_confirmation(self.completion_summary)
                return
            self.last_verification = result
            if self.plan_active:
                self._subtask_finished(True, "Subtask checked: " + result.evidence)
                return
            self._terminate("complete", self._completion_message("Completed · visual task check passed"))
        elif self.phase == "checking_target":
            if not self._reviewed_proposal_matches():
                return
            status, evidence = getattr(result, "status", None), getattr(result, "evidence", None)
            self._record("draft_target_result", observation=self.log_frame,
                         human_focus_confirmed=self.human_confirmed_focus,
                         content={"status": status, "evidence": evidence})
            if (
                type(status) is not str or status not in {"ready", "needs_focus", "wrong_target", "uncertain"}
                or type(evidence) is not str or not 1 <= len(evidence.strip()) <= 300
            ):
                self.fail("Invalid draft target assessment; no input was dispatched.")
                return
            if status in {"wrong_target", "uncertain"}:
                self.fail(
                    "Requested application's composer was not established in the captured target. "
                    "Focus the intended app/composer manually and start a new task. "
                    "No draft input was dispatched. Inspect Last action preview/report for evidence."
                )
                return
            if status == "needs_focus" and self.hands_free:
                self.fail("Keyboard focus is unclear; automatic mode stopped without dispatching input.")
                return
            if status == "needs_focus":
                self.phase = "target_focus_review"
                self.question_id = uuid.uuid4().hex
                self.state_changed.emit(State.WAITING)
                self.approval_requested.emit(
                    self.question_id,
                    "The requested app and composer are visible, but keyboard focus is unclear. "
                    "Confirm ONLY if the intended editable composer is focused and ready for "
                    "the requested draft. Otherwise Decline, focus it manually and start again. "
                    "This confirms focus only, not typing or task completion. No input was dispatched.",
                )
                self.approval_timer.start(60000)
                return
            self.draft_target_proposal = deepcopy(self.pending)
            # The vision call can take seconds. Bind its result to this exact
            # proposal and checked scene, then obtain a fresh matching capture.
            self._begin_recheck(restore=False)
        elif self.phase == "verifying":
            self.last_verification = result
            self.last_verified_proposal = deepcopy(self.pending)
            self._record("verification_result", observation=self.log_frame, content={
                "action": self.pending.action, "expected_result": self.verification_expected or self.pending.expected_result or self.pending.summary,
                "status": result.status, "evidence": result.evidence,
            })
            self.trace.append(f"Step {self.actions}: visual verification {result.status}.")
            self.history.append(
                f"Step {self.actions} visual verification: {result.status}. "
                f"Evidence: {result.evidence}"
            )
            # App launch is asynchronous: a missing window in the first capture
            # can be temporary. Re-observe without repeating Enter/Open or any input.
            launch_wait = self.verification_launch_activation and result.status in {"failed", "uncertain"}
            drawing_wait = self.pending.action.get("op") == "drag" and result.status in {"failed", "uncertain"}
            # Menus, dialogs and repaints often appear after the first capture, so a
            # failed/uncertain step gets one later look (two for an app launch), never a
            # repeated input, before its outcome is accepted.
            retry_limit = LAUNCH_RETAKES if launch_wait else VERIFY_RETAKES
            if result.status in {"failed", "uncertain"} and self.verification_retakes < retry_limit:
                self.verification_retakes += 1
                self.verification_retry_scene = self.observation
                self._record('verification_reobserve_requested', observation=self.log_frame,
                             attempt=self.verification_retakes, input_repeated=False,
                             reason="app_launch_settling" if launch_wait else "drawing_render"
                             if drawing_wait else "ui_settling")
                self.trace.append('Waiting for visible result without repeating input.')
                self.phase = 'verifying_capture'
                self._schedule_capture((750 if launch_wait else 600) * self.verification_retakes)
                return
            if self.action_gate:
                # Keep the receipt awaiting observation during the bounded read-only
                # recheck. Once finalized, uncertainty still requires reconciliation.
                self._effect_event("observe", status=result.status,
                                   observation_ref=self.observation.id)
            if (
                result.status != "succeeded"
                and self.single_click_policy
                and self.single_click_dispatched
            ):
                self.fail(
                    "The requested one-click input was dispatched, but its visible result "
                    "was not verified. Inspect the desktop; no second input will be attempted."
                )
                return
            if result.status != "succeeded" and self.pending.action.get("op") == "drag":
                self.fail("Drawing input was dispatched once, but its result could not be verified: "
                          + result.evidence + " No automatic redraw was attempted.", recoverable=True)
                return
            if (result.status != "succeeded" and self.hands_free
                    and (self.pending.action.get("op") == "text" or self._draft())):
                # Typing and draft focus need a human answer, which No approval cannot ask for.
                self.fail("Visual verification " + result.status + ": " + result.evidence,
                          recoverable=self.pending.action.get("op") != "text")
                return
            if result.status != "succeeded":
                self.failed_actions.append(dict(self.pending.action))
                self.recovery_attempts += 1
                self.history.append(
                    "The last action did not achieve a verified result. Do not "
                    "repeat it or jitter its coordinates. Choose a materially "
                    "different strategy or ask the user to identify the intended target."
                )
                if (
                    self.pending.action["op"] == "click"
                    and self._draft()
                    and not self.inserted_text
                ):
                    self.phase = "focus_review"
                    self.question_id = uuid.uuid4().hex
                    self.state_changed.emit(State.WAITING)
                    self.approval_requested.emit(
                        self.question_id,
                        "The model could not verify composer focus after the click. "
                        "Inspect the intended editable message composer. Approve ONLY if "
                        "that composer gained keyboard focus and is ready for the requested "
                        "draft. If the click missed, focus is unclear, or another field is "
                        "active, Decline and focus the composer manually before a new task. "
                        "This confirms focus only, not typing or task completion. "
                        "No further click will be tried automatically.",
                    )
                    self.approval_timer.start(60000)
                    return
                if self.pending.action["op"] == "text" and result.status == "uncertain":
                    if application_search_query(self.instruction, self.pending.action):
                        if self.action_gate:
                            self.fail('App-search input remains uncertain. Reconcile its effect before continuing.')
                            return
                        self.phase = 'launch_query_review'
                        self.question_id = uuid.uuid4().hex
                        self.state_changed.emit(State.WAITING)
                        self.approval_requested.emit(
                            self.question_id,
                            'App search is an intermediate step, not task completion. '
                            'Confirm ONLY that the intended app name is present in Windows Start/Search. '
                            'Approve continues planning from a fresh screenshot so Monster can launch '
                            'the matching app with Enter or its visible Open control. '
                            'This does not confirm the app is open or your task is complete. '
                            'No search text will be retyped. Decline if the query or target is wrong.',
                        )
                        self.approval_timer.start(60000)
                        return
                    if not self._draft():
                        self.fail(
                            "Text location remains uncertain. Task is incomplete; no text was "
                            "retyped and no Enter was dispatched to an unverified target."
                        )
                        return
                    self.phase = "confirming"
                    self.question_id = uuid.uuid4().hex
                    self.state_changed.emit(State.WAITING)
                    self.approval_requested.emit(
                        self.question_id,
                        "Text was inserted once, but the model cannot verify its location. "
                        "Inspect the editable composer and confirm your ENTIRE task is complete. "
                        "If it is missing, in the wrong field, or incomplete, Decline. "
                        "No automatic retyping will occur.\nTask: " + self.instruction[:2000],
                    )
                    self.approval_timer.start(60000)
                    return
                if self.pending.action["op"] == "text":
                    self.fail(
                        "Typed text could not be verified in the intended field. Inspect "
                        "the composer before retrying; no text was automatically retyped."
                    )
                    return
                if self.recovery_attempts >= 3:
                    advice = (
                        "Focus the intended composer manually and start a new task."
                        if self._draft() else
                        "Inspect or focus the intended application manually before starting a new task."
                    )
                    self.fail("No verified progress after three attempts. " + advice,
                              recoverable=True)
                    return
            else:
                self.recovery_attempts = self.rejected_proposals = 0
                if self.verification_launch_activation:
                    self.launch_query_pending = None
                    self.launch_activation_attempted = False
                    self.launch_reconciliations = 0
                    self._record('app_launch_stage', stage_name='window_verified')
            self.phase = "observing"
            # Verification can take seconds. Plan from a fresh frame rather than
            # the now-stale image that was submitted to the verifier.
            self._capture()
        elif self.phase == "comparing":
            age = time.monotonic() - self.observation.captured_at
            self._record("scene_recheck_result", matched=bool(result), age_s=age,
                         comparison=self.scene_details, observation=self.log_frame)
            if not self._reviewed_proposal_matches():
                return
            if not result or age > 2:
                if self.action_gate:
                    self._effect_event("revoke")
                    self.effect_action_id = None
                self.draft_target_proposal = None
                self.drawing_target_proposal = None
                self.human_confirmed_focus = False
                self.stale += 1
                if self.stale > 2:
                    self.fail("Screen changed repeatedly. Stop and stabilize the test desktop.",
                              recoverable=True)
                elif self.lean:
                    self.settle_prev = None
                    self.settle_started = time.monotonic()
                    self.phase = "settling"
                    self._schedule_capture(SETTLE_FIRST_MS)
                else:
                    self.phase = "observing"
                    self._capture()
                return
            self._check_and_dispatch()

        elif self.phase == "deciding":
            self._deciding_result(result)

    def _check_and_dispatch(self):
        """Last local checks against the current screenshot, then send the pending input."""
        if True:  # Keeps the original block structure for readability of the diff.
            try:
                action = self._prepare_action(self.pending.action, self.observation)
                self._validate_draft_proposal()
            except (ValueError, TypeError):
                follow_up, self.batch_follow_up = self.batch_follow_up, False
                self.batch = []
                self.fail("Action is outside the supervised demo policy.", recoverable=follow_up)
                return
            protected = (self.window_guard(action, self.observation.foreground, self.goal)
                         if self.window_guard else None)
            if protected:
                self._record("protected_window_refused", app=protected)
                self._reject_proposal(
                    f"That input would land in {protected}, the app that controls Monster. "
                    "Switch to the app the task is about first (for example press WIN and open "
                    "it), and never click or type inside " + protected + ".",
                    "protected_window",
                )
                return
            if (self.policies_on and needs_text_target_check(self.instruction, self.pending.action)
                    and self.draft_target_proposal != self.pending):
                self.phase = "checking_target"
                self.state_changed.emit(State.THINKING)
                self.stage_changed.emit("Target check")
                self._record("draft_target_requested", observation=self.log_frame,
                             content={"action": self.pending.action})
                diagnostics, call, step = self.run_diagnostics, self.calls, self.actions
                instruction, checked_action, checked_observation = (
                    self._task_context(), deepcopy(self.pending.action), self.observation,
                )
                self.job = self._start_model(
                    lambda: self._provider(diagnostics, "checking_target", call, step).verify_draft_target(
                        self.config.model, instruction, checked_action, checked_observation.png,
                        checked_observation.bounds.width, checked_observation.bounds.height,
                    )
                )
                return
            if (self.pending.action.get("op") == "drag" and self._drawing_task()
                    and self.drawing_target_proposal != self.pending
                    and self._canvas_still_ready(self.pending.action, self.observation)):
                # Same window, same place, every point inside the canvas checked before.
                self._record("drawing_target_cached")
                self.drawing_target_proposal = deepcopy(self.pending)
            if (self.pending.action.get("op") == "drag" and self._drawing_task()
                    and self.drawing_target_proposal != self.pending
                    and (not self.lean or self.policies_on)):
                self.phase = "checking_drawing_target"
                self.state_changed.emit(State.THINKING)
                self.stage_changed.emit("Checking canvas")
                diagnostics, call, step = self.run_diagnostics, self.calls, self.actions
                instruction, checked_action, checked_observation = (
                    self.instruction, deepcopy(self.pending.action), self.observation,
                )
                self.job = self._start_model(
                    lambda: self._provider(diagnostics, "checking_drawing_target", call, step).verify_drawing_target(
                        self.config.model, instruction, checked_action, checked_observation.png,
                        checked_observation.bounds.width, checked_observation.bounds.height,
                    )
                )
                return
            if self.action_gate:
                self._request_effect("dispatch", action=dict(self.pending.action))
            else:
                self._dispatch_checked_action(action)

    def _deciding_result(self, result):
        if True:  # Keeps the original block structure for readability of the diff.
            self._cancel_screen_check()  # Arrived first: Jev's answer is no longer needed.
            if self.unverified is not None:
                previous, self.unverified = self.unverified, None
                judged = getattr(result, "previous_step", None)
                jev_ok = self.jev_step_ok if previous is self.jev_for else None
                self.jev_for = self.jev_step_ok = None
                if self.lean and jev_ok and (not judged or judged.get("status") != "succeeded"):
                    self._accept_planner_check(previous, jev_ok)
                    judged = None
                elif self.lean and (not judged or judged.get("status") != "succeeded"):
                    if not self._record_executor_judgement(previous, judged):
                        return
                elif not judged or judged.get("status") != "succeeded":
                    # Not clearly done: drop this proposal and run the independent check.
                    self._record("planner_check_inconclusive",
                                 content={"judgement": judged, "dropped": asdict(result)})
                    self.pending = previous
                    self.verification_retakes = 0
                    self.verification_retry_scene = None
                    self.phase = "verifying_capture"
                    self._capture()
                    return
                if judged and judged.get("status") == "succeeded":
                    self._accept_planner_check(previous, judged["evidence"])
            self.draft_target_proposal = None
            self.drawing_target_proposal = None
            self.pending = result
            self._record("proposal", observation=self.planned_frame,
                         content={"proposal": asdict(result)})
            self.preview_ready.emit(result)
            if result.kind == "action" and result.action == {"op": "screenshot"}:
                self.phase = "observing"
                self._schedule_capture()
                return
            if result.kind == "unable":
                self.fail("Model could not continue: " + result.summary[:300], recoverable=True)
                return
            if result.kind == "clarify" and self.hands_free:
                self.fail("Task needs clarification: " + result.summary, recoverable=True)
                return
            if result.kind == "clarify":
                self.phase = "clarifying"
                self.question_id = uuid.uuid4().hex
                self.state_changed.emit(State.WAITING)
                self.clarification_requested.emit(self.question_id, result.summary)
                self.approval_timer.start(60000)
                return
            if (self.launch_query_pending and result.kind == "action"
                    and application_search_query(self.instruction, result.action)):
                self._reject_proposal("The app search query was already inserted. Do not retype it or an alias.", "repeat")
                return
            if (self.launch_query_pending and self.launch_activation_attempted
                    and not app_activation_candidate(result) and not self.lean):
                if self.action_gate:
                    self.fail("App launch remains unverified; reconcile its effect before continuing.")
                    return
                if self.launch_reconciliations >= 2:
                    self.fail("The requested app window could not be verified after launch. "
                              "No further input was dispatched.", recoverable=True)
                    return
                self.launch_reconciliations += 1
                self.phase = "checking_launch"
                diagnostics, call, step = self.run_diagnostics, self.calls, self.actions
                observation, instruction = self.observation, self.instruction
                expected = (f"The requested application {self.launch_query_pending} is visibly open "
                            "in its own usable foreground window, not a search result or app-details panel.")
                self.job = self._start_model(
                    lambda: self._provider(diagnostics, "checking_launch", call, step).verify_action(
                        self.config.model, instruction, {"op": "screenshot"}, expected,
                        observation.png, observation.bounds.width, observation.bounds.height,
                    )
                )
                return
            if result.kind == "action":
                if self.plan_active and self.actions - self.subtask_base_actions >= SUBTASK_ACTIONS:
                    self.fail(f"Subtask limit reached ({SUBTASK_ACTIONS} inputs).", recoverable=True)
                    return
                limit = MAX_TASK_ACTIONS if self.plan_active else 10
                if self.actions >= limit:
                    self.fail(
                        f"Input limit reached ({limit} inputs). The task is incomplete; "
                        "inspect the result."
                    )
                    return
                action = result.action
                if (
                    action["op"] == "text" and action_signature(action) in self.typed_since_click
                ) or any(equivalent_action(action, failed) for failed in self.failed_actions):
                    self._reject_proposal(
                        "This action already failed or its text was already inserted.", "repeat"
                    )
                    return
                try:
                    self._prepare_action(action, self.observation)
                    self._validate_draft_proposal()
                except (ValueError, TypeError) as exc:
                    self._reject_proposal(str(exc), "action_validation")
                    return
                reason = (
                    "Per-step approval is enabled."
                    if self.config.approve_each_step and not self.hands_free
                    else None
                ) if not self.policies_on else (
                    "Closing a window can discard unsaved work. Confirm the intended window "
                    "is the current foreground target."
                    if window_close_requested(self.instruction) else
                    "Per-step approval is enabled."
                    if self.config.approve_each_step and not self.hands_free
                    else approval_reason(result, self._policy_instruction())
                )
                text = (
                    "REAL INPUT · "
                    + (reason or "Review target desktop.")
                    + "\n"
                    + result.summary
                    + "\n"
                    + json.dumps(result.action, ensure_ascii=False)
                    + "\nCtrl+Alt+X stops."
                )
                self.batch = list(result.then) if reason is None and self._batch_allowed(result) else []
                if self.batch:
                    self._record("batch_planned", steps=len(self.batch) + 1,
                                 content={"then": self.batch})
                self.reviewed_proposal = deepcopy(result)
                self.phase = "approval"
                if self.hands_free and reason is not None:
                    self.fail("Automatic mode stopped because this action requires review: " + reason,
                              recoverable=reason == UNCERTAIN_REVIEW)
                    return
                if (self.hands_free or not self.config.approve_each_step) and reason is None:
                    self._begin_recheck(restore=False)
                    return
            else:
                if self.launch_query_pending:
                    self._reject_proposal(
                        'App search is not completion. Launch the matching app using a grounded '
                        'Enter/Open action, then verify its actual window before reporting completion.',
                        'completion',
                    )
                    return
                if self.lean:
                    self.completion_summary = result.summary
                    self._subtask_finished(True, result.summary)
                    return
                if self.last_verification and self.last_verification.status != "succeeded":
                    if self.action_gate or self.completion_recheck_used:
                        self._reject_proposal(
                            "Completion is unsupported: the last action failed visual verification.",
                            "completion",
                        )
                        return
                    # The step check can miss a small change. Let an independent read-only
                    # whole-task check decide instead of rejecting the claim outright.
                    self.completion_recheck = self.completion_recheck_used = True
                    self.completion_summary = result.summary
                    self.phase = "completion_capture"
                    self._capture()
                    return
                self.completion_summary = result.summary
                if self.hands_free or self.plan_active:
                    self.phase = "completion_capture"
                    self._capture()
                    return
                text = (
                    "Confirm the visible result meets your task:\n"
                    + self.instruction
                    + "\nModel reports: "
                    + result.summary
                    + "\nApprove only after inspecting it."
                )
                self.phase = "confirming"
            if self.action_gate and self.phase == "approval":
                self.effect_review_id = uuid.uuid4().hex
                self._request_effect("prepare", action=dict(self.pending.action),
                                     review_id=self.effect_review_id, model_risk=self.pending.risk)
                return
            self.question_id = uuid.uuid4().hex
            self.state_changed.emit(State.WAITING)
            self.approval_requested.emit(self.question_id, text)
            self.approval_timer.start(60000)


    @property
    def policies_on(self):
        """Safety policies apply unless the user turned them off; missions always apply them."""
        return self.action_gate or bool(getattr(self.config, "enforce_policies", True))

    def _draft(self):
        """A draft-only (type, never send) task, when safety policies apply."""
        return self.policies_on and draft_only(self.instruction)

    def _drawing_task(self):
        """A subtask of a drawing goal is a drawing task even if its own text only says drag."""
        return drawing_requested(self.instruction) or (
            self.plan_active and drawing_requested(self.goal))

    def _policy_instruction(self):
        """Text for review rules: the subtask, plus the drawing goal it belongs to."""
        if self.plan_active and not drawing_requested(self.instruction) and drawing_requested(self.goal):
            return self.instruction + " (part of the drawing task: " + self.goal[:300] + ")"
        return self.instruction

    def _canvas_still_ready(self, action, observation):
        """A stroke may reuse the last canvas check when nothing it depended on changed."""
        cache = self.canvas_cache
        if (not cache or cache["foreground"] != observation.foreground
                or cache["rect"] is None
                or cache["rect"] != getattr(observation, "foreground_rect", None)):
            return False
        x0, y0, x1, y1 = cache["box"]
        margin = 8
        points = [(action["x"], action["y"]), (action["end_x"], action["end_y"]),
                  *(tuple(p) for p in action.get("path", ()))]
        return all(x0 + margin <= x <= x1 - margin and y0 + margin <= y <= y1 - margin
                   for x, y in points)

    def _batch_allowed(self, decision):
        """Follow-up keys only when no step would need review and the task allows them."""
        if (not decision.then or self.action_gate or self.single_click_policy
                or self._draft() or window_close_requested(self.instruction)
                or (self.config.approve_each_step and not self.hands_free)):
            return False
        if not self.policies_on:
            return True
        policy = self._policy_instruction()
        return all(
            approval_reason(replace(decision, action=step, then=()), policy) is None
            for step in decision.then
        )

    def _planner_can_check(self, action):
        """Routine steps whose check can ride on the next planning call."""
        return bool(
            getattr(self.config, "merged_checks", False)
            and not self.action_gate
            and action.get("op") in {"click", "press", "chord", "scroll", "drag", "move"}
            and not self.launch_query_pending
            and not self.verification_launch_activation
            and not self.single_click_policy
            and not self._draft()
            and not window_close_requested(self.instruction)
        )

    # ---- Jev screen check (lean) -------------------------------------------------------
    def _screen_check_wanted(self):
        return bool(
            self.lean and self.plan_active and self.plan
            and getattr(self, "screen_check_due", False)
            and self.unverified is not None
            and (getattr(self, "last_dispatched", None) or {}).get("op") not in {"scroll", "move"}
            and getattr(self.config, "provider", "") == "router"
            and (self.plan[self.plan_index].get("done_when") or "").strip())

    def _start_screen_check(self, observation):
        """One Jev request after an input (about a second), started together with the
        executor's call: is the subtask done, did the step work, is a human check or an error
        on screen. Code decides from the answers; Jev never triggers an input itself."""
        self.screen_check_due = False
        self.jev_for, self.jev_step_ok = self.unverified, None
        item = self.plan[self.plan_index]
        expected = self.unverified.expected_result or None
        final = self.criteria if (self.criteria and not INFORMATION_TASK.search(self.goal or "")) else None
        diagnostics, call, step = self.run_diagnostics, self.calls, self.actions
        png, criterion = observation.png, item["done_when"]
        job = self.jobs.start(
            lambda: self._provider(diagnostics, "screen_check", call, step).judge_screen(
                png, criterion, expected, final))
        self._remember_diagnostic_origin(self.model_diagnostic_origins, job)
        self.timings.begin(("model", job), "verification")
        self._record("model_requested", job=job, operation="screen_check")
        self.jev_job = job

    def _cancel_screen_check(self):
        if getattr(self, "jev_job", None) is not None:
            self.jobs.cancel(self.jev_job)
            self.timings.finish(("model", self.jev_job), "cancelled")
            self._record("screen_check", outcome="late")
            self.jev_job = None

    def _abandon_executor_call(self):
        """Jev settled the subtask while the executor was still thinking: drop that call."""
        if self.job is not None and self.phase == "deciding":
            self.jobs.cancel(self.job)
            self.timings.finish(("model", self.job), "cancelled")
            self._record("executor_call_abandoned", job=self.job)
            self.job = None
            self.calls = max(0, self.calls - 1)

    def _screen_checked(self, answers, error=None):
        previous = self.jev_for
        # Only useful while the executor is still deciding about the same input.
        if previous is None or previous is not self.unverified or self.phase != "deciding":
            self._record("screen_check", outcome="late")
            return
        if error or not isinstance(answers, dict):
            self._record("screen_check", outcome="unavailable", content={"error": error})
            return
        answers = {k: float(v) for k, v in answers.items()}
        item = self.plan[self.plan_index]
        decision = "executor"
        if answers.get("human_check", 0) >= JEV_YES:
            self.history.append("Independent screen check: a CAPTCHA or human-verification "
                                "challenge appears to be on screen.")
            self._record("human_check_detected", probability=answers["human_check"])
        if answers.get("criterion", 0) >= JEV_YES and answers.get("human_check", 0) < JEV_YES:
            decision = "subtask_done"
        elif answers.get("expected", 0) >= JEV_YES:
            decision = "step_succeeded"
        elif answers.get("expected", 1) <= JEV_NO or answers.get("error_shown", 0) >= JEV_YES:
            decision = "step_doubtful"
        self._record("screen_check", outcome=decision, content={"answers": answers})
        if decision == "step_succeeded":
            # Applied when the executor's reply arrives (its own judgement may be "uncertain").
            self.jev_step_ok = f"Independent screen check: expected result visible (p={answers['expected']:.2f})."
            return
        if decision == "step_doubtful":
            self.history.append(
                "Independent screen check: the expected result of the last step is NOT visible"
                + (" and an error or validation warning is shown" if answers.get("error_shown", 0) >= JEV_YES else "")
                + ".")
            return
        if decision != "subtask_done":
            return
        self._abandon_executor_call()
        self.unverified, self.jev_for = None, None
        self._accept_planner_check(previous, f"Independent screen check: subtask criterion "
                                   f"visible (p={answers['criterion']:.2f}).")
        self.phase = "observing"
        if (answers.get("task_done", 0) >= JEV_YES and self.criteria
                and not INFORMATION_TASK.search(self.goal or "")):
            self._record("task_done_by_screen_check", probability=answers["task_done"])
            self.completion_summary = "Task criteria visible: " + self.criteria[:300]
            self.subtask_results.append({"subtask": item["instruction"], "succeeded": True,
                                         "report": self.completion_summary,
                                         "success_criterion": item["done_when"]})
            self._finish_with_answer(self.completion_summary)
            return
        self.completion_summary = (f"Done when: {item['done_when'][:200]} — visible "
                                   f"(p={answers['criterion']:.2f}).")
        self._subtask_finished(True, self.completion_summary)

    def _record_executor_judgement(self, previous, judged):
        """Lean: a step the executor did not see succeed is noted, never re-checked by a
        separate call. Returns False when the subtask has stopped."""
        from monster.providers.base import Verification

        status = (judged or {}).get("status", "uncertain")
        evidence = (judged or {}).get("evidence", "No judgement of the previous step.")
        self.last_verification = Verification(status, evidence)
        self._record("verification_result", observation=self.log_frame, source="planner",
                     content={"action": previous.action, "status": status, "evidence": evidence})
        self.history.append(
            f"Step {self.actions} visual verification: {status}. Evidence: {evidence}. "
            "Do not repeat that action; choose a materially different approach.")
        if status == "failed":
            self.failed_actions.append(dict(previous.action))
        self.recovery_attempts += 1
        if self.recovery_attempts >= 3:
            self.fail("No verified progress after three attempts.", recoverable=True)
            return False
        return True

    def _accept_planner_check(self, previous, evidence):
        from monster.providers.base import Verification

        result = Verification("succeeded", evidence.strip())
        self.last_verification = result
        self.last_verified_proposal = deepcopy(previous)
        self._record("verification_result", observation=self.log_frame, source="planner",
                     content={"action": previous.action,
                              "expected_result": previous.expected_result or previous.summary,
                              "status": "succeeded", "evidence": result.evidence})
        self.trace.append(f"Step {self.actions}: planner check succeeded.")
        if self.verification_launch_activation:
            self.launch_query_pending = None
            self.launch_activation_attempted = False
            self.launch_reconciliations = 0
            self._record("app_launch_stage", stage_name="window_verified")
        self.history.append(
            f"Step {self.actions} visual verification: succeeded. Evidence: {result.evidence}")
        self.recovery_attempts = self.rejected_proposals = 0
        self.failed_actions = []

    def _ask_completion_confirmation(self, summary):
        self.phase = "confirming"
        self.question_id = uuid.uuid4().hex
        self.state_changed.emit(State.WAITING)
        self.approval_requested.emit(
            self.question_id,
            "Confirm the visible result meets your task:\n" + self.instruction
            + "\nModel reports: " + (summary or "") + "\nApprove only after inspecting it.",
        )
        self.approval_timer.start(60000)

    def _dispatch_checked_action(self, action):
        if action.get("op") == "press" and action.get("key") == "WIN":
            self.launch_from = self.observation.foreground
        self.last_dispatched = action
        self.screen_check_due = True
        self.phase = "executing"
        self.state_changed.emit(State.WORKING)
        self.stage_changed.emit("Acting")
        self._record("dispatch_requested", transaction=self.actions + 1,
                     observation=self.log_frame, planned_observation=self.planned_frame,
                     expected_foreground=self.run_diagnostics.focus_alias(self.observation.foreground),
                     observed_foreground=self.run_diagnostics.focus_alias(self.observation.foreground),
                     expected_geometry=[asdict(bounds) for bounds in self.observation.displays],
                     observation_age_s=time.monotonic() - self.observation.captured_at,
                     content={"image_action": self.pending.action, "physical_action": action})
        self.input_job = self._start_input(
            "execute",
            self.secrets.reveal(action),
            self.observation.foreground,
            list(self.observation.displays),
        )

    def _effect_event(self, operation, **data):
        if self.effect_action_id:
            self.effect_requested.emit({"operation": operation, "effect_id": self.effect_action_id,
                                        "nonce": None, **data})

    def _request_effect(self, operation, **data):
        self.effect_wait_nonce = uuid.uuid4().hex
        self.phase = "effect_wait"
        self.state_changed.emit(State.THINKING)
        self.stage_changed.emit("Authorizing")
        self.effect_requested.emit({"operation": operation, "effect_id": self.effect_action_id,
                                    "nonce": self.effect_wait_nonce, **data})

    def effect_reply(self, reply):
        if not self.active:
            return
        if reply.get("nonce") is None:
            if not reply.get("allowed"):
                self.fail("Mission journal unavailable; inspect input before continuing.")
            return
        if reply.get("nonce") != self.effect_wait_nonce or self.phase != "effect_wait":
            return
        self.effect_wait_nonce = None
        if not reply.get("allowed") or (self.mission_cancel_event and self.mission_cancel_event.is_set()):
            self.fail("Mission policy or journal refused this action; no new input authorized.")
            return
        op = reply["operation"]
        if op == "prepare":
            self.effect_action_id = reply["effect_id"]
            self.phase = "effect_approval"
            self.question_id = self.effect_review_id
            self.state_changed.emit(State.WAITING)
            text = ("One exact action · " + reply["risk"] + "\nWhere: user-designated disposable editor. "
                    "No external destination. Expires in 60s.\nData/action (inspect exactly): "
                    + json.dumps(self.pending.action, ensure_ascii=False)
                    + "\nFingerprint: " + reply["fingerprint"][:12]
                    + " · Changing scope requires a new review.")
            self.approval_requested.emit(self.question_id, text)
            self.approval_timer.start(60000)
        elif op == "approve":
            self.phase = "approval"
            self._begin_recheck(restore=True)
        elif op == "dispatch":
            if (self.observation is None or time.monotonic()-self.observation.captured_at > 2
                    or not self._reviewed_proposal_matches()):
                self.fail("Observation changed while recording intent; inspect before continuing.")
                return
            try:
                action = self._prepare_action(self.pending.action, self.observation)
                self._validate_draft_proposal()
            except (ValueError, TypeError):
                self.fail("Action changed after authorization.")
                return
            self._dispatch_checked_action(action)

    def respond(self, request_id, answer):
        if (
            not self.active
            or self.paused
            or request_id != self.question_id
            or not self.approval_timer.isActive()
        ):
            self._record("review_response_ignored", source_request_id=request_id,
                         active=self.active, paused=self.paused,
                         matching_request=request_id == self.question_id,
                         timer_active=self.approval_timer.isActive())
            return
        if self.mission_review_limit is not None and self.review_count >= self.mission_review_limit:
            self.fail("Scheduled review envelope exhausted.")
            return
        self.review_count += 1
        self._record("review_response", request_id=request_id, content={"answer": answer})
        self.approval_timer.stop()
        self.question_id = None
        if self.phase == "effect_approval":
            if answer == "approve":
                self._request_effect("approve", review_id=self.effect_review_id)
            else:
                self._effect_event("revoke", decision="denied" if answer == "reject" else "revoked")
                self.cancel()
            return
        if self.phase == "clarifying":
            self.instruction = (self.instruction + "\nUser clarification: " + answer[:1000])[:3000]
            self.restore_focus = self.observation.foreground
            self.phase = "observing"
            self._capture()
        elif answer != "approve":
            if (
                self.phase == "confirming"
                and self.last_verification
                and self.last_verification.status == "uncertain"
            ):
                self.fail(
                    "Typed result was not confirmed in the intended composer. No automatic retyping occurred."
                )
            else:
                self.cancel()
        elif self.phase == "target_focus_review":
            if not self._reviewed_proposal_matches():
                return
            self.human_confirmed_focus = True
            self.draft_target_proposal = deepcopy(self.pending)
            self.trace.append("User confirmed draft target focus before input; result remains unverified.")
            self._begin_recheck(restore=True)
        elif self.phase == 'launch_query_review':
            self.history.append(
                'The user confirmed the app-name query is visible in Windows Start/Search. '
                'This is intermediate human search evidence, NOT app launch or task completion. '
                'Do not type the query again. Inspect the fresh screenshot and propose Enter '
                'or the grounded matching app Open control; verify its actual window next.'
            )
            self._record('launch_query_confirmed', task_complete=False)
            self.recovery_attempts = self.rejected_proposals = 0
            self.restore_focus = self.observation.foreground
            self.phase = 'observing'
            self._capture()
        elif self.phase == "focus_review":
            self.human_confirmed_focus = True
            self.history.append(
                "The user confirmed keyboard focus in the intended editable composer. "
                "This is human focus evidence, not successful model verification or task "
                "completion. Do not click or navigate again; propose the requested text "
                "only if the fresh screenshot still supports the intended target."
            )
            self.trace.append("User confirmed composer focus; text remains unverified.")
            self.recovery_attempts = self.rejected_proposals = 0
            self.restore_focus = self.observation.foreground
            self.phase = "observing"
            self._capture()
        elif self.phase == "plan_review":
            self._record("plan_approved")
            self._start_subtask(0)
        elif self.phase == "final_confirming":
            self.human_result_confirmed = True
            self._end_plan("complete", "Completed · visible result confirmed by you")
        elif self.phase == "confirming":
            self.human_result_confirmed = True
            if self.plan_active:
                self._subtask_finished(True, "Subtask confirmed by you")
                return
            self._terminate("complete", self._completion_message("Completed · visible result confirmed by you"))
        elif self.phase == "approval":
            self._begin_recheck(restore=True)

    def _validate_draft_proposal(self):
        if self.policies_on:
            validate_draft_action(self.pending, self.instruction, bool(self.inserted_text))
        if self.human_confirmed_focus and self.pending.action.get("op") != "text":
            raise ValueError(
                "The user already confirmed composer focus. Do not click or navigate again; "
                "propose the requested draft text or ask for help."
            )

    def _prepare_action(self, action, observation):
        # A follow-up inherits the first action's description ("press WIN, then ..."), so
        # the description/action consistency check applies to the first action only.
        if not self.batch_follow_up:
            validate_proposal_intent(self.pending, self.instruction)
        if self.single_click_policy:
            if self.single_click_dispatched:
                raise ValueError("The requested one-click input was already dispatched; no further input.")
            if action.get("op") not in {"move", "click"}:
                raise ValueError("A one-click request permits pointer movement and one click only; no substitutes.")
            if action.get("op") == "click" and action.get("count", 1) != 1:
                raise ValueError("The request permits one click only, not a double click.")
        closing = window_close_requested(self.instruction)
        if closing and (self.close_dispatched or action != {"op": "chord", "keys": ["ALT", "F4"]}):
            raise ValueError(
                "Current-window closing supports one reviewed Alt+F4 only; no guessed clicks or retry."
            )
        return prepare_action(action, observation,
                              allow_window_close=closing or not self.policies_on,
                              allow_terminal_window=terminal_window_requested(self.instruction),
                              enforce=self.policies_on)

    def _reviewed_proposal_matches(self):
        if self.reviewed_proposal is None or self.pending != self.reviewed_proposal:
            self.fail("Action proposal changed during review/recheck. No changed input was authorized.")
            return False
        return True

    def _begin_recheck(self, restore):
        if not self._reviewed_proposal_matches():
            return
        self.phase = "rechecking"
        # Automatic steps never steal focus back after manual takeover.
        self.restore_focus = self.observation.foreground if restore else None
        self._capture()

    def _subtask_goal(self):
        """What the current (sub)task must achieve, for the whole-(sub)task check."""
        if not self.plan_active:
            return self.instruction
        return self.instruction + " Done when: " + self.plan[self.plan_index]["done_when"]

    def _task_context(self):
        text = self.instruction
        if self.plan_active:
            item = self.plan[self.plan_index]
            done = [r["subtask"] + " -> " + str(r["report"])[:200]
                    for r in self.subtask_results if r["succeeded"]]
            if self.lean:
                if item.get("context_text"):
                    text += ("\nContext for this subtask (the user's stored data; use these exact "
                             "values, never invent personal data or content; if a needed value is "
                             "missing, return clarify):\n" + item["context_text"])
                text += (
                    f"\nSuccess criterion of this subtask: {item['done_when']}"
                    "\nThis is one subtask of a larger task; do only this subtask. As soon as the "
                    "success criterion is visibly met, return complete (put any information the "
                    "task asked for in the summary). Overall task (context only): "
                    + self.goal[:600]
                    + ("\nEarlier subtasks already done: " + " | ".join(done)[:800] if done else "")
                )
            else:
                text += (
                    f"\nDone when: {item['done_when']}"
                    f"\nThis is step {self.plan_index + 1} of {len(self.plan)} of a larger task; do "
                    "only this step, then report complete. Overall task (context only): "
                    + self.goal[:600]
                    + ("\nEarlier steps already done: " + " | ".join(done)[:800] if done else "")
                )
        if self._drawing_task():
            text += (
                '\nDrawing capability: a left-button drag draws a stroke on the verified canvas. '
                'Inspect the currently selected drawing tool. If it is ready, draw directly '
                'instead of clicking the same tool again. Tool selection is not a drawn line. '
                'Never place a drawing drag on toolbars, window borders, or another app.'
            )
        if self.launch_query_pending:
            text += (
                f'\nTrusted launch stage: the app-name query {self.launch_query_pending!r} was inserted '
                'once. A Start/Search match is not an open app and does not complete the task. '
                'Inspect the current screenshot, then propose a complete Enter key action or '
                'a grounded click on the matching app result/Open control. Do not retype the '
                'query, run a shell command, install anything or use Run as administrator. '
                'Verify the actual app window before proceeding with the rest of the original task.'
            )
        if self.policies_on and draft_only(text):
            text += (
                "\nTrusted task boundary: draft/typing only in the currently open composer. "
                "Do not send, submit, switch applications or press Enter. Stop when the "
                "requested text is visibly present in that editable composer, not in chat history. "
                "Type the complete requested draft in one text transaction: "
                'use {"op":"text","text":"hello"} for the whole draft, never press-per-letter. '
                "After text insertion, "
                "only observe and report completion or ask for help; do not append, edit or send."
            )
        if self.single_click_policy:
            text += (
                "\nTrusted task boundary: at most one single click. Locate the target from "
                "the screenshot, never assume a taskbar layout. After the click, only observe "
                "and report completion or ask for help; do not click again or substitute keys."
            )
        if window_close_requested(self.instruction):
            text += (
                "\nClose the current foreground window only. Propose Alt+F4, not clicks "
                "at guessed title-bar coordinates. Human review is mandatory because "
                "closing can discard unsaved work. One close transaction is permitted. "
                "Do not close other windows or dismiss unsaved-work confirmation dialogs. "
                "Verify the visible result, then request final confirmation; ask for help if uncertain."
            )
        if self.human_confirmed_focus:
            text += (
                "\nHuman focus confirmation: the user confirmed the intended editable "
                "composer had focus. This is not task completion or text verification. "
                "Use the fresh screenshot; do not click or navigate again. Propose the "
                "requested draft text, or ask for help if the target changed."
            )
        return text

    def _completion_message(self, base):
        summary = self.completion_summary
        return base + ("\nModel reports: " + summary if summary else "")

    def _reject_proposal(self, reason, category="unspecified"):
        self.batch = []
        self.batch_follow_up = False
        self.rejected_proposals += 1
        self.last_rejection = reason
        label = {
            "model_response": "invalid model response",
            "repeat": "repeated/previously failed input",
            "action_validation": "tool/action validation",
            "completion": "unsupported completion",
            "drawing_target": "drawing target not ready",
            "protected_window": "input aimed at the controlling app",
        }.get(category, "unspecified validation")
        self.trace.append(f"Proposal rejected: {label}.")
        self._record("proposal_rejected", category=label, content={
            "reason": reason,
            "proposal": asdict(self.pending) if category != "model_response" and is_dataclass(self.pending) else None,
        })
        self.history.append(
            f"Controller rejected the proposed step: {reason} "
            "No input was executed. Choose a different valid approach or ask for help."
            + (" First inspect the current screenshot: a check can miss a small change, so if "
               "the intended effect of that action is already visible (option selected, menu "
               "open, text present), do not repeat it; continue with the next step or report "
               "completion." if category == "repeat" else "")
        )
        if self.rejected_proposals >= 3:
            advice = (
                "Focus the current message composer manually and give a fresh typing instruction."
                if self._draft() else
                "Inspect the target application and Last action preview before starting a new task."
            )
            self.fail("Three repeated/invalid proposals rejected without input. " + advice
                      + " Last rejection: " + str(reason)[:300], recoverable=True)
            return
        self.phase = "observing"
        self._capture()

    def failure_diagnostics(self):
        return (
            f"Planning calls: {self.calls}; visual checks: {self.verification_calls}.\n"
            + "\n".join(self.trace[-12:])
            + "\n\n" + self.timings.report()
        )

    def capture_failed(self, error):
        self._record("capture_failed", content={"error": error})
        self.timings.finish(("capture", self.generation), "failed")
        # Usually fleeting: the window that an input just opened came to the front during the
        # capture, or an overlay was still fading. Take the frame again before giving up.
        if self.active and getattr(self, "capture_retries", 0) < CAPTURE_RETRIES:
            self.capture_retries = getattr(self, "capture_retries", 0) + 1
            self._record("capture_retry", attempt=self.capture_retries)
            self._schedule_capture(CAPTURE_RETRY_MS)
            return
        self.capture_retries = 0
        self.fail(error)

    def fail(self, message, recoverable=False):
        """End the task. In a planned task, a recoverable failure (no unsafe or uncertain
        input state) ends only the current subtask and lets the orchestrator re-plan."""
        if not self.active:
            return
        if recoverable and self.plan_active and self.phase != "closing":
            self.job = None
            self.approval_timer.stop()
            self.question_id = None
            self._subtask_finished(False, message)
            return
        self._terminate("error", "Stopped incomplete: " + message)

    def _terminate(self, kind, message):
        if self.action_gate:
            self._effect_event("revoke")
        from monster.agent.terminal import ExecutionReport
        self.terminal_report = ExecutionReport(
            self.run_generation, kind, self.actions, self.input_may_have_occurred,
            False, bool(self.last_verification and self.last_verification.status == "succeeded"),
            self.human_result_confirmed,
            getattr(self.observation, "id", None), self.calls, self.review_count,
        )
        self._record("task_terminated", status=kind, model_job=self.job, input_job=self.input_job,
                     review_id=self.question_id, scheduled_capture=self.scheduled_capture,
                     content={"reason": message})
        if self.run_diagnostics is not None:
            self.run_diagnostics.end(kind, self.phase, message)
        self.capture_timer.stop()
        self.scheduled_capture = None
        self.timings.cancel_pending()
        self.input.stop()
        self.generation += 1
        if self.job:
            self.jobs.cancel(self.job)
        self.job = None
        self.deadline.stop()
        self.approval_timer.stop()
        self.question_id = None
        self.active, self.paused = False, False
        self.active_changed.emit(False)
        self.paused_changed.emit(False)
        self.phase = "closing"
        self.terminal = (kind, message)
        self.input_job = self.input.close()
        self._remember_diagnostic_origin(self.input_diagnostic_origins, self.input_job)
        self.timings.begin(("input", self.input_job), "cleanup")
        self.instruction = ""
        self.context_bundle_id = None
        self.secrets.clear()
        self.observation = self.pending = None
        self.reviewed_proposal = None
        self.draft_target_proposal = None
        self.drawing_target_proposal = None

    def cancel(self):
        if self.phase != "closing" and self.active:
            self._terminate("cancel", "Stopped · inspect any actions already performed")

    def toggle_pause(self):
        # Do not retain an approval across manual takeover. A new task is required.
        self.cancel()

    def close(self):
        self.cancel()
        self.jobs.close()
        self.input.shutdown()

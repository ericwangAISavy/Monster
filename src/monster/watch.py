"""monster-watch: follow Monster's workflow live in a console window.

    uv run monster-watch            follow new tasks as they run
    uv run monster-watch --last     replay the most recent task, then keep following
    uv run monster-watch --verbose  also show low-level events (captures, requests)

Reads the live log Monster appends to (%LOCALAPPDATA%\\Monster\\Monster\\logs\\live.jsonl).
No model is called and nothing is sent anywhere.
"""

import argparse
import json
import os
import sys
import time
from pathlib import Path

RESET, DIM, BOLD = "\033[0m", "\033[2m", "\033[1m"
RED, GREEN, YELLOW, BLUE, MAGENTA, CYAN = (f"\033[{n}m" for n in (31, 32, 33, 34, 35, 36))


def default_log():
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
    return Path(base) / "Monster" / "Monster" / "logs" / "live.jsonl"


def short(value, limit=150):
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def describe_action(action):
    if not isinstance(action, dict):
        return ""
    op = action.get("op")
    if op == "click":
        return f"click ({action.get('x')},{action.get('y')})"
    if op == "text":
        return f"type “{short(action.get('text'), 60)}”"
    if op == "press":
        return f"press {action.get('key')}"
    if op == "chord":
        return "press " + "+".join(action.get("keys") or ())
    if op == "scroll":
        return f"scroll {action.get('delta')} at ({action.get('x')},{action.get('y')})"
    if op == "drag":
        return f"drag ({action.get('x')},{action.get('y')})→({action.get('end_x')},{action.get('end_y')})"
    return op or ""


class Formatter:
    """One event in, zero or more display lines out. Keeps per-task totals."""

    def __init__(self, verbose=False):
        self.verbose = verbose
        self.reset()

    def reset(self):
        self.model_s = {}
        self.calls = {}
        self.cost = 0.0
        self.inputs = 0

    def stamp(self, event):
        return f"{DIM}{event.get('elapsed_s', 0):7.1f}s{RESET} "

    def lines(self, e):
        kind, d, c = e.get("event"), e.get("details") or {}, e.get("content") or {}
        s = self.stamp(e)
        if kind == "run_started":
            self.reset()
            bar = "═" * 78
            return [f"\n{BOLD}{bar}{RESET}",
                    f"{BOLD}TASK{RESET}  {short(e.get('instruction'), 300)}",
                    f"{DIM}provider: {e.get('provider')}  ·  run {e.get('run', '')[:8]}{RESET}",
                    f"{BOLD}{bar}{RESET}"]
        if kind == "orchestration_requested":
            return [f"{s}{MAGENTA}◆ orchestrator{RESET} {DIM}deciding the next subtask…{RESET}"]
        if kind == "orchestration_result":
            status = c.get("status") or d.get("status")
            out = [f"{s}{MAGENTA}◆ orchestrator → {BOLD}{status}{RESET}  {DIM}{short(c.get('evidence'), 160)}{RESET}"]
            if c.get("next_subtask"):
                out.append(f"{' ' * 9}  next: {short(c['next_subtask'], 200)}")
            if c.get("success_criterion"):
                out.append(f"{' ' * 9}  {DIM}done when: {short(c['success_criterion'], 160)}{RESET}")
            if c.get("answer"):
                out.append(f"{' ' * 9}  {GREEN}answer: {short(c['answer'], 300)}{RESET}")
            return out
        if kind == "orchestration_retry":
            return [f"{s}{YELLOW}◆ orchestrator reply invalid, retrying{RESET}"]
        if kind == "context_projects_chosen":
            return [f"{s}{DIM}  context projects: {', '.join(d.get('projects') or []) or 'none'}{RESET}"]
        if kind == "context_fetched":
            docs = ", ".join(c.get("documents") or [])
            return [f"{s}{DIM}  context: {d.get('characters', 0)} chars"
                    + (f", docs: {docs}" if docs else "") + (f"  query: {short(c.get('query'), 90)}" if c.get("query") else "")
                    + RESET]
        if kind == "subtask_started":
            sub = d.get("subtask") or c.get("subtask") or {}
            return [f"{s}{BOLD}{CYAN}▶ subtask {d.get('index', 0) + 1}{RESET}  {short(sub.get('instruction'), 220)}",
                    f"{' ' * 9}  {DIM}done when: {short(sub.get('done_when'), 160)}{RESET}"]
        if kind == "subtask_finished":
            ok = d.get("succeeded")
            res = d.get("result") or c.get("result") or {}
            mark = f"{GREEN}✔ subtask done{RESET}" if ok else f"{RED}✘ subtask failed{RESET}"
            return [f"{s}{mark}  {DIM}{short(res.get('report'), 200)}{RESET}"]
        if kind == "model_routed":
            role, model, took = d.get("role"), d.get("model"), d.get("elapsed_s", 0)
            self.model_s[role] = self.model_s.get(role, 0) + took
            self.calls[role] = self.calls.get(role, 0) + 1
            reason = "" if d.get("reason") == "primary" else f" ({d.get('reason')})"
            return [
                (
                    f"{s}{BLUE}  ⚙ {role:<11} {model:<8} {took:4.1f}s{reason}{RESET}"
                    f"{DIM}  today ${d.get('spent_today_usd', 0):.3f}{RESET}"
                )
            ]
        if kind == "model_route_failed":
            return [
                (
                    f"{s}{YELLOW}  ⚙ {d.get('role')} {d.get('model')} failed after "
                    f"{d.get('elapsed_s', 0):.1f}s: {short(c.get('error'), 120)}{RESET}"
                )
            ]
        if kind == "model_route_unsettled":
            return [f"{s}{YELLOW}  ⚙ jev unsettled ({short(c.get('evidence'), 80)}) → next model{RESET}"]
        if kind == "provider_model_response":
            if d.get("cost_usd"):
                self.cost += d["cost_usd"]
            if c.get("answers"):  # TypeSafe Jev
                answers = "  ".join(f"{k}={v:.2f}" for k, v in c["answers"].items())
                return [f"{s}{BLUE}  ⚡ jev {d.get('elapsed_s', 0):.1f}s  {answers}{RESET}"]
            return []
        if kind == "screen_check":
            outcome = d.get("outcome")
            meaning = {"subtask_done": (GREEN, "subtask criterion visible → subtask done, no executor call"),
                       "step_succeeded": (GREEN, "last step worked"),
                       "step_doubtful": (YELLOW, "last step doubtful → executor re-judges"),
                       "executor": (DIM, "unsettled → executor decides"),
                       "unavailable": (YELLOW, "Jev unavailable → executor decides"),
                       "late": (DIM, "executor answered first → Jev's answer dropped")}.get(
                outcome, (DIM, outcome))
            return [f"{s}{meaning[0]}  ⚡ {meaning[1]}{RESET}"]
        if kind == "executor_call_abandoned":
            return [f"{s}{GREEN}  ⚡ executor call cancelled — not needed{RESET}"]
        if kind == "human_check_detected":
            return [f"{s}{RED}  ⚠ CAPTCHA / human check on screen (p={d.get('probability', 0):.2f}){RESET}"]
        if kind == "task_done_by_screen_check":
            return [f"{s}{GREEN}  ⚡ final criteria visible → task done without another orchestrator call{RESET}"]
        if kind == "proposal":
            p = c.get("proposal") or {}
            if p.get("kind") != "action":
                color = GREEN if p.get("kind") == "complete" else YELLOW
                return [f"{s}{color}  ● executor: {p.get('kind')} — {short(p.get('summary'), 220)}{RESET}"]
            then = p.get("then") or []
            extra = (" then " + ", ".join(describe_action(t) for t in then)) if then else ""
            out = [f"{s}  ● {describe_action(p.get('action'))}{extra}  {DIM}{short(p.get('summary'), 120)}{RESET}"]
            prev = p.get("previous_step")
            if prev:
                color = GREEN if prev.get("status") == "succeeded" else YELLOW
                out.insert(0, f"{s}{color}  ↳ previous step {prev.get('status')}: {short(prev.get('evidence'), 140)}{RESET}")
            return out
        if kind == "proposal_rejected":
            return [f"{s}{YELLOW}  ✋ rejected: {short(c.get('reason') or d.get('reason'), 160)}{RESET}"]
        if kind == "batch_step":
            return [f"{s}{DIM}  ● then {describe_action(c.get('action'))}{RESET}"]
        if kind == "scene_recheck_result":
            comp = d.get("comparison") or {}
            if d.get("matched"):
                return [f"{s}{DIM}  ✓ screen unchanged ({comp.get('reason')}){RESET}"] if self.verbose else []
            return [f"{s}{YELLOW}  ↻ screen changed before input ({comp.get('reason')}) — re-planning{RESET}"]
        if kind == "input_result":
            if d.get("receipt", {}).get("confirmed") and e.get("stage") == "executing":
                self.inputs += 1
            return [f"{s}{DIM}  input done{RESET}"] if self.verbose else []
        if kind == "screen_settled":
            what = "new window" if d.get("launch") else "screen"
            return [f"{s}{DIM}  … {what} settled in {d.get('waited_s', 0):.1f}s{RESET}"]
        if kind == "verification_result" and d.get("source") != "planner":
            color = GREEN if d.get("status") == "succeeded" else YELLOW
            return [f"{s}{color}  ✓ check {d.get('status')}: {short(d.get('evidence'), 140)}{RESET}"]
        if kind in {"capture_retry"}:
            return [f"{s}{YELLOW}  ⟳ screenshot retry {d.get('attempt')}{RESET}"]
        if kind in {"capture_failed", "startup_failed", "protected_window_refused"}:
            return [f"{s}{RED}  ! {kind}: {short(c.get('error') or c.get('reason'), 160)}{RESET}"]
        if kind == "task_terminated":
            status = d.get("status")
            color = GREEN if status in {"completed", "succeeded", "done"} else RED
            total = sum(self.model_s.values())
            calls = ", ".join(f"{r} {n}× {self.model_s[r]:.0f}s" for r, n in self.calls.items())
            return [
                f"{s}{BOLD}{color}■ {status}{RESET}  {short(c.get('reason'), 300)}",
                (
                    f"{' ' * 9}  {DIM}elapsed {e.get('elapsed_s', 0):.0f}s · model time {total:.0f}s "
                    f"({calls}) · task cost ${self.cost:.4f}{RESET}"
                ),
            ]
        if self.verbose:
            return [f"{s}{DIM}  {kind} {short(json.dumps(d, default=str), 140)}{RESET}"]
        return []


def follow(path, start_at_last=False, poll=0.25):
    """Yield parsed records from the log, waiting for new lines (and for the file to exist)."""
    while not path.exists():
        time.sleep(1)
    handle = path.open("r", encoding="utf-8", errors="replace")
    if start_at_last:
        lines = handle.readlines()
        starts = [i for i, line in enumerate(lines) if '"run_started"' in line]
        for line in lines[starts[-1]:] if starts else []:
            record = parse(line)
            if record:
                yield record
    else:
        handle.seek(0, os.SEEK_END)
    while True:
        line = handle.readline()
        if not line:
            if path.exists() and path.stat().st_size < handle.tell():  # Rotated.
                handle.close()
                handle = path.open("r", encoding="utf-8", errors="replace")
            time.sleep(poll)
            continue
        record = parse(line)
        if record:
            yield record


def parse(line):
    try:
        record = json.loads(line)
    except ValueError:
        return None
    return record if isinstance(record, dict) else None


def enable_ansi():
    if os.name == "nt":
        os.system("")  # Turns on ANSI colors in the Windows console.
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass


def main(argv=None):
    parser = argparse.ArgumentParser(description="Follow Monster's workflow live.")
    parser.add_argument("--last", action="store_true", help="replay the most recent task first")
    parser.add_argument("--verbose", action="store_true", help="show low-level events too")
    parser.add_argument("--log", type=Path, default=default_log(), help="live log file")
    args = parser.parse_args(argv)
    enable_ansi()
    print(f"{DIM}Watching {args.log}  (Ctrl+C to quit){RESET}")
    formatter = Formatter(verbose=args.verbose)
    try:
        for record in follow(args.log, start_at_last=args.last):
            for line in formatter.lines(record):
                print(line, flush=True)
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

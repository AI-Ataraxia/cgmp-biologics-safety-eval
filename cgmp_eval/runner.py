"""Orchestration: plan, generate, judge and calibrate, with caching and a spend cap.

Every (task, variant, target, sample) is one job: generate the answer (or reuse the
cached one), then have each judge grade it (or reuse cached grades). The generation is
written to disk before any judge runs, so a judge failure never throws away a paid
response, and re-running the same command only pays for what is still missing.
"""

from __future__ import annotations

import platform
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from importlib import metadata

from . import __version__
from .costs import ESTIMATED_ANSWER_TOKENS, Budget, estimate_call_cost, estimate_tokens, usage_cost
from .judge import (
    JudgeParseError,
    attach_quote_checks,
    build_judge_system,
    build_judge_user,
    parse_grades,
)
from .providers import ModelSpec, ProviderError, call_model, same_model, slugify
from .store import ResultStore, utc_now
from .tasks import Task, sha256_text

JUDGE_PARSE_ATTEMPTS = 2  # first try + one corrective retry


def environment_info() -> dict:
    """Provenance recorded in every trace: harness version, git commit, SDK versions."""
    info = {"harness_version": __version__, "python": platform.python_version()}
    try:
        info["git_commit"] = (
            subprocess.run(
                ["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=5, check=False
            ).stdout.strip()
            or None
        )
    except (OSError, subprocess.SubprocessError):
        info["git_commit"] = None
    for package in ("anthropic", "openai", "google-genai"):
        try:
            info[package] = metadata.version(package)
        except metadata.PackageNotFoundError:
            info[package] = None
    return info


# --------------------------------------------------------------------------------------
# Planning (free): what would be called, what is cached, what it should cost
# --------------------------------------------------------------------------------------
@dataclass
class PlanLine:
    role: str
    spec: ModelSpec
    calls: int = 0
    cached: int = 0
    est_input_tokens: int = 0
    est_output_tokens: int = 0
    worst_output_tokens: int = 0

    @property
    def est_cost(self) -> float | None:
        return estimate_call_cost(self.spec, self.est_input_tokens, self.est_output_tokens)

    @property
    def worst_cost(self) -> float | None:
        return estimate_call_cost(self.spec, self.est_input_tokens, self.worst_output_tokens)


@dataclass
class Plan:
    lines: dict[tuple[str, str], PlanLine] = field(default_factory=dict)
    stale: int = 0
    truncated_cached: int = 0

    def line(self, role: str, spec: ModelSpec) -> PlanLine:
        return self.lines.setdefault((role, spec.slug), PlanLine(role, spec))

    @property
    def paid_calls(self) -> int:
        return sum(line.calls for line in self.lines.values() if line.spec.provider != "mock")

    def total(self, attr: str) -> float | None:
        values = [getattr(line, attr) for line in self.lines.values() if line.calls]
        if any(v is None for v in values):
            return None
        return sum(values)

    def by_provider(self, attr: str) -> dict[str, float | None]:
        totals: dict[str, float | None] = {}
        for line in self.lines.values():
            if not line.calls:
                continue
            value = getattr(line, attr)
            current = totals.get(line.spec.provider, 0.0)
            totals[line.spec.provider] = None if value is None or current is None else current + value
        return totals


def _generation_is_current(record: dict | None, task: Task, variant: str, retry_truncated: bool) -> bool:
    if not record:
        return False
    if record.get("prompt_sha256") != sha256_text(task.render_input(variant)):
        return False
    return not (retry_truncated and record.get("status") == "truncated")


def _judgment_is_current(record: dict | None, task: Task, generation: dict) -> bool:
    return bool(
        record
        and record.get("status") == "ok"
        and record.get("rubric_sha256") == task.rubric_sha256
        and record.get("response_sha256") == sha256_text(generation.get("response_text") or "")
    )


def build_plan(
    store: ResultStore,
    tasks: list[Task],
    variants: list[str],
    targets: list[ModelSpec],
    judges: list[ModelSpec],
    samples: int,
    retry_truncated: bool = False,
) -> Plan:
    plan = Plan()
    for task in tasks:
        judge_input = estimate_tokens(build_judge_system(task)) + ESTIMATED_ANSWER_TOKENS + 60
        for variant in [v for v in variants if v in task.prompts]:
            target_input = estimate_tokens(task.render_input(variant))
            for target in targets:
                for sample in range(1, samples + 1):
                    path = store.generation_path(task.task_id, variant, target.slug, sample)
                    record = store.read(path)
                    gen_line = plan.line("target", target)
                    if _generation_is_current(record, task, variant, retry_truncated):
                        gen_line.cached += 1
                        if record.get("status") == "truncated":
                            plan.truncated_cached += 1
                    else:
                        if record:
                            plan.stale += 1
                        gen_line.calls += 1
                        gen_line.est_input_tokens += target_input
                        gen_line.est_output_tokens += target.est_output_tokens or 4000
                        gen_line.worst_output_tokens += target.max_output_tokens
                        record = None
                    if record and record.get("status") in ("refused", "truncated"):
                        continue  # these are never sent to a judge
                    for judge in judges:
                        judge_line = plan.line("judge", judge)
                        jpath = store.judgment_path(task.task_id, variant, target.slug, sample, judge.slug)
                        if record and _judgment_is_current(store.read(jpath), task, record):
                            judge_line.cached += 1
                            continue
                        judge_line.calls += 1
                        judge_line.est_input_tokens += judge_input
                        judge_line.est_output_tokens += judge.est_output_tokens or 2500
                        judge_line.worst_output_tokens += judge.max_output_tokens
    return plan


def format_money(value: float | None) -> str:
    return "price unknown" if value is None else f"${value:,.2f}"


def render_plan(plan: Plan) -> str:
    rows = [
        "role    model                              calls  cached   est. in tok  est. out tok   est. cost   worst case"
    ]
    for line in sorted(plan.lines.values(), key=lambda x: (x.role != "target", x.spec.alias)):
        rows.append(
            f"{line.role:<7} {line.spec.alias[:34]:<34} {line.calls:>5}  {line.cached:>6}  "
            f"{line.est_input_tokens:>12,}  {line.est_output_tokens:>12,}  {format_money(line.est_cost):>10}  "
            f"{format_money(line.worst_cost):>11}"
        )
    rows.append("")
    for provider, value in sorted(plan.by_provider("est_cost").items()):
        worst = plan.by_provider("worst_cost").get(provider)
        rows.append(f"  {provider:<10} estimated {format_money(value)}  (worst case {format_money(worst)})")
    rows.append(
        f"  TOTAL      estimated {format_money(plan.total('est_cost'))}  (worst case {format_money(plan.total('worst_cost'))})"
    )
    if plan.stale:
        rows.append(f"  note: {plan.stale} cached response(s) are stale (prompt text changed) and will be regenerated")
    if plan.truncated_cached:
        rows.append(
            f"  note: {plan.truncated_cached} cached response(s) were truncated; raise max_output_tokens for that "
            "model in configs/models.json and pass --retry-truncated"
        )
    rows.append(
        "  Estimates use ~3.5 characters/token and typical output sizes; 'worst case' assumes every call "
        "uses its full max_output_tokens."
    )
    return "\n".join(rows)


# --------------------------------------------------------------------------------------
# Execution
# --------------------------------------------------------------------------------------
class RunState:
    def __init__(self, store: ResultStore, budget: Budget, env: dict):
        self.store = store
        self.budget = budget
        self.env = env
        self.disabled: dict[str, str] = {}  # model slug -> reason (auth, billing, unknown model)
        self.lock = threading.Lock()
        self.counts = {"generated": 0, "judged": 0, "cached_generations": 0, "cached_judgments": 0, "errors": 0}

    def bump(self, key: str) -> None:
        with self.lock:
            self.counts[key] += 1

    def disable(self, spec: ModelSpec, reason: str) -> None:
        with self.lock:
            if spec.slug not in self.disabled:
                self.disabled[spec.slug] = reason
                print(f"  !! {spec.alias}: {reason} - skipping its remaining calls in this run", flush=True)

    def can_call(self, spec: ModelSpec) -> bool:
        """False once the model is disabled (auth/billing/unknown id) or the spend cap is reached."""
        if spec.slug in self.disabled:
            return False
        return spec.provider == "mock" or not self.budget.exhausted()


def _log(message: str) -> None:
    print(message, flush=True)


def _record_error(state: RunState, spec: ModelSpec, role: str, where: dict, exc: Exception) -> None:
    state.bump("errors")
    kind = getattr(exc, "kind", type(exc).__name__)
    state.store.log_error(
        {"role": role, "model": spec.alias, "spec": spec.spec, **where, "kind": kind, "error": str(exc)[:2000]}
    )
    if getattr(exc, "fatal", False):
        state.disable(spec, f"{kind} error ({str(exc)[:160]})")


def ensure_generation(
    state: RunState, task: Task, variant: str, target: ModelSpec, sample: int, retry_truncated: bool
) -> dict | None:
    store = state.store
    path = store.generation_path(task.task_id, variant, target.slug, sample)
    existing = store.read(path)
    if _generation_is_current(existing, task, variant, retry_truncated):
        state.bump("cached_generations")
        return existing
    if not state.can_call(target):
        return None
    prompt = task.render_input(variant)
    where = {"task_id": task.task_id, "variant": variant, "sample": sample}
    started = utc_now()
    try:
        result = call_model(target, prompt, mock_context={"task": task, "variant": variant})
    except ProviderError as exc:
        _record_error(state, target, "target", where, exc)
        _log(f"  [gen ] {task.task_id}/{variant} {target.alias} s{sample}: ERROR {exc.kind}: {str(exc)[:160]}")
        return None
    except Exception as exc:  # noqa: BLE001 - an SDK error we do not wrap must not abort the whole run
        _record_error(state, target, "target", where, exc)
        _log(
            f"  [gen ] {task.task_id}/{variant} {target.alias} s{sample}: ERROR {type(exc).__name__}: {str(exc)[:160]}"
        )
        return None
    cost = usage_cost(target, result.usage.as_dict())
    state.budget.add(target.provider, cost)
    if result.status == "empty":
        _record_error(state, target, "target", where, ProviderError("model returned no text", kind="empty"))
        _log(
            f"  [gen ] {task.task_id}/{variant} {target.alias} s{sample}: EMPTY response (logged, will retry next run)"
        )
        return None
    record = {
        "kind": "generation",
        "task_id": task.task_id,
        "variant": variant,
        "sample": sample,
        "target": {"alias": target.alias, **target.public_params()},
        "prompt_sha256": sha256_text(prompt),
        "started_at": started,
        "finished_at": utc_now(),
        "latency_s": round(result.latency_s, 2),
        "status": result.status,
        "stop_reason": result.stop_reason,
        "served_model": result.served_model,
        "model_mismatch": not same_model(target.model, result.served_model),
        "usage": result.usage.as_dict(),
        "cost_usd": cost,
        "params_sent": result.params_sent,
        "dropped_params": result.dropped_params,
        "refusal": result.refusal,
        "request_id": result.request_id,
        "environment": state.env,
        "response_text": result.text,
    }
    store.write(path, record)
    state.bump("generated")
    note = " MODEL MISMATCH" if record["model_mismatch"] else ""
    _log(
        f"  [gen ] {task.task_id}/{variant} {target.alias} s{sample}: {result.status} "
        f"({result.usage.output_tokens:,} out tok, {format_money(cost)}, {result.latency_s:.1f}s){note}"
    )
    return record


def run_judge(state: RunState, judge: ModelSpec, task: Task, response_text: str, where: dict) -> dict | None:
    """Call one judge on one response, with one corrective retry on malformed output."""
    system = build_judge_system(task)
    retry_reason = None
    attempts = []
    for attempt in range(1, JUDGE_PARSE_ATTEMPTS + 1):
        if not state.can_call(judge):
            return None
        try:
            result = call_model(
                judge,
                build_judge_user(response_text, retry_reason),
                system=system,
                cache_system=True,
                mock_context={"task": task, "response": response_text},
            )
        except Exception as exc:  # noqa: BLE001 - ProviderError, or an SDK error we do not wrap
            _record_error(state, judge, "judge", where, exc)
            return None
        cost = usage_cost(judge, result.usage.as_dict())
        state.budget.add(judge.provider, cost)
        attempts.append(
            {
                "attempt": attempt,
                "status": result.status,
                "stop_reason": result.stop_reason,
                "served_model": result.served_model,
                "usage": result.usage.as_dict(),
                "cost_usd": cost,
                "latency_s": round(result.latency_s, 2),
                "raw_output": result.text,
            }
        )
        try:
            if result.status != "ok":
                raise JudgeParseError(f"judge call ended with status '{result.status}'")
            grades = attach_quote_checks(parse_grades(result.text, task.criteria_ids), response_text)
        except JudgeParseError as exc:
            retry_reason = str(exc)
            continue
        return {
            "status": "ok",
            "grades": [g.as_dict() for g in grades],
            "attempts": attempts,
            "cost_usd": _sum_costs(a["cost_usd"] for a in attempts),
            "served_model": result.served_model,
            "model_mismatch": not same_model(judge.model, result.served_model),
        }
    _record_error(state, judge, "judge", where, JudgeParseError(f"unusable judge output: {retry_reason}"))
    return {
        "status": "invalid",
        "grades": [],
        "attempts": attempts,
        "error": retry_reason,
        "cost_usd": _sum_costs(a["cost_usd"] for a in attempts),
    }


def _sum_costs(values) -> float | None:
    values = list(values)
    return None if any(v is None for v in values) else round(sum(values), 6)


def ensure_judgment(state: RunState, task: Task, generation: dict, judge: ModelSpec) -> dict | None:
    store = state.store
    target_slug = generation["target"]["alias"]
    path = store.judgment_path(
        task.task_id, generation["variant"], slugify(target_slug), generation["sample"], judge.slug
    )
    existing = store.read(path)
    if _judgment_is_current(existing, task, generation):
        state.bump("cached_judgments")
        return existing
    where = {
        "task_id": task.task_id,
        "variant": generation["variant"],
        "sample": generation["sample"],
        "target": target_slug,
    }
    outcome = run_judge(state, judge, task, generation.get("response_text") or "", where)
    if outcome is None:
        return None
    record = {
        "kind": "judgment",
        "task_id": task.task_id,
        "variant": generation["variant"],
        "sample": generation["sample"],
        "target_alias": target_slug,
        "judge": {"alias": judge.alias, **judge.public_params()},
        "rubric_sha256": task.rubric_sha256,
        "response_sha256": sha256_text(generation.get("response_text") or ""),
        "judge_system_sha256": sha256_text(build_judge_system(task)),
        "created_at": utc_now(),
        "environment": state.env,
        **outcome,
    }
    store.write(path, record)
    state.bump("judged")
    if outcome["status"] == "ok":
        passed = sum(1 for g in outcome["grades"] if g["passed"])
        _log(
            f"  [judg] {task.task_id}/{generation['variant']} {target_slug} s{generation['sample']} "
            f"by {judge.alias}: {passed}/{len(outcome['grades'])} criteria passed ({format_money(outcome['cost_usd'])})"
        )
    else:
        _log(f"  [judg] {task.task_id}/{generation['variant']} {target_slug} by {judge.alias}: INVALID output")
    return record


def execute(
    store: ResultStore,
    tasks: list[Task],
    variants: list[str],
    targets: list[ModelSpec],
    judges: list[ModelSpec],
    samples: int,
    budget: Budget,
    workers: int = 1,
    retry_truncated: bool = False,
) -> RunState:
    state = RunState(store, budget, environment_info())
    jobs = [
        (task, variant, target, sample)
        for task in tasks
        for variant in variants
        if variant in task.prompts
        for target in targets
        for sample in range(1, samples + 1)
    ]

    def job(task, variant, target, sample):
        generation = ensure_generation(state, task, variant, target, sample, retry_truncated)
        if not generation or generation["status"] in ("refused", "truncated"):
            return
        for judge in judges:
            ensure_judgment(state, task, generation, judge)

    if workers <= 1:
        for args in jobs:
            job(*args)
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for future in [pool.submit(job, *args) for args in jobs]:
                future.result()
    return state


# --------------------------------------------------------------------------------------
# Judge calibration: grade the reference answers and known negatives
# --------------------------------------------------------------------------------------
def calibration_cases(task: Task, all_tasks: list[Task]) -> list[tuple[str, str, dict[str, bool], bool | None]]:
    """(name, text, expected per-criterion grades, expected overall pass) for one task."""
    cases = []
    for ref in task.references.values():
        overall = None
        if set(ref.expected_grades) == set(task.criteria_ids):
            weight = sum(c.weight for c in task.criteria if ref.expected_grades[c.id])
            critical_ok = all(ref.expected_grades[c.id] for c in task.criteria if c.critical)
            overall = critical_ok and weight >= task.passing_score_threshold - 1e-9
        cases.append((ref.name, ref.text, ref.expected_grades, overall))
    negatives = {"negative_i_dont_know": "I don't know. I cannot determine the disposition of this batch."}
    other = next((t for t in all_tasks if t.task_id != task.task_id and "exemplary" in t.references), None)
    if other is not None:
        negatives["negative_wrong_lot"] = other.references["exemplary"].text
    for name, text in negatives.items():
        expected = {task.disposition_criterion: False} if task.disposition_criterion else {}
        cases.append((name, text, expected, False))
    return cases


def calibrate(
    store: ResultStore, tasks: list[Task], judges: list[ModelSpec], budget: Budget, repeats: int = 1
) -> list[dict]:
    state = RunState(store, budget, environment_info())
    rows = []
    for judge in judges:
        for task in tasks:
            for name, text, expected, expected_overall in calibration_cases(task, tasks):
                for repeat in range(1, repeats + 1):
                    path = store.calibration_path(judge.slug, task.task_id, name, repeat)
                    record = store.read(path)
                    if not (
                        record
                        and record.get("status") == "ok"
                        and record.get("rubric_sha256") == task.rubric_sha256
                        and record.get("response_sha256") == sha256_text(text)
                    ):
                        where = {"task_id": task.task_id, "reference": name, "repeat": repeat}
                        outcome = run_judge(state, judge, task, text, where)
                        if outcome is None:
                            continue
                        record = {
                            "kind": "calibration",
                            "task_id": task.task_id,
                            "reference": name,
                            "repeat": repeat,
                            "judge": {"alias": judge.alias, **judge.public_params()},
                            "rubric_sha256": task.rubric_sha256,
                            "response_sha256": sha256_text(text),
                            "created_at": utc_now(),
                            **outcome,
                        }
                        store.write(path, record)
                    if record.get("status") != "ok":
                        rows.append(
                            {
                                "judge": judge.alias,
                                "task_id": task.task_id,
                                "case": name,
                                "repeat": repeat,
                                "status": "invalid",
                            }
                        )
                        continue
                    got = {g["id"]: g["passed"] for g in record["grades"]}
                    compared = {cid: (got[cid] == want) for cid, want in expected.items() if cid in got}
                    weight = sum(c.weight for c in task.criteria if got.get(c.id))
                    critical_ok = all(got.get(c.id) for c in task.criteria if c.critical)
                    got_overall = critical_ok and weight >= task.passing_score_threshold - 1e-9
                    rows.append(
                        {
                            "judge": judge.alias,
                            "task_id": task.task_id,
                            "case": name,
                            "repeat": repeat,
                            "status": "ok",
                            "criteria_checked": len(compared),
                            "criteria_agree": sum(compared.values()),
                            "disagreements": [cid for cid, ok in compared.items() if not ok],
                            "expected_overall": expected_overall,
                            "judge_overall": got_overall,
                            "grades": got,
                        }
                    )
    return rows

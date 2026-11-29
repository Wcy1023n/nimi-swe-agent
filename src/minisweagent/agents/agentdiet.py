"""Delayed single-step AgentDiet reflection for stateless Responses histories."""

import hashlib
import json
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4
from xml.etree.ElementTree import ParseError

from minisweagent import package_dir
from minisweagent.agents.agentdiet_serialization import Step, capture_step, project_reply

# Xiao et al., Artifact of AgentDiet v2 (CC BY 4.0), agents/traj_analyzer.py:42–62.
SYSTEM_PROMPT = (package_dir / "config/benchmarks/agentdiet_system.txt").read_text(encoding="utf-8")


def normalize_usage(usage: dict | None) -> dict:
    def count(value: object) -> int | None:
        return value if type(value) is int and value >= 0 else None

    usage = usage if isinstance(usage, dict) else {}
    incoming, outgoing = count(usage.get("input_tokens")), count(usage.get("output_tokens"))
    total = count(usage.get("total_tokens"))
    if total is None and incoming is not None and outgoing is not None:
        total = incoming + outgoing
    input_details = usage.get("input_tokens_details") or {}
    output_details = usage.get("output_tokens_details") or {}
    input_details = input_details if isinstance(input_details, dict) else {}
    output_details = output_details if isinstance(output_details, dict) else {}
    return {
        "input_tokens": incoming,
        "output_tokens": outgoing,
        "total_tokens": total,
        "cached_input_tokens": count(input_details.get("cached_tokens")),
        "cache_write_tokens": count(input_details.get("cache_write_tokens")),
        "reasoning_tokens": count(output_details.get("reasoning_tokens")),
    }


@dataclass(frozen=True)
class AgentDietPolicy:
    enabled: bool = False
    a: int = 2
    b: int = 1
    theta: int = 500
    reflection_model: str = "gpt-6.1-terra"
    reasoning_effort: str = "high"

    def __post_init__(self):
        if type(self.enabled) is not bool or any(
            type(value) is not int or value < 0 for value in (self.a, self.b, self.theta)
        ):
            raise ValueError("AgentDiet needs a boolean enabled flag and nonnegative integer a, b and theta")


@dataclass(frozen=True)
class ReflectionRequest:
    system: str
    prompt: str
    target_step_id: int
    window_step_ids: tuple[int, ...]
    model: str
    reasoning_effort: str
    window_xml: str


@dataclass(frozen=True)
class ReflectionResult:
    text: str | None = None
    status: str = "ok"
    usage: dict | None = None
    cost_usd: float | None = None
    returned_model: str | None = None
    budget_debit_usd: float | None = None
    http_status: int | None = None

    def __post_init__(self):
        if self.cost_usd is not None and (not math.isfinite(self.cost_usd) or self.cost_usd < 0):
            raise ValueError("A reflection receipt must report a finite nonnegative cost or None")


class ReflectionSkipped(Exception):
    """The shared budget refused the reflection before dispatch."""


@dataclass
class StepRecord:
    start: int
    raw: Step
    effective: Step
    xml: str | None


class AgentDiet:
    def __init__(
        self,
        policy: AgentDietPolicy,
        reflect: Callable[[ReflectionRequest], ReflectionResult],
        *,
        trace_path: Path | None = None,
        cost_bound_usd: float | None = None,
    ):
        if cost_bound_usd is not None and (not math.isfinite(cost_bound_usd) or cost_bound_usd < 0):
            raise ValueError("The reflection cost bound must be finite and nonnegative")
        self.policy = policy
        self.reflect = reflect
        self.trace_path = trace_path
        self.cost_bound_usd = cost_bound_usd
        self.steps: list[StepRecord] = []
        self.events: list[dict] = []
        self.encoding = None
        if policy.enabled:
            import tiktoken

            self.encoding = tiktoken.encoding_for_model("gpt-4o")

    def tokens(self, xml: str) -> int:
        assert self.encoding is not None
        return len(self.encoding.encode_ordinary(xml))

    def _record(self, kind: str, **fields) -> None:
        event = {"event": kind, **fields}
        if self.trace_path is not None:
            self.trace_path.parent.mkdir(parents=True, exist_ok=True)
            with self.trace_path.open("a" if self.events else "x", encoding="utf-8") as stream:
                stream.write(json.dumps(event, ensure_ascii=False, allow_nan=False) + "\n")
        self.events.append(event)

    def effective_messages(self, raw: list[dict]) -> list[dict]:
        view = list(raw)
        for record in self.steps:
            if record.raw is record.effective:
                continue
            stop = record.start + len(record.raw.messages)
            source = raw[record.start : stop]
            if len(source) != len(record.raw.messages) or any(
                live is not captured for live, captured in zip(source, record.raw.messages, strict=True)
            ):
                raise ValueError("AgentDiet replacement belongs to a different raw history")
            view[record.start : stop] = record.effective.messages
        return view

    def completed(
        self,
        history: list[dict],
        response: dict,
        observations: list[dict],
        *,
        remaining_usd: float | None = None,
        limit_reason: str | None = None,
    ) -> float | None:
        """Record a completed turn and return the budget debit for a dispatched reflection."""
        if not self.policy.enabled:
            return None
        start = len(history) - len(observations) - 1
        if start < 0 or any(
            live is not captured for live, captured in zip(history[start:], (response, *observations), strict=True)
        ):
            raise ValueError("AgentDiet requires the complete interaction to be appended first")
        if self.steps and start < self.steps[-1].start + len(self.steps[-1].raw.messages):
            raise ValueError("AgentDiet has already processed this completed interaction")
        step_id = len(self.steps) + 1
        try:
            step = capture_step(step_id, response, observations)
        except ValueError as exc:
            self._record("step_excluded", raw_start=start, reason=str(exc))
            return None

        self.steps.append(StepRecord(start, step, step, step.render() if step.is_xml_safe() else None))
        self._record("step", step_id=step_id, raw_start=start, raw_message_count=len(step.messages))
        target_id = step_id - self.policy.a
        if target_id < 1:
            return None
        first_id = max(1, target_id - self.policy.b)
        window_ids = tuple(range(first_id, step_id + 1))
        decision = {"after_step_id": step_id, "target_step_id": target_id, "window_step_ids": window_ids}
        target = self.steps[target_id - 1]
        if target.xml is None:
            self._record("decision", **decision, outcome="unserializable_target")
            return None

        decision["original_tokens"] = self.tokens(target.xml)
        if decision["original_tokens"] <= self.policy.theta:
            self._record("decision", **decision, outcome="target_at_or_below_threshold")
            return None
        window = [record.xml for record in self.steps[first_id - 1 : step_id]]
        if limit_reason is None and remaining_usd is not None:
            if self.cost_bound_usd is None or self.cost_bound_usd >= remaining_usd:
                limit_reason = "insufficient_reflection_budget"
        if limit_reason is not None or any(xml is None for xml in window):
            self._record("decision", **decision, outcome=limit_reason or "unserializable_window")
            return None

        window_xml = "\n".join(xml for xml in window if xml is not None)
        initial_prompt = None
        if target_id <= self.policy.b:
            # The published implementation includes the original user prompt before the first step.
            initial_prompt = next(
                (
                    message["content"]
                    for message in history[: self.steps[0].start]
                    if message.get("role") == "user" and isinstance(message.get("content"), str)
                ),
                None,
            )
        context = f"{initial_prompt}\n{window_xml}" if initial_prompt is not None else window_xml
        prompt = f"{context}\n\nNow, compress the step {target_id}."
        request = ReflectionRequest(
            SYSTEM_PROMPT,
            prompt,
            target_id,
            window_ids,
            self.policy.reflection_model,
            self.policy.reasoning_effort,
            window_xml,
        )
        try:
            result, debit = self._reflect(request)
        except ReflectionSkipped as exc:
            self._record("decision", **decision, outcome=str(exc))
            return None
        if result.status != "ok" or not result.text:
            self._record("decision", **decision, outcome=result.status if result.status != "ok" else "empty_reply")
            return debit
        if self.cost_bound_usd is not None and result.cost_usd is not None and result.cost_usd > self.cost_bound_usd:
            self._record("decision", **decision, outcome="cost_over_reservation")
            return debit
        try:
            projected = project_reply(target.raw, result.text)
        except (ParseError, ValueError) as exc:
            self._record("decision", **decision, outcome="invalid_reply", reason=str(exc))
            return debit
        reduced = projected.render()
        decision["effective_tokens"] = self.tokens(reduced)
        decision["saved_tokens"] = decision["original_tokens"] - decision["effective_tokens"]
        if decision["saved_tokens"] <= self.policy.theta:
            self._record("decision", **decision, outcome="reduction_at_or_below_threshold")
            return debit

        target.effective, target.xml = projected, reduced
        self._record("decision", **decision, outcome="accepted", effective_xml=reduced)
        return debit

    def _reflect(self, request: ReflectionRequest) -> tuple[ReflectionResult, float]:
        start = time.perf_counter()
        timestamp = datetime.now(timezone.utc).isoformat()
        error_type = None
        try:
            result = self.reflect(request)
        except (TimeoutError, ConnectionError) as exc:
            error_type = type(exc).__name__
            result = ReflectionResult(status="timeout" if isinstance(exc, TimeoutError) else "connection_error")
        debit = result.budget_debit_usd
        if debit is None:
            debit = result.cost_usd if result.cost_usd is not None else self.cost_bound_usd or 0.0
        self._record(
            "reflection_call",
            call_type="reflection",
            request_id=uuid4().hex,
            target_step_id=request.target_step_id,
            window_step_ids=request.window_step_ids,
            requested_model=request.model,
            reasoning_effort=request.reasoning_effort,
            returned_model=result.returned_model,
            prompt_sha256=hashlib.sha256((request.system + "\n" + request.prompt).encode()).hexdigest(),
            status=result.status,
            http_status=result.http_status,
            error_type=error_type,
            usage_raw=result.usage,
            normalized_usage=normalize_usage(result.usage),
            cost_usd=result.cost_usd,
            budget_debit_usd=debit,
            started_at=timestamp,
            latency_seconds=time.perf_counter() - start,
        )
        return result, debit

    def summary(self) -> dict:
        calls = [event for event in self.events if event["event"] == "reflection_call"]
        observed = sum(event["cost_usd"] for event in calls if event["cost_usd"] is not None)
        return {
            "completed_steps": len(self.steps),
            "replaced_step_ids": [record.raw.step_id for record in self.steps if record.raw is not record.effective],
            "reflection_calls": len(calls),
            "reflection_cost_usd": observed if all(event["cost_usd"] is not None for event in calls) else None,
            "reflection_budget_debit_usd": sum(event["budget_debit_usd"] for event in calls),
        }

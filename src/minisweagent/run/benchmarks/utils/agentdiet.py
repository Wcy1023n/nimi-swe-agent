import math
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import uuid4

from openai import APIConnectionError, APIStatusError, APITimeoutError, OpenAI

from minisweagent import Environment
from minisweagent.agents.agentdiet import (
    AgentDiet,
    AgentDietPolicy,
    ReflectionRequest,
    ReflectionResult,
    normalize_usage,
)
from minisweagent.models import GLOBAL_MODEL_STATS
from minisweagent.models.litellm_response_model import LitellmResponseModel
from minisweagent.run.benchmarks.utils.common import ProgressTrackingAgent


@dataclass(frozen=True)
class ReflectionRates:
    """USD per million tokens from the run's pricing snapshot."""

    uncached: float
    cache_read: float
    cache_write: float
    output: float

    def __post_init__(self):
        if any(not math.isfinite(rate) or rate < 0 for rate in asdict(self).values()):
            raise ValueError("Reflection rates must be finite and nonnegative")

    def cost(self, usage: dict | None) -> float | None:
        counts = normalize_usage(usage)
        incoming, outgoing = counts["input_tokens"], counts["output_tokens"]
        cached, written = counts["cached_input_tokens"], counts["cache_write_tokens"]
        if written is None and self.cache_write == self.uncached:
            written = 0
        if incoming is None or outgoing is None or cached is None or written is None or cached + written > incoming:
            return None
        return (
            (incoming - cached - written) * self.uncached
            + cached * self.cache_read
            + written * self.cache_write
            + outgoing * self.output
        ) / 1_000_000


@dataclass(frozen=True)
class AgentDietConfig(AgentDietPolicy):
    max_reflection_calls: int = 17
    max_output_tokens: int = 1200
    timeout_seconds: int = 120
    cost_bound_usd: float | None = None
    usd_per_million: dict[str, float] | None = None

    def __post_init__(self):
        super().__post_init__()
        if any(
            type(value) is not int or value <= 0
            for value in (self.max_reflection_calls, self.max_output_tokens, self.timeout_seconds)
        ):
            raise ValueError("AgentDiet reflection call, output token and timeout limits must be positive integers")


class AgentDietAgent(ProgressTrackingAgent):
    def __init__(self, model: LitellmResponseModel, env: Environment, *, agentdiet: dict, instance_dir: Path, **kwargs):
        super().__init__(model, env, **kwargs)
        if not isinstance(model, LitellmResponseModel):
            raise ValueError("AgentDiet requires the LiteLLM Responses model")
        settings = model.config.model_kwargs
        if settings.get("store") is not False or settings.get("previous_response_id") or settings.get("conversation"):
            raise ValueError("AgentDiet requires explicit stateless Responses history with store=false")
        self.diet_config = AgentDietConfig(**agentdiet)
        self.rates = (
            ReflectionRates(**self.diet_config.usd_per_million)
            if self.diet_config.usd_per_million is not None
            else None
        )
        self._client: OpenAI | None = None
        self._started = False
        self._reflection_calls = 0
        self._trace_path = Path("agentdiet") / f"{uuid4().hex}.jsonl"
        self.diet = AgentDiet(
            self.diet_config,
            self._reflect,
            trace_path=instance_dir / self._trace_path,
            cost_bound_usd=self.diet_config.cost_bound_usd,
        )

    def run(self, task: str = "", **kwargs) -> dict:
        if self._started:
            raise ValueError("AgentDiet requires a new agent for a new attempt")
        self._started = True
        try:
            return super().run(task, **kwargs)
        finally:
            if self._client is not None:
                self._client.close()

    def _get_query_messages(self) -> list[dict]:
        return self.diet.effective_messages(self.messages)

    def execute_actions(self, message: dict) -> list[dict]:
        observations = super().execute_actions(message)
        remaining = min(
            (
                limit - spent
                for limit, spent in (
                    (self.config.cost_limit, self.cost),
                    (GLOBAL_MODEL_STATS.cost_limit, GLOBAL_MODEL_STATS.cost),
                )
                if limit > 0
            ),
            default=None,
        )
        reason = None
        if 0 < self.config.step_limit <= self.n_calls:
            reason = "no_remaining_agent_step"
        elif 0 < self.config.wall_time_limit_seconds <= time.time() - self._start_time:
            reason = "wall_time_limit"
        elif 0 < GLOBAL_MODEL_STATS.call_limit <= GLOBAL_MODEL_STATS.n_calls + 1:
            reason = "global_call_limit"
        elif remaining is not None and remaining <= 0:
            reason = "cost_limit"
        elif self._reflection_calls >= self.diet_config.max_reflection_calls:
            reason = "reflection_call_limit"
        debit = self.diet.completed(
            self.messages,
            message,
            observations,
            remaining_usd=remaining if self.diet_config.cost_bound_usd is not None else None,
            limit_reason=reason,
        )
        if debit is not None:
            self.cost += debit
            GLOBAL_MODEL_STATS.add(debit)
        return observations

    def _reflect(self, request: ReflectionRequest) -> ReflectionResult:
        if self._client is None:
            settings = self.model.config.model_kwargs
            self._client = OpenAI(
                api_key=settings.get("api_key"),
                base_url=settings.get("api_base") or settings.get("base_url"),
                max_retries=0,
                timeout=self.diet_config.timeout_seconds,
            )
        self._reflection_calls += 1
        try:
            response = self._client.responses.create(
                model=request.model,
                instructions=request.system,
                input=request.prompt,
                reasoning={"effort": request.reasoning_effort},
                max_output_tokens=self.diet_config.max_output_tokens,
                store=False,
            )
        except APITimeoutError:
            return ReflectionResult(status="timeout")
        except APIConnectionError:
            return ReflectionResult(status="connection_error")
        except APIStatusError as exc:
            return ReflectionResult(status="http_error", http_status=exc.status_code)
        status = "ok" if response.status == "completed" else response.status or "unknown_status"
        if any(
            getattr(block, "type", None) == "refusal"
            for item in response.output
            for block in (getattr(item, "content", None) or ())
        ):
            status = "refused"
        usage = response.usage.model_dump() if response.usage else None
        return ReflectionResult(
            text=response.output_text if status == "ok" else None,
            status=status,
            usage=usage,
            cost_usd=self.rates.cost(usage) if self.rates is not None else None,
            returned_model=response.model,
        )

    def serialize(self, *extra_dicts) -> dict:
        data = super().serialize(*extra_dicts)
        data["info"]["agentdiet"] = {
            **self.diet.summary(),
            "config": asdict(self.diet_config),
            "trace_path": self._trace_path.as_posix() if self.diet.events else None,
        }
        return data

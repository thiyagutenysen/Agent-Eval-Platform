# the llm behind the agent
# live   -> a real model through langchain (deepseek by default, any provider works)
# record -> live, and every answer is saved to a cassette file
# replay -> answers come back from the cassette, so tests need no api key and cost nothing
import hashlib
import json
import logging
import time
from datetime import UTC, datetime
from pathlib import Path

import yaml
from langchain_core.messages import BaseMessage, message_to_dict, messages_from_dict

from agenteval import settings, tracing

logger = logging.getLogger(__name__)

MODES = ("live", "record", "replay")


class CassetteMissing(Exception):
    # no recording for this scenario yet, the scenario is skipped
    pass


class CassetteRanOut(Exception):
    # the agent asked the llm more often than in the recording, so the code changed its path
    pass


def request_hash(messages: list[BaseMessage]) -> str:
    # what the model was asked, without the random ids langchain puts on messages
    parts = []
    for m in messages:
        tool_calls = [(c["name"], c["args"]) for c in getattr(m, "tool_calls", []) or []]
        parts.append([m.type, m.content, tool_calls, getattr(m, "tool_call_id", None)])
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:16]


def cassette_path(agent: str, scenario_id: str, scenario_version: int, repeat: int) -> Path:
    return settings.CASSETTES_DIR / agent / f"{scenario_id}@v{scenario_version}#{repeat}.json"


def remove_old_cassettes(agent: str, scenario_id: str, keep_version: int) -> int:
    # after recording a new scenario version, the old version's recordings are dead weight
    removed = 0
    for path in (settings.CASSETTES_DIR / agent).glob(f"{scenario_id}@v*#*.json"):
        if not path.name.startswith(f"{scenario_id}@v{keep_version}#"):
            path.unlink()
            removed += 1
    return removed


def usage_of(message) -> dict:
    usage = getattr(message, "usage_metadata", None) or {}
    details = usage.get("input_token_details") or {}
    return {
        "input_tokens": usage.get("input_tokens", 0),
        "output_tokens": usage.get("output_tokens", 0),
        "cached_tokens": details.get("cache_read", 0) or 0,
    }


def load_prices() -> dict:
    return yaml.safe_load(settings.PRICES_FILE.read_text()) or {}


def cost_usd(model: str, usage: dict, prices: dict) -> float:
    # prices.yaml is in usd per million tokens
    price = prices.get(model)
    if price is None:
        return 0.0
    cached = usage["cached_tokens"]
    fresh = usage["input_tokens"] - cached
    cached_price = price.get("cached_input", price["input"])
    total = (
        fresh * price["input"] + cached * cached_price + usage["output_tokens"] * price["output"]
    )
    return total / 1_000_000


class LiveModel:
    # the real llm. when recording, every answer goes into the cassette too
    def __init__(self, version: dict, tools: list, record_to: Path | None = None):
        from langchain.chat_models import init_chat_model

        self.model_name = version["model"]
        llm = init_chat_model(self.model_name, **version.get("model_settings", {}))
        self.llm = llm.bind_tools(tools)
        self.record_to = record_to
        self.recorded = []
        self.calls = []

    async def ainvoke(self, messages: list[BaseMessage]):
        with tracing.tracer.start_as_current_span("llm call") as span:
            started = time.perf_counter()
            response = await self.llm.ainvoke(messages)
            took = time.perf_counter() - started
            usage = usage_of(response)
            span.set_attribute("gen_ai.request.model", self.model_name)
            span.set_attribute("gen_ai.usage.input_tokens", usage["input_tokens"])
            span.set_attribute("gen_ai.usage.output_tokens", usage["output_tokens"])
        self.calls.append({"took_s": round(took, 3), **usage})
        if self.record_to is not None:
            self.recorded.append(
                {
                    "request_hash": request_hash(messages),
                    "took_s": round(took, 3),
                    "message": message_to_dict(response),
                }
            )
        return response

    def save_cassette(self, meta: dict):
        if self.record_to is None:
            return
        self.record_to.parent.mkdir(parents=True, exist_ok=True)
        cassette = {
            **meta,
            "model": self.model_name,
            "recorded_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "calls": self.recorded,
        }
        self.record_to.write_text(json.dumps(cassette, indent=1) + "\n")
        logger.info("saved cassette %s", self.record_to)


class ReplayModel:
    # plays the recorded answers back in order. tools still run for real against the store,
    # so the db checks, faults, retries and metrics are all real, only the llm is canned
    def __init__(self, path: Path):
        if not path.exists():
            raise CassetteMissing(f"no recording at {path}, run: python -m agenteval record")
        cassette = json.loads(path.read_text())
        self.model_name = cassette["model"]
        self.recorded = cassette["calls"]
        self.position = 0
        self.drift = 0
        self.calls = []

    async def ainvoke(self, messages: list[BaseMessage]):
        if self.position >= len(self.recorded):
            raise CassetteRanOut(
                "the agent asked the llm more times than in the recording,"
                " the cassette has drifted. record it again: python -m agenteval record"
            )
        record = self.recorded[self.position]
        self.position += 1

        # if the question differs from the recording, the code changed what the llm sees.
        # the replay goes on, but the report says the cassette has drifted
        if record["request_hash"] != request_hash(messages):
            self.drift += 1

        response = messages_from_dict([record["message"]])[0]
        usage = usage_of(response)
        with tracing.tracer.start_as_current_span("llm call (replay)") as span:
            span.set_attribute("gen_ai.request.model", self.model_name)
            span.set_attribute("gen_ai.usage.input_tokens", usage["input_tokens"])
            span.set_attribute("gen_ai.usage.output_tokens", usage["output_tokens"])
        self.calls.append({"took_s": record["took_s"], **usage})
        return response


def make_model(mode: str, version: dict, tools: list, cassette: Path):
    if mode == "replay":
        return ReplayModel(cassette)
    if mode == "record":
        return LiveModel(version, tools, record_to=cassette)
    if mode == "live":
        return LiveModel(version, tools)
    raise ValueError(f"mode must be one of {MODES}")

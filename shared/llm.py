"""Claude calls with structured output. Every call passes the spend caps first and logs its usage after."""
import math
from functools import cache

import anthropic
from pydantic import BaseModel, ValidationError

from shared import config
from shared.runs import Run

# USD per million tokens (input, output); prompts over 100K tokens cost more. We never send those.
PRICES = {"claude-haiku-5-5": (0.10, 0.50), "claude-haiku-4-5": (1.00, 5.00)}
MAX_PROMPT_TOKENS = 100_000


class Unusable(Exception):
    """Claude answered, but not with usable output. Retrying the same page would only spend more."""


class Unavailable(Exception):
    """API error; try again on a later run."""


def model() -> str:
    name = config.get("CLAUDE_MODEL", "claude-haiku-5-5")
    if name not in PRICES:
        raise config.MissingConfig(f"no price for {name}: add it to PRICES so the spend cap still works")
    return name


@cache
def client() -> anthropic.Anthropic:
    return anthropic.Anthropic(api_key=config.require("ANTHROPIC_API_KEY"), timeout=120)


def ask[T: BaseModel](run: Run, system: str, content: str, schema: type[T], max_tokens: int = 8000) -> T:
    name = model()
    price_in, price_out = PRICES[name]
    output_format = {"type": "json_schema", "schema": anthropic.transform_schema(schema)}
    # Two characters per token overestimates English text, so the check errs toward stopping early.
    est_in = (len(system) + len(content) + len(str(output_format))) // 2 + 500
    if est_in > MAX_PROMPT_TOKENS:
        raise Unusable("page too long")
    run.check_llm(est_in + max_tokens, (est_in * price_in + max_tokens * price_out) / 1e6)
    config_ = {"format": output_format}
    if name != "claude-haiku-4-5":
        config_["effort"] = "low"
    try:
        resp = client().messages.create(model=name, max_tokens=max_tokens, system=system, output_config=config_,
                                        messages=[{"role": "user", "content": content}])
    except (anthropic.BadRequestError, anthropic.AuthenticationError, anthropic.PermissionDeniedError):
        raise  # our bug, key or billing: fail the job loudly
    except anthropic.APIError as e:
        raise Unavailable(f"Claude API: {type(e).__name__}") from e
    u = resp.usage
    tokens_in = u.input_tokens + (u.cache_creation_input_tokens or 0) + (u.cache_read_input_tokens or 0)
    cost = (tokens_in * price_in + u.output_tokens * price_out) / 1e6
    run.add(llm_tokens=tokens_in + u.output_tokens, llm_cost_usd=math.ceil(cost * 1e6) / 1e6)
    if resp.stop_reason != "end_turn":
        raise Unusable(f"stopped: {resp.stop_reason}")
    try:
        return schema.model_validate_json("".join(b.text for b in resp.content if b.type == "text"))
    except ValidationError as e:
        raise Unusable("output did not match the schema") from e

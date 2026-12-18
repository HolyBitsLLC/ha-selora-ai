"""Tests for the LLM budget governor."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

from homeassistant.util import dt as dt_util
import pytest

from custom_components.selora_ai.budget import (
    BudgetGovernor,
    budget_config_from_options,
    sanitize_budget_updates,
)
from custom_components.selora_ai.const import (
    BUDGET_STATUS_DISABLED,
    BUDGET_STATUS_HARD_LIMIT,
    BUDGET_STATUS_SOFT_LIMIT,
    CONF_BUDGET_DAILY_MODE,
    CONF_BUDGET_DAILY_TOKENS,
    CONF_BUDGET_DAILY_USD,
    CONF_BUDGET_ENABLED,
    CONF_BUDGET_EXEMPT_LOCAL,
    CONF_BUDGET_MONTHLY_MODE,
    CONF_BUDGET_MONTHLY_TOKENS,
    CONF_BUDGET_MONTHLY_USD,
    CONF_BUDGET_SOFT_PACING_SECONDS,
)
from custom_components.selora_ai.llm_client import LLMClient
from custom_components.selora_ai.providers import create_provider
from custom_components.selora_ai.usage_store import UsageStore


def _event(
    *,
    provider: str = "anthropic",
    model: str = "claude-sonnet-4-6",
    input_tokens: int = 100,
    output_tokens: int = 50,
    cost_usd: float = 0.01,
    timestamp: str | None = None,
) -> dict[str, Any]:
    return {
        "timestamp": timestamp or dt_util.utcnow().isoformat(),
        "kind": "chat",
        "provider": provider,
        "model": model,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cost_usd": cost_usd,
    }


@pytest.fixture
def usage_store(hass) -> UsageStore:
    store = UsageStore(hass)
    store._store.async_load = AsyncMock(return_value=None)
    store._store.async_save = AsyncMock()
    return store


async def _governor(hass, store: UsageStore, options: dict[str, Any]) -> BudgetGovernor:
    governor = BudgetGovernor(hass, options, store=store)
    await governor.async_setup()
    return governor


async def test_disabled_by_default_allows_everything(hass, usage_store) -> None:
    governor = await _governor(hass, usage_store, {})
    decision = await governor.check_call("chat", provider_type="anthropic")
    assert decision.allowed is True
    assert decision.status == BUDGET_STATUS_DISABLED
    assert governor.snapshot()["status"] == BUDGET_STATUS_DISABLED


async def test_hard_daily_usd_blocks_cloud_but_exempts_local(hass, usage_store) -> None:
    await usage_store.record(_event(cost_usd=0.6))
    await usage_store.record(_event(cost_usd=0.4))
    governor = await _governor(
        hass,
        usage_store,
        {
            CONF_BUDGET_ENABLED: True,
            CONF_BUDGET_DAILY_USD: 1.0,
            CONF_BUDGET_DAILY_MODE: "hard",
        },
    )
    blocked = await governor.check_call("chat", provider_type="anthropic")
    assert blocked.allowed is False
    assert blocked.status == BUDGET_STATUS_HARD_LIMIT
    assert blocked.code == "budget_hard_limit"
    assert "hard limit" in blocked.message

    # Local providers stay exempt.
    local = await governor.check_call("chat", provider_type="ollama", is_local=True)
    assert local.allowed is True
    assert local.status == "exempt"
    local_selora = await governor.check_call(
        "suggestions", provider_type="selora_local", is_local=True
    )
    assert local_selora.allowed is True

    snapshot = governor.snapshot()
    assert snapshot["status"] == BUDGET_STATUS_HARD_LIMIT
    assert snapshot["daily"]["usd"] == pytest.approx(1.0)
    assert snapshot["daily"]["usd_limit"] == 1.0
    assert snapshot["daily"]["usd_remaining"] == 0.0
    assert snapshot["blocked_calls"] == 1


async def test_monthly_tokens_hard_and_record_event_accumulates(hass, usage_store) -> None:
    await usage_store.record(_event(input_tokens=400, output_tokens=100))
    governor = await _governor(
        hass,
        usage_store,
        {
            CONF_BUDGET_ENABLED: True,
            CONF_BUDGET_MONTHLY_TOKENS: 1000,
            CONF_BUDGET_MONTHLY_MODE: "hard",
        },
    )
    assert governor.snapshot()["monthly"]["tokens"] == 500
    allowed = await governor.check_call("chat", provider_type="openai")
    assert allowed.allowed is True

    # A flushed event is accounted immediately before its persistence task.
    governor.record_event(_event(input_tokens=300, output_tokens=200, cost_usd=0.0))
    assert governor.snapshot()["monthly"]["tokens"] == 1000
    blocked = await governor.check_call("suggestions", provider_type="openai")
    assert blocked.allowed is False
    assert blocked.code == "budget_hard_limit"


async def test_soft_limit_paces_background_but_allows_interactive(hass, usage_store) -> None:
    await usage_store.record(_event(cost_usd=0.01))
    governor = await _governor(
        hass,
        usage_store,
        {
            CONF_BUDGET_ENABLED: True,
            CONF_BUDGET_DAILY_USD: 0.01,
            CONF_BUDGET_DAILY_MODE: "soft",
            CONF_BUDGET_SOFT_PACING_SECONDS: 30,
        },
    )
    first = await governor.check_call("suggestions", provider_type="anthropic")
    assert first.allowed is True
    assert first.paced is True
    assert first.status == BUDGET_STATUS_SOFT_LIMIT

    second = await governor.check_call("raw", provider_type="anthropic")
    assert second.allowed is False
    assert second.code == "budget_soft_pacing"
    assert second.retry_after is not None and second.retry_after >= 1

    interactive = await governor.check_call("chat", provider_type="anthropic")
    assert interactive.allowed is True
    assert interactive.status == BUDGET_STATUS_SOFT_LIMIT

    snapshot = governor.snapshot()
    assert snapshot["status"] == BUDGET_STATUS_SOFT_LIMIT
    assert snapshot["paced_calls"] == 1
    assert snapshot["blocked_calls"] == 1
    assert snapshot["backoff_seconds"] == 60
    assert snapshot["next_background_at"] is not None


async def test_local_usage_excluded_when_exempt_and_included_when_not(hass, usage_store) -> None:
    await usage_store.record(
        _event(provider="ollama", model="llama4", input_tokens=900, output_tokens=0)
    )
    await usage_store.record(
        _event(provider="anthropic", input_tokens=100, output_tokens=0, cost_usd=0.5)
    )
    options = {
        CONF_BUDGET_ENABLED: True,
        CONF_BUDGET_DAILY_TOKENS: 100,
        CONF_BUDGET_DAILY_MODE: "hard",
        CONF_BUDGET_EXEMPT_LOCAL: True,
    }
    governor = await _governor(hass, usage_store, options)
    assert governor.snapshot()["daily"]["tokens"] == 100
    blocked = await governor.check_call("chat", provider_type="anthropic")
    assert blocked.allowed is False
    assert blocked.status == BUDGET_STATUS_HARD_LIMIT

    # Turning off the exemption reloads totals from the store, including local
    # tokens (now 1000, still over the 100 token cap).
    await governor.async_reconfigure(
        {
            **options,
            CONF_BUDGET_ENABLED: True,
            CONF_BUDGET_DAILY_TOKENS: 2000,
            CONF_BUDGET_EXEMPT_LOCAL: False,
        }
    )
    assert governor.snapshot()["daily"]["tokens"] == 1000
    allowed = await governor.check_call("chat", provider_type="anthropic")
    assert allowed.allowed is True


async def test_soft_limit_resets_after_reconfigure_above_usage(hass, usage_store) -> None:
    await usage_store.record(_event(cost_usd=0.5))
    options = {
        CONF_BUDGET_ENABLED: True,
        CONF_BUDGET_DAILY_USD: 1.0,
        CONF_BUDGET_DAILY_MODE: "soft",
        CONF_BUDGET_SOFT_PACING_SECONDS: 20,
    }
    governor = await _governor(hass, usage_store, options)
    await governor.async_reconfigure({**options, CONF_BUDGET_DAILY_USD: 10.0})
    snapshot = governor.snapshot()
    assert snapshot["status"] == "ok"
    assert snapshot["backoff_seconds"] == 20
    assert snapshot["next_background_at"] is None


async def test_llm_client_preflight_blocks_cloud_and_exempts_local(hass, usage_store) -> None:
    await usage_store.record(_event(cost_usd=1.0))
    governor = await _governor(
        hass,
        usage_store,
        {
            CONF_BUDGET_ENABLED: True,
            CONF_BUDGET_DAILY_USD: 1.0,
            CONF_BUDGET_DAILY_MODE: "hard",
        },
    )

    client = LLMClient(hass, create_provider("anthropic", hass, api_key="test-key"))
    client.set_budget_governor(governor)
    client._provider.send_request = AsyncMock(  # type: ignore[method-assign]
        side_effect=AssertionError("budget governor must block before the provider call")
    )
    text, error = await client.send_request(
        system="s", messages=[{"role": "user", "content": "hi"}]
    )
    assert text is None
    assert error is not None and "hard limit" in error
    client._provider.send_request.assert_not_awaited()

    result = await client.architect_chat("Tell me a fun fact about cats.", entities=[])
    assert result["error"] == "budget_hard_limit"
    assert "hard limit" in result["response"]
    client._provider.send_request.assert_not_awaited()

    with pytest.raises(ConnectionError, match="hard limit"):
        await client.analyze_home_data(
            {
                "devices": [],
                "entity_states": [],
                "automations": [],
                "recorder_history": [],
            }
        )

    # Local providers remain usable under the same hard cloud limit.
    local_client = LLMClient(
        hass, create_provider("ollama", hass, host="http://localhost:11434", model="llama4")
    )
    local_client.set_budget_governor(governor)
    assert local_client.is_configured is True
    local_client._provider.send_request = AsyncMock(  # type: ignore[method-assign]
        return_value=("local ok", None)
    )
    text, error = await local_client.send_request(
        system="s", messages=[{"role": "user", "content": "hi"}]
    )
    assert (text, error) == ("local ok", None)


def test_sanitize_budget_updates_and_config() -> None:
    cleaned = sanitize_budget_updates(
        {
            CONF_BUDGET_ENABLED: "true",
            CONF_BUDGET_DAILY_USD: "-5",
            CONF_BUDGET_MONTHLY_USD: "12.5",
            CONF_BUDGET_DAILY_TOKENS: "1500.7",
            CONF_BUDGET_MONTHLY_TOKENS: -1,
            CONF_BUDGET_DAILY_MODE: "HARD",
            CONF_BUDGET_MONTHLY_MODE: "nonsense",
            CONF_BUDGET_EXEMPT_LOCAL: "false",
            CONF_BUDGET_SOFT_PACING_SECONDS: "1",
        }
    )
    assert cleaned[CONF_BUDGET_ENABLED] is True
    assert cleaned[CONF_BUDGET_DAILY_USD] == 0.0  # invalid negative falls back to 0
    assert cleaned[CONF_BUDGET_MONTHLY_USD] == 12.5
    assert cleaned[CONF_BUDGET_DAILY_TOKENS] == 1500
    assert cleaned[CONF_BUDGET_MONTHLY_TOKENS] == 0
    assert cleaned[CONF_BUDGET_DAILY_MODE] == "hard"
    assert cleaned[CONF_BUDGET_MONTHLY_MODE] == "hard"
    assert cleaned[CONF_BUDGET_EXEMPT_LOCAL] is False
    assert cleaned[CONF_BUDGET_SOFT_PACING_SECONDS] == 5

    config = budget_config_from_options(cleaned)
    assert config.enabled is True
    assert config.monthly_usd == 12.5
    assert config.exempt_local is False
    assert config.as_dict()[CONF_BUDGET_DAILY_MODE] == "hard"

    defaults = budget_config_from_options({})
    assert defaults.enabled is False
    assert defaults.daily_usd == 0.0
    assert defaults.monthly_mode == "hard"
    assert defaults.exempt_local is True

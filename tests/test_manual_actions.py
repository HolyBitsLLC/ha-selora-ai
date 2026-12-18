"""Tests for per-user manual-action behavior analysis."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
import pytest

from custom_components.selora_ai.const import (
    CONF_MANUAL_ACTION_ENABLED,
    CONF_MANUAL_ACTION_EXCLUDE_ENTITIES,
    CONF_MANUAL_ACTION_EXCLUDE_USERS,
    CONF_MANUAL_ACTION_INCLUDE_DOMAINS,
    CONF_MANUAL_ACTION_INCLUDE_USERS,
    CONF_MANUAL_ACTION_LOOKBACK_DAYS,
    CONF_MANUAL_ACTION_MIN_OCCURRENCES,
    PATTERN_TYPE_MANUAL_ROUTINE,
    PATTERN_TYPE_MANUAL_SEQUENCE,
)
from custom_components.selora_ai.manual_actions import (
    ManualAction,
    ManualActionAnalyzer,
    ManualActionConfig,
    ManualUser,
    analyze_manual_actions,
    extract_manual_actions,
    manual_action_config_from_options,
    sanitize_manual_action_updates,
)
from custom_components.selora_ai.pattern_store import PatternStore
from custom_components.selora_ai.suggestion_generator import SuggestionGenerator

from .conftest import MockStore


def _when(day: int, hour: int = 18, minute: int = 0, second: int = 0) -> datetime:
    return datetime(2026, 1, day, hour, minute, second, tzinfo=UTC)


def _action(
    *,
    user_id: str = "alice-id",
    user_name: str = "Alice",
    entity_id: str = "light.living_room",
    state: str = "on",
    day: int = 1,
    hour: int = 18,
    minute: int = 0,
    second: int = 0,
) -> ManualAction:
    return ManualAction(
        user_id=user_id,
        user_name=user_name,
        entity_id=entity_id,
        state=state,
        when=_when(day, hour, minute, second),
    )


def _row(
    *,
    entity_id: str = "light.living_room",
    state: str = "on",
    user_id: str | None = "alice-id",
    when: datetime | None = None,
    **extra: Any,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "entity_id": entity_id,
        "state": state,
        "when": (when or _when(1)).isoformat(),
    }
    if user_id is not None:
        row["context_user_id"] = user_id
    row.update(extra)
    return row


class TestExtractManualActions:
    def test_keeps_user_rows_and_rejects_automation_and_service_contexts(self) -> None:
        users = {
            "alice-id": ManualUser("alice-id", "Alice", ("Alice", "alice")),
            "automation-id": ManualUser(
                "automation-id",
                "Automation",
                ("Automation",),
                system_generated=True,
            ),
            "guest-id": ManualUser("guest-id", "Service", ("Service",)),
        }
        rows = [
            _row(),  # manual UI call_service
            _row(
                user_id="alice-id",
                context_event_type="call_service",
                context_domain="light",
                context_service="turn_on",
            ),
            _row(entity_id="light.hall", user_id=None),  # no attribution
            _row(
                user_id="alice-id",
                context_event_type="automation_triggered",
                context_entity_id="automation.morning",
            ),
            _row(user_id="alice-id", entity_id="light.other", context_entity_id="light.trigger"),
            _row(user_id="automation-id"),
            _row(user_id="guest-id"),
            _row(entity_id="sensor.temperature", state="21"),
            _row(state="unavailable"),
            _row(
                user_id="alice-id",
                context_domain="scene",
                context_service="turn_on",
            ),
        ]
        config = ManualActionConfig()
        actions = extract_manual_actions(
            rows,
            users=users,
            config=config,
            allowed_domains={"light"},
            existing_entities={"light.living_room", "light.hall", "light.other"},
        )
        assert [(a.user_id, a.entity_id, a.state) for a in actions] == [
            ("alice-id", "light.living_room", "on"),
            ("alice-id", "light.living_room", "on"),
        ]

    def test_configurable_user_domain_entity_filters(self) -> None:
        users = {
            "alice-id": ManualUser("alice-id", "Alice", ("Alice",)),
            "bob-id": ManualUser("bob-id", "Bob", ("Bob",)),
        }
        rows = [
            _row(user_id="alice-id"),
            _row(user_id="bob-id", entity_id="switch.kettle"),
            _row(user_id="alice-id", entity_id="lock.front_door", state="unlocked"),
            _row(user_id="alice-id", entity_id="light.ignored"),
            _row(user_id="alice-id", entity_id="light.excluded"),
        ]
        config = ManualActionConfig(
            include_users=("alice",),
            exclude_entities=("light.excluded",),
        )
        actions = extract_manual_actions(
            rows,
            users=users,
            config=config,
            allowed_domains={"light", "switch", "lock"},
            ignored_entities={"light.ignored"},
            existing_entities={
                "light.living_room",
                "switch.kettle",
                "lock.front_door",
                "light.ignored",
                "light.excluded",
            },
        )
        # Alice's light row passes; bob excluded; lock excluded by config below
        # when not in allowed domains.
        assert [a.entity_id for a in actions] == ["light.living_room", "lock.front_door"]
        config2 = ManualActionConfig(
            include_users=("alice",),
            exclude_users=("alice",),
            include_domains=("switch",),
        )
        actions2 = extract_manual_actions(
            rows,
            users=users,
            config=config2,
            allowed_domains={"switch"},
            existing_entities={"switch.kettle", "light.living_room"},
        )
        assert actions2 == []


class TestAnalyzeManualActions:
    def test_per_user_time_routine(self) -> None:
        actions = [
            _action(day=1, hour=18, minute=2),
            _action(day=2, hour=18, minute=5),
            _action(day=3, hour=18, minute=1),
            # Same entity/state but a different user only twice: below min.
            _action(
                user_id="bob-id",
                user_name="Bob",
                day=1,
                hour=7,
                minute=0,
                state="off",
            ),
            _action(
                user_id="bob-id",
                user_name="Bob",
                day=2,
                hour=7,
                minute=0,
                state="off",
            ),
        ]
        patterns = analyze_manual_actions(
            actions,
            min_occurrences=3,
            lookback_days=7,
            entity_names={"light.living_room": "Living Room Light"},
        )
        assert len(patterns) == 1
        pattern = patterns[0]
        assert pattern["type"] == PATTERN_TYPE_MANUAL_ROUTINE
        assert pattern["entity_ids"] == ["light.living_room"]
        assert pattern["confidence"] >= 0.8
        assert "Alice" in pattern["description"]
        assert "Living Room Light" in pattern["description"]
        assert "18:0" in pattern["description"]
        evidence = pattern["evidence"]
        assert evidence["source"] == "manual_action"
        assert evidence["user_id"] == "alice-id"
        assert evidence["target_state"] == "on"
        assert evidence["occurrences"] == 3
        assert evidence["total_days"] == 7
        assert evidence["_signature"].startswith("manual:alice-id:light.living_room:on:")

    def test_same_routine_different_users_stays_separate(self) -> None:
        actions = []
        for day in range(1, 4):
            actions.append(_action(day=day, user_id="alice-id", user_name="Alice"))
            actions.append(
                _action(
                    day=day,
                    hour=17,
                    minute=30,
                    user_id="bob-id",
                    user_name="Bob",
                )
            )
        patterns = analyze_manual_actions(actions, min_occurrences=3, lookback_days=7)
        assert {p["evidence"]["user_id"] for p in patterns} == {"alice-id", "bob-id"}
        assert len(patterns) == 2

    def test_manual_sequence(self) -> None:
        actions = []
        for day in range(1, 4):
            actions.append(
                _action(
                    entity_id="switch.coffee",
                    state="on",
                    day=day,
                    hour=7,
                    minute=0,
                )
            )
            actions.append(
                _action(
                    entity_id="light.kitchen",
                    state="on",
                    day=day,
                    hour=7,
                    minute=1,
                )
            )
        patterns = analyze_manual_actions(
            actions,
            min_occurrences=3,
            lookback_days=7,
            entity_names={
                "switch.coffee": "Coffee Maker",
                "light.kitchen": "Kitchen Light",
            },
        )
        sequences = [p for p in patterns if p["type"] == PATTERN_TYPE_MANUAL_SEQUENCE]
        assert len(sequences) == 1
        seq = sequences[0]
        assert seq["entity_ids"] == ["switch.coffee", "light.kitchen"]
        evidence = seq["evidence"]
        assert evidence["trigger_entity"] == "switch.coffee"
        assert evidence["trigger_state"] == "on"
        assert evidence["response_entity"] == "light.kitchen"
        assert evidence["response_state"] == "on"
        assert evidence["user_name"] == "Alice"
        assert evidence["occurrences"] == 3
        assert 0 < evidence["avg_delay_seconds"] <= 60

    def test_min_occurrences_counts_distinct_days_not_repeats(self) -> None:
        actions = [
            _action(day=1, hour=18, minute=0, state="on"),
            _action(day=1, hour=18, minute=5, state="off"),
            _action(day=1, hour=18, minute=10, state="on"),
        ]
        assert analyze_manual_actions(actions, min_occurrences=2, lookback_days=7) == []


def test_sanitize_manual_action_updates() -> None:
    cleaned = sanitize_manual_action_updates(
        {
            CONF_MANUAL_ACTION_ENABLED: "false",
            CONF_MANUAL_ACTION_LOOKBACK_DAYS: "99",
            CONF_MANUAL_ACTION_MIN_OCCURRENCES: "1",
            CONF_MANUAL_ACTION_INCLUDE_USERS: "Alice, Bob; alice",
            CONF_MANUAL_ACTION_EXCLUDE_USERS: ["automation", 42],
            CONF_MANUAL_ACTION_INCLUDE_DOMAINS: "Light, INVALID-DOMAIN, switch",
            CONF_MANUAL_ACTION_EXCLUDE_ENTITIES: [
                "lock.front_door",
                "not an entity",
                "LOCK.FRONT_DOOR",
            ],
        }
    )
    assert cleaned[CONF_MANUAL_ACTION_ENABLED] is False
    assert cleaned[CONF_MANUAL_ACTION_LOOKBACK_DAYS] == 31
    assert cleaned[CONF_MANUAL_ACTION_MIN_OCCURRENCES] == 2
    assert cleaned[CONF_MANUAL_ACTION_INCLUDE_USERS] == ["Alice", "Bob"]
    assert cleaned[CONF_MANUAL_ACTION_EXCLUDE_USERS] == ["automation", "42"]
    assert cleaned[CONF_MANUAL_ACTION_INCLUDE_DOMAINS] == ["light", "switch"]
    assert cleaned[CONF_MANUAL_ACTION_EXCLUDE_ENTITIES] == ["lock.front_door"]

    config = manual_action_config_from_options(cleaned)
    assert config.enabled is False
    assert config.lookback_days == 31
    assert config.min_occurrences == 2
    assert config.exclude_entities == ("lock.front_door",)


@pytest.fixture
def pattern_store(hass) -> PatternStore:
    with patch("custom_components.selora_ai.pattern_store.Store") as mock_cls:
        store_inst = MockStore()
        mock_cls.return_value = store_inst
        store = PatternStore(hass)
        store._store = store_inst
        yield store


async def test_analyzer_saves_review_only_suggestion(
    hass: HomeAssistant, pattern_store: PatternStore, monkeypatch
) -> None:
    hass.states.async_set("person.alice", "home", {"user_id": "alice-id", "friendly_name": "Alice"})
    hass.states.async_set("light.living_room", "off", {"friendly_name": "Living Room Light"})
    now = dt_util.utcnow()
    rows = []
    for days_ago in (1, 2, 3):
        when = now - timedelta(days=days_ago)
        rows.append(
            {
                "entity_id": "light.living_room",
                "state": "on",
                "when": when.isoformat(),
                "context_user_id": "alice-id",
                "context_event_type": "call_service",
                "context_domain": "light",
                "context_service": "turn_on",
            }
        )
    # An automation-caused change must never enter the suggestion.
    rows.append(
        {
            "entity_id": "light.living_room",
            "state": "off",
            "when": (now - timedelta(days=1, hours=1)).isoformat(),
            "context_user_id": "alice-id",
            "context_event_type": "automation_triggered",
            "context_entity_id": "automation.bedtime",
        }
    )

    async def fake_read(*_args, **_kwargs):
        return rows

    monkeypatch.setattr("custom_components.selora_ai.manual_actions._read_raw_rows", fake_read)
    options = {
        CONF_MANUAL_ACTION_ENABLED: True,
        CONF_MANUAL_ACTION_MIN_OCCURRENCES: 3,
        CONF_MANUAL_ACTION_LOOKBACK_DAYS: 7,
    }
    analyzer = ManualActionAnalyzer(hass, pattern_store, options)
    patterns = await analyzer.async_scan()
    assert len(patterns) == 1
    assert patterns[0]["type"] == PATTERN_TYPE_MANUAL_ROUTINE
    assert patterns[0]["pattern_id"]

    saved_patterns = await pattern_store.get_patterns(
        status="active", pattern_type=PATTERN_TYPE_MANUAL_ROUTINE
    )
    assert len(saved_patterns) == 1

    generator = SuggestionGenerator(hass, pattern_store)
    suggestions = await generator.generate_from_patterns(patterns, backfill=False)
    assert len(suggestions) == 1
    pending = await pattern_store.get_suggestions(status="pending")
    assert len(pending) == 1
    suggestion = pending[0]
    assert suggestion["status"] == "pending"
    trigger = suggestion["automation_data"]["triggers"][0]
    assert trigger.get("trigger", trigger.get("platform")) == "time"
    assert suggestion["automation_data"]["actions"][0]["action"] == "light.turn_on"
    assert "Alice" in suggestion["description"]
    # Review-only: nothing was written to automations.yaml / created as an
    # automation by the analyzer or generator.
    assert hass.states.get("automation.alice_routine") is None
    assert "Alice" in suggestion["evidence_summary"]

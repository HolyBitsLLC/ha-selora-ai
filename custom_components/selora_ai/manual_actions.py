"""Per-user manual-action behavior analysis.

Reads recent logbook entries (falling back to recorder history when the
logbook integration is not set up) and keeps only state changes attributed to
a real household user through Home Assistant's ``context_user_id``:

* Rows without a user attribution are ignored.
* Automation / script / scene / system-generated service contexts are
  excluded, both by context shape (``context_event_type``,
  ``context_domain``, ``context_entity_id``) and by auth user
  (``system_generated`` + built-in service-user names + user filters).
* Per-user / domain / entity filters, lookback window, and minimum
  occurrences are configurable in entry options and the Settings panel.

Detected routines become ``manual_routine`` / ``manual_sequence`` patterns in
``PatternStore``. ``SuggestionGenerator`` turns them into ordinary pending
suggestions, so nothing is automated until the user accepts a suggestion
through the existing review/approval flow.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import logging
import re
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import (
    CONF_MANUAL_ACTION_ENABLED,
    CONF_MANUAL_ACTION_EXCLUDE_DOMAINS,
    CONF_MANUAL_ACTION_EXCLUDE_ENTITIES,
    CONF_MANUAL_ACTION_EXCLUDE_USERS,
    CONF_MANUAL_ACTION_INCLUDE_DOMAINS,
    CONF_MANUAL_ACTION_INCLUDE_USERS,
    CONF_MANUAL_ACTION_LOOKBACK_DAYS,
    CONF_MANUAL_ACTION_MIN_OCCURRENCES,
    DEFAULT_MANUAL_ACTION_ENABLED,
    DEFAULT_MANUAL_ACTION_LOOKBACK_DAYS,
    DEFAULT_MANUAL_ACTION_MIN_OCCURRENCES,
    DEFAULT_RECORDER_QUERY_BATCH_SIZE,
    MANUAL_ACTION_DEFAULT_DOMAINS,
    MANUAL_ACTION_LIST_OPTION_MAX_ITEMS,
    MANUAL_ACTION_MAX_ACTIONS,
    MANUAL_ACTION_SERVICE_USER_NAMES,
    MANUAL_ACTION_WINDOW_MINUTES,
    MAX_MANUAL_ACTION_LOOKBACK_DAYS,
    MAX_MANUAL_ACTION_OCCURRENCES,
    MIN_MANUAL_ACTION_LOOKBACK_DAYS,
    MIN_MANUAL_ACTION_OCCURRENCES,
    PATTERN_TYPE_MANUAL_ROUTINE,
    PATTERN_TYPE_MANUAL_SEQUENCE,
)
from .entity_filter import resolve_ignored_entity_ids

if TYPE_CHECKING:
    from .pattern_store import PatternStore
    from .types import PatternDict

_LOGGER = logging.getLogger(__name__)

MANUAL_ACTION_OPTION_KEYS: tuple[str, ...] = (
    CONF_MANUAL_ACTION_ENABLED,
    CONF_MANUAL_ACTION_LOOKBACK_DAYS,
    CONF_MANUAL_ACTION_MIN_OCCURRENCES,
    CONF_MANUAL_ACTION_INCLUDE_USERS,
    CONF_MANUAL_ACTION_EXCLUDE_USERS,
    CONF_MANUAL_ACTION_INCLUDE_DOMAINS,
    CONF_MANUAL_ACTION_EXCLUDE_DOMAINS,
    CONF_MANUAL_ACTION_EXCLUDE_ENTITIES,
)

_SKIP_STATES = frozenset({"", "unknown", "unavailable"})
_NON_MANUAL_CONTEXT_DOMAINS = frozenset(
    {
        "automation",
        "script",
        "scene",
        "system_log",
        "homeassistant",
        "selora_ai",
    }
)
_DOMAIN_RE = re.compile(r"^[a-z0-9_]+$")
_ENTITY_RE = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")
_TIME_SLOT_MINUTES = 30


@dataclass(frozen=True)
class ManualActionConfig:
    """Normalized manual-action analysis options."""

    enabled: bool = DEFAULT_MANUAL_ACTION_ENABLED
    lookback_days: int = DEFAULT_MANUAL_ACTION_LOOKBACK_DAYS
    min_occurrences: int = DEFAULT_MANUAL_ACTION_MIN_OCCURRENCES
    include_users: tuple[str, ...] = ()
    exclude_users: tuple[str, ...] = ()
    include_domains: tuple[str, ...] = ()
    exclude_domains: tuple[str, ...] = ()
    exclude_entities: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            CONF_MANUAL_ACTION_ENABLED: self.enabled,
            CONF_MANUAL_ACTION_LOOKBACK_DAYS: self.lookback_days,
            CONF_MANUAL_ACTION_MIN_OCCURRENCES: self.min_occurrences,
            CONF_MANUAL_ACTION_INCLUDE_USERS: list(self.include_users),
            CONF_MANUAL_ACTION_EXCLUDE_USERS: list(self.exclude_users),
            CONF_MANUAL_ACTION_INCLUDE_DOMAINS: list(self.include_domains),
            CONF_MANUAL_ACTION_EXCLUDE_DOMAINS: list(self.exclude_domains),
            CONF_MANUAL_ACTION_EXCLUDE_ENTITIES: list(self.exclude_entities),
        }


@dataclass(frozen=True)
class ManualUser:
    """Attribution info for one Home Assistant user id."""

    user_id: str
    display_name: str
    match_names: tuple[str, ...] = ()
    system_generated: bool = False


@dataclass(frozen=True)
class ManualAction:
    """One user-attributed state change."""

    user_id: str
    user_name: str
    entity_id: str
    state: str
    when: datetime


def _clean_text(value: Any, limit: int = 60) -> str:
    text = " ".join(str(value or "").split())
    return text[:limit]


def _coerce_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off", ""}:
            return False
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return bool(value)
    return default


def _coerce_int(value: Any, default: int, low: int, high: int) -> int:
    if isinstance(value, bool) or value is None or value == "":
        return default
    try:
        parsed = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return default
    return max(low, min(high, parsed))


def _coerce_list(value: Any, *, kind: str) -> list[str]:
    """Normalize a list/string filter option, dropping unsafe entries."""
    if value is None:
        return []
    if isinstance(value, str):
        raw_items = re.split(r"[,;\n]+", value)
    elif isinstance(value, (list, tuple, set)):
        raw_items = list(value)
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        text = _clean_text(item, 100)
        if not text:
            continue
        if kind == "domain":
            text = text.lower()
            if not _DOMAIN_RE.match(text):
                continue
        elif kind == "entity":
            text = text.lower()
            if not _ENTITY_RE.match(text):
                continue
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(text)
        if len(out) >= MANUAL_ACTION_LIST_OPTION_MAX_ITEMS:
            break
    return out


def manual_action_config_from_options(options: Mapping[str, Any] | None) -> ManualActionConfig:
    """Build a normalized config from config-entry options."""
    opts = options or {}
    return ManualActionConfig(
        enabled=_coerce_bool(
            opts.get(CONF_MANUAL_ACTION_ENABLED), DEFAULT_MANUAL_ACTION_ENABLED
        ),
        lookback_days=_coerce_int(
            opts.get(CONF_MANUAL_ACTION_LOOKBACK_DAYS),
            DEFAULT_MANUAL_ACTION_LOOKBACK_DAYS,
            MIN_MANUAL_ACTION_LOOKBACK_DAYS,
            MAX_MANUAL_ACTION_LOOKBACK_DAYS,
        ),
        min_occurrences=_coerce_int(
            opts.get(CONF_MANUAL_ACTION_MIN_OCCURRENCES),
            DEFAULT_MANUAL_ACTION_MIN_OCCURRENCES,
            MIN_MANUAL_ACTION_OCCURRENCES,
            MAX_MANUAL_ACTION_OCCURRENCES,
        ),
        include_users=tuple(
            _coerce_list(opts.get(CONF_MANUAL_ACTION_INCLUDE_USERS), kind="user")
        ),
        exclude_users=tuple(
            _coerce_list(opts.get(CONF_MANUAL_ACTION_EXCLUDE_USERS), kind="user")
        ),
        include_domains=tuple(
            _coerce_list(opts.get(CONF_MANUAL_ACTION_INCLUDE_DOMAINS), kind="domain")
        ),
        exclude_domains=tuple(
            _coerce_list(opts.get(CONF_MANUAL_ACTION_EXCLUDE_DOMAINS), kind="domain")
        ),
        exclude_entities=tuple(
            _coerce_list(opts.get(CONF_MANUAL_ACTION_EXCLUDE_ENTITIES), kind="entity")
        ),
    )


def sanitize_manual_action_updates(updates: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize only the manual-action keys present in *updates*."""
    out: dict[str, Any] = {}
    if CONF_MANUAL_ACTION_ENABLED in updates:
        out[CONF_MANUAL_ACTION_ENABLED] = _coerce_bool(
            updates[CONF_MANUAL_ACTION_ENABLED], DEFAULT_MANUAL_ACTION_ENABLED
        )
    if CONF_MANUAL_ACTION_LOOKBACK_DAYS in updates:
        out[CONF_MANUAL_ACTION_LOOKBACK_DAYS] = _coerce_int(
            updates[CONF_MANUAL_ACTION_LOOKBACK_DAYS],
            DEFAULT_MANUAL_ACTION_LOOKBACK_DAYS,
            MIN_MANUAL_ACTION_LOOKBACK_DAYS,
            MAX_MANUAL_ACTION_LOOKBACK_DAYS,
        )
    if CONF_MANUAL_ACTION_MIN_OCCURRENCES in updates:
        out[CONF_MANUAL_ACTION_MIN_OCCURRENCES] = _coerce_int(
            updates[CONF_MANUAL_ACTION_MIN_OCCURRENCES],
            DEFAULT_MANUAL_ACTION_MIN_OCCURRENCES,
            MIN_MANUAL_ACTION_OCCURRENCES,
            MAX_MANUAL_ACTION_OCCURRENCES,
        )
    for key, kind in (
        (CONF_MANUAL_ACTION_INCLUDE_USERS, "user"),
        (CONF_MANUAL_ACTION_EXCLUDE_USERS, "user"),
        (CONF_MANUAL_ACTION_INCLUDE_DOMAINS, "domain"),
        (CONF_MANUAL_ACTION_EXCLUDE_DOMAINS, "domain"),
        (CONF_MANUAL_ACTION_EXCLUDE_ENTITIES, "entity"),
    ):
        if key in updates:
            out[key] = _coerce_list(updates[key], kind=kind)
    return out


def allowed_manual_domains(config: ManualActionConfig) -> set[str]:
    """Domains eligible for manual-action mining under *config*."""
    if config.include_domains:
        domains = set(config.include_domains)
    else:
        domains = set(MANUAL_ACTION_DEFAULT_DOMAINS)
    domains -= set(config.exclude_domains)
    return {d for d in domains if d not in _NON_MANUAL_CONTEXT_DOMAINS}


def _user_matches(terms: Iterable[str], info: ManualUser) -> bool:
    wanted = {t.casefold() for t in terms if str(t).strip()}
    if not wanted:
        return False
    candidates = {info.user_id.casefold(), info.display_name.casefold()}
    candidates.update(name.casefold() for name in info.match_names if name)
    return bool(wanted & candidates)


def _user_is_excluded(info: ManualUser, config: ManualActionConfig) -> bool:
    names = {info.display_name.casefold(), *(n.casefold() for n in info.match_names if n)}
    if info.system_generated:
        return True
    if names & {name.casefold() for name in MANUAL_ACTION_SERVICE_USER_NAMES}:
        return True
    if config.exclude_users and _user_matches(config.exclude_users, info):
        return True
    if config.include_users and not _user_matches(config.include_users, info):
        return True
    return False


def _parse_when(value: Any) -> datetime | None:
    if value is None:
        return None
    parsed: datetime | None = None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            parsed = dt_util.utc_from_timestamp(float(value))
        except (OverflowError, OSError, ValueError):
            return None
    elif isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        parsed = dt_util.parse_datetime(value)
        if parsed is None:
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return dt_util.as_local(parsed)


def _is_manual_context(row: Mapping[str, Any]) -> bool:
    """Reject automation/script/scene/service contexts in a logbook row."""
    event_type = str(row.get("context_event_type") or "").strip().lower()
    if event_type and event_type != "call_service":
        return False
    ctx_domain = str(row.get("context_domain") or "").strip().lower()
    if ctx_domain in _NON_MANUAL_CONTEXT_DOMAINS:
        return False
    # A context entity/state means the change was caused by another entity's
    # state or an automation/script row, not a direct user service call.
    if row.get("context_entity_id") or row.get("context_state") is not None:
        return False
    return True


def extract_manual_actions(
    rows: Iterable[Mapping[str, Any]],
    *,
    users: Mapping[str, ManualUser],
    config: ManualActionConfig,
    allowed_domains: Iterable[str] | None = None,
    ignored_entities: Iterable[str] = (),
    existing_entities: Iterable[str] | None = None,
) -> list[ManualAction]:
    """Turn raw logbook/recorder rows into user-attributed manual actions."""
    domains = set(allowed_domains) if allowed_domains is not None else allowed_manual_domains(config)
    ignored = set(ignored_entities)
    exclude_entities = set(config.exclude_entities)
    existing = set(existing_entities) if existing_entities is not None else None
    actions: list[ManualAction] = []
    for row in rows:
        if row.get("domain") and not row.get("entity_id"):
            continue
        entity_id = str(row.get("entity_id") or "").strip().lower()
        if not entity_id or "." not in entity_id:
            continue
        state = row.get("state")
        if state is None:
            continue
        state_text = str(state).strip()
        if state_text in _SKIP_STATES:
            continue
        domain = entity_id.split(".", 1)[0]
        if domain not in domains:
            continue
        if entity_id in ignored or entity_id in exclude_entities:
            continue
        if existing is not None and entity_id not in existing:
            continue
        user_id = str(row.get("context_user_id") or "").strip()
        if not user_id:
            continue
        info = users.get(user_id) or ManualUser(
            user_id=user_id,
            display_name=f"User {user_id[:8]}",
            match_names=(user_id,),
        )
        if _user_is_excluded(info, config):
            continue
        if not _is_manual_context(row):
            continue
        when = _parse_when(row.get("when"))
        if when is None:
            continue
        actions.append(
            ManualAction(
                user_id=user_id,
                user_name=info.display_name,
                entity_id=entity_id,
                state=state_text,
                when=when,
            )
        )
    return actions


def _entity_display_name(entity_id: str, entity_names: Mapping[str, str] | None) -> str:
    if entity_names and entity_names.get(entity_id):
        return _clean_text(entity_names[entity_id])
    return entity_id.split(".", 1)[-1].replace("_", " ").title()


def _time_slot(when: datetime) -> int:
    return (when.hour * 60 + when.minute) // _TIME_SLOT_MINUTES


def _median_time(times: list[datetime]) -> str:
    minutes = sorted(t.hour * 60 + t.minute for t in times)
    median = minutes[len(minutes) // 2]
    return f"{median // 60:02d}:{median % 60:02d}"


def _routine_confidence(distinct_days: int, window_days: int) -> float:
    consistency = min(distinct_days / max(window_days, 1), 1.0)
    return round(min(0.95, 0.60 + 0.07 * distinct_days + 0.15 * consistency), 2)


def _sequence_confidence(distinct_days: int, window_days: int) -> float:
    consistency = min(distinct_days / max(window_days, 1), 1.0)
    return round(min(0.95, 0.58 + 0.07 * distinct_days + 0.15 * consistency), 2)


def _routine_description(
    entity_name: str, state: str, time_slot: str, user_name: str
) -> str:
    if state in {"on", "off", "open", "closed", "locked", "unlocked"}:
        action = f"turned {state}"
    else:
        action = f"set to {state}"
    return f"{entity_name} is usually {action} around {time_slot} by {user_name}"


def analyze_manual_actions(
    actions: Iterable[ManualAction],
    *,
    min_occurrences: int = DEFAULT_MANUAL_ACTION_MIN_OCCURRENCES,
    lookback_days: int = DEFAULT_MANUAL_ACTION_LOOKBACK_DAYS,
    entity_names: Mapping[str, str] | None = None,
    window_minutes: int = MANUAL_ACTION_WINDOW_MINUTES,
) -> list[PatternDict]:
    """Analyze user actions into manual-routine and manual-sequence patterns."""
    action_list = sorted(actions, key=lambda a: a.when)
    if not action_list:
        return []
    window_days = max(int(lookback_days), 1)
    min_days = max(int(min_occurrences), 1)
    patterns: list[PatternDict] = []

    # ── Time-of-day routines per (user, entity, state, 30-min slot) ──
    routine_buckets: dict[tuple[str, str, str, int], list[ManualAction]] = defaultdict(list)
    for action in action_list:
        key = (
            action.user_id,
            action.entity_id,
            action.state,
            _time_slot(action.when),
        )
        routine_buckets[key].append(action)

    for (user_id, entity_id, state, slot), bucket in routine_buckets.items():
        distinct_days = len({a.when.date() for a in bucket})
        if distinct_days < min_days:
            continue
        first = bucket[0]
        user_name = _clean_text(first.user_name)
        entity_name = _entity_display_name(entity_id, entity_names)
        time_slot = _median_time([a.when for a in bucket])
        signature = f"manual:{user_id}:{entity_id}:{state}:{slot}"
        patterns.append(
            {
                "pattern_id": None,
                "type": PATTERN_TYPE_MANUAL_ROUTINE,
                "entity_ids": [entity_id],
                "description": _routine_description(
                    entity_name, state, time_slot, user_name
                ),
                "evidence": {
                    "_signature": signature,
                    "source": "manual_action",
                    "user_id": user_id,
                    "user_name": user_name,
                    "time_slot": time_slot,
                    "time_slot_key": slot,
                    "target_state": state,
                    "action_count": len(bucket),
                    "occurrences": distinct_days,
                    "total_days": window_days,
                    "timestamps": [
                        a.when.isoformat() for a in bucket[-5:]
                    ],
                },
                "confidence": _routine_confidence(distinct_days, window_days),
            }
        )

    # ── Same-user action sequences within a short window ─────────────
    sequence_episodes: dict[
        tuple[str, str, str, str, str], list[tuple[ManualAction, ManualAction, float]]
    ] = defaultdict(list)
    by_user: dict[str, list[ManualAction]] = defaultdict(list)
    for action in action_list:
        by_user[action.user_id].append(action)
    window_secs = max(1, int(window_minutes)) * 60
    for user_actions in by_user.values():
        for index, trigger in enumerate(user_actions):
            for next_index in range(index + 1, len(user_actions)):
                response = user_actions[next_index]
                delta = (response.when - trigger.when).total_seconds()
                if delta > window_secs:
                    break
                if delta <= 0:
                    continue
                if response.entity_id == trigger.entity_id:
                    continue
                if response.when.date() != trigger.when.date():
                    continue
                key = (
                    trigger.user_id,
                    trigger.entity_id,
                    trigger.state,
                    response.entity_id,
                    response.state,
                )
                episodes = sequence_episodes[key]
                episodes.append((trigger, response, delta))
                if len(episodes) > 200:
                    del episodes[: len(episodes) - 200]

    for (user_id, trigger_entity, trigger_state, response_entity, response_state), episodes in (
        sequence_episodes.items()
    ):
        distinct_days = len({trigger.when.date() for trigger, _, _ in episodes})
        if distinct_days < min_days:
            continue
        avg_delay = sum(delay for _, _, delay in episodes) / len(episodes)
        first_trigger = episodes[0][0]
        user_name = _clean_text(first_trigger.user_name)
        trigger_name = _entity_display_name(trigger_entity, entity_names)
        response_name = _entity_display_name(response_entity, entity_names)
        signature = (
            f"manual_seq:{user_id}:{trigger_entity}:{trigger_state}"
            f"->{response_entity}:{response_state}"
        )
        patterns.append(
            {
                "pattern_id": None,
                "type": PATTERN_TYPE_MANUAL_SEQUENCE,
                "entity_ids": [trigger_entity, response_entity],
                "description": (
                    f"When {user_name} sets {trigger_name} {trigger_state}, "
                    f"{response_name} is usually set {response_state} within "
                    f"{int(avg_delay)}s"
                ),
                "evidence": {
                    "_signature": signature,
                    "source": "manual_action",
                    "user_id": user_id,
                    "user_name": user_name,
                    "trigger_entity": trigger_entity,
                    "trigger_state": trigger_state,
                    "response_entity": response_entity,
                    "response_state": response_state,
                    "avg_delay_seconds": round(avg_delay, 1),
                    "occurrences": distinct_days,
                    "total_days": window_days,
                    "window_minutes": max(1, int(window_minutes)),
                    "timestamps": [
                        trigger.when.isoformat() for trigger, _, _ in episodes[-5:]
                    ],
                },
                "confidence": _sequence_confidence(distinct_days, window_days),
            }
        )

    patterns.sort(key=lambda p: (-float(p.get("confidence", 0.0)), p.get("description", "")))
    return patterns


# ── Data collection ──────────────────────────────────────────────────


def _safe_user_directory(
    people: Mapping[str, str],
    auth_users: Iterable[Any] | None = None,
) -> dict[str, ManualUser]:
    """Build user attribution info from person states and auth users."""
    directory: dict[str, ManualUser] = {}
    for user_id, person_name in people.items():
        display = _clean_text(person_name) or f"User {user_id[:8]}"
        directory[user_id] = ManualUser(
            user_id=user_id,
            display_name=display,
            match_names=(display, user_id),
        )
    for user in auth_users or ():
        user_id = str(getattr(user, "id", "") or "").strip()
        if not user_id:
            continue
        auth_name = _clean_text(getattr(user, "name", "") or "", 60)
        existing = directory.get(user_id)
        display = existing.display_name if existing else (auth_name or f"User {user_id[:8]}")
        names = [display, auth_name, user_id]
        if existing is not None:
            names.extend(existing.match_names)
        directory[user_id] = ManualUser(
            user_id=user_id,
            display_name=display,
            match_names=tuple(dict.fromkeys(n for n in names if n)),
            system_generated=bool(getattr(user, "system_generated", False)),
        )
    return directory


async def async_user_directory(hass: HomeAssistant) -> dict[str, ManualUser]:
    """Collect person names and auth users (excluding service users later)."""
    people: dict[str, str] = {}
    for state in hass.states.async_all("person"):
        user_id = state.attributes.get("user_id")
        if user_id:
            name = state.attributes.get("friendly_name") or state.object_id
            people[str(user_id)] = _clean_text(name)
    auth_users: list[Any] = []
    auth = getattr(hass, "auth", None)
    if auth is not None and hasattr(auth, "async_get_users"):
        try:
            users = auth.async_get_users()
            if hasattr(users, "__await__"):
                users = await users
            auth_users = list(users)
        except Exception:  # noqa: BLE001 — auth lookup is best-effort
            _LOGGER.debug("Could not read auth users for manual-action analysis", exc_info=True)
    return _safe_user_directory(people, auth_users)


async def _read_logbook_rows(
    hass: HomeAssistant,
    entity_ids: list[str],
    start: datetime,
    end: datetime,
    max_rows: int,
) -> list[dict[str, Any]]:
    """Read raw logbook entries per day so memory stays bounded."""
    from homeassistant.components.logbook.helpers import (  # noqa: PLC0415
        async_determine_event_types,
        async_filter_entities,
    )
    from homeassistant.components.logbook.processor import EventProcessor  # noqa: PLC0415
    from homeassistant.components.recorder import get_instance  # noqa: PLC0415

    kept = async_filter_entities(hass, entity_ids)
    if not kept:
        return []
    event_types = async_determine_event_types(hass, kept, None)
    instance = get_instance(hass)
    rows: list[dict[str, Any]] = []
    cursor = start
    while cursor < end and len(rows) < max_rows:
        window_end = min(end, cursor + timedelta(days=1))
        processor = EventProcessor(
            hass,
            event_types,
            kept,
            None,
            None,
            timestamp=True,
            include_entity_name=True,
        )
        batch = await instance.async_add_executor_job(
            processor.get_events, cursor, window_end
        )
        rows.extend(batch)
        cursor = window_end
    return rows[:max_rows]


async def _read_recorder_rows(
    hass: HomeAssistant,
    entity_ids: list[str],
    start: datetime,
    end: datetime,
    max_rows: int,
) -> list[dict[str, Any]]:
    """Fallback when logbook isn't set up: read recorder states with context."""
    from homeassistant.components.recorder import get_instance  # noqa: PLC0415
    from homeassistant.components.recorder.history import (  # noqa: PLC0415
        get_significant_states,
    )

    instance = get_instance(hass)
    rows: list[dict[str, Any]] = []
    for offset in range(0, len(entity_ids), DEFAULT_RECORDER_QUERY_BATCH_SIZE):
        if len(rows) >= max_rows:
            break
        batch = entity_ids[offset : offset + DEFAULT_RECORDER_QUERY_BATCH_SIZE]
        states = await instance.async_add_executor_job(
            get_significant_states, hass, start, end, batch
        )
        for entity_id, entity_states in states.items():
            previous: str | None = None
            for state in entity_states:
                current = str(getattr(state, "state", ""))
                if previous is not None and current != previous:
                    context = getattr(state, "context", None)
                    user_id = getattr(context, "user_id", None)
                    parent_id = getattr(context, "parent_id", None)
                    last_changed = getattr(state, "last_changed", None)
                    if user_id and not parent_id and last_changed is not None:
                        rows.append(
                            {
                                "entity_id": entity_id,
                                "state": current,
                                "when": last_changed.timestamp(),
                                "context_user_id": user_id,
                            }
                        )
                        if len(rows) >= max_rows:
                            return rows
                previous = current
    return rows


async def _read_raw_rows(
    hass: HomeAssistant,
    entity_ids: list[str],
    start: datetime,
    end: datetime,
    max_rows: int,
) -> list[dict[str, Any]]:
    """Prefer logbook (cause-augmented rows), fall back to recorder history."""
    if hass.data.get("logbook") is not None:
        return await _read_logbook_rows(hass, entity_ids, start, end, max_rows)
    return await _read_recorder_rows(hass, entity_ids, start, end, max_rows)


class ManualActionAnalyzer:
    """Scans user-attributed logbook/recorder actions into pattern suggestions."""

    def __init__(
        self,
        hass: HomeAssistant,
        pattern_store: PatternStore,
        options: Mapping[str, Any] | None = None,
    ) -> None:
        self._hass = hass
        self._store = pattern_store
        self._config = manual_action_config_from_options(options)
        self.last_scan_at: datetime | None = None
        self.last_action_count: int = 0
        self.last_pattern_count: int = 0

    @property
    def config(self) -> ManualActionConfig:
        return self._config

    def set_options(self, options: Mapping[str, Any]) -> None:
        """Apply updated filter/lookback options for the next scan."""
        self._config = manual_action_config_from_options(options)

    def _candidate_entities(
        self, domains: set[str], ignored: set[str]
    ) -> tuple[list[str], dict[str, str]]:
        config = self._config
        exclude_entities = set(config.exclude_entities)
        entity_ids: list[str] = []
        names: dict[str, str] = {}
        for state in self._hass.states.async_all():
            entity_id = state.entity_id
            if "." not in entity_id:
                continue
            if entity_id.split(".", 1)[0] not in domains:
                continue
            if entity_id in ignored or entity_id in exclude_entities:
                continue
            entity_ids.append(entity_id)
            friendly = state.attributes.get("friendly_name")
            if friendly:
                names[entity_id] = _clean_text(friendly)
        return sorted(entity_ids), names

    async def async_scan(self) -> list[PatternDict]:
        """Read recent manual actions and save newly observed patterns."""
        config = self._config
        self.last_scan_at = dt_util.utcnow()
        self.last_action_count = 0
        self.last_pattern_count = 0
        if not config.enabled:
            return []
        domains = allowed_manual_domains(config)
        if not domains:
            return []
        ignored = resolve_ignored_entity_ids(self._hass)
        entity_ids, entity_names = self._candidate_entities(domains, ignored)
        if not entity_ids:
            return []
        start = dt_util.utcnow() - timedelta(days=config.lookback_days)
        end = dt_util.utcnow()
        max_rows = MANUAL_ACTION_MAX_ACTIONS * 2
        try:
            rows = await _read_raw_rows(
                self._hass, entity_ids, start, end, max_rows
            )
        except Exception:  # noqa: BLE001 — recorder/logbook optional at runtime
            _LOGGER.debug("Manual-action history read failed", exc_info=True)
            return []
        users = await async_user_directory(self._hass)
        actions = extract_manual_actions(
            rows,
            users=users,
            config=config,
            allowed_domains=domains,
            ignored_entities=ignored,
            existing_entities=entity_ids,
        )
        # Logbook day windows can include a row on a boundary twice.
        unique: dict[tuple[str, str, str, str], ManualAction] = {}
        for action in actions:
            key = (
                action.user_id,
                action.entity_id,
                action.state,
                action.when.isoformat(),
            )
            unique.setdefault(key, action)
        action_list = sorted(unique.values(), key=lambda a: a.when)
        if len(action_list) > MANUAL_ACTION_MAX_ACTIONS:
            action_list = action_list[-MANUAL_ACTION_MAX_ACTIONS:]
        self.last_action_count = len(action_list)
        if len(action_list) < config.min_occurrences:
            return []
        patterns = analyze_manual_actions(
            action_list,
            min_occurrences=config.min_occurrences,
            lookback_days=config.lookback_days,
            entity_names=entity_names,
        )
        saved: list[PatternDict] = []
        for pattern in patterns:
            entity_list = list(pattern.get("entity_ids") or [])
            signature = str(pattern.get("evidence", {}).get("_signature", ""))
            existing = await self._store.find_pattern_by_signature(
                pattern["type"], entity_list, signature
            )
            if existing is not None and existing.get("status") not in ("active", "rejected"):
                continue
            pattern["pattern_id"] = existing.get("pattern_id") if existing else None
            pattern_id = await self._store.save_pattern(pattern)
            pattern["pattern_id"] = pattern_id
            if (
                existing is None
                or existing.get("status") == "rejected"
                or not await self._store.has_suggestion_for_pattern(pattern_id)
            ):
                saved.append(pattern)
        self.last_pattern_count = len(saved)
        if saved:
            _LOGGER.info(
                "Manual-action analysis saved %d pattern(s) from %d action(s)",
                len(saved),
                len(action_list),
            )
        return saved


def _round_utc(value: datetime) -> datetime:
    """Normalize a datetime for comparison/debug (kept for tests)."""
    return value.astimezone(UTC).replace(microsecond=0)


async def async_manual_action_cycle(
    analyzer: ManualActionAnalyzer,
    *,
    on_patterns: Any,
) -> list[PatternDict]:
    """Run one scan and feed newly saved patterns into the suggestion pipeline."""
    patterns = await analyzer.async_scan()
    if patterns and on_patterns is not None:
        await on_patterns(patterns)
    return patterns

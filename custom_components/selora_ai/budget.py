"""LLM budget governor — configurable daily/monthly spend and token limits.

The governor sits in front of every cloud LLM request in ``LLMClient`` and
checks the persistent ``UsageStore`` rollups (plus events flushed during the
current process) against user-configured limits:

* **Daily / monthly USD limits** use the same estimated pricing as the usage
  sensors (including ``llm_pricing_overrides``).
* **Daily / monthly token limits** count input + output tokens. They are the
  reliable cap for providers without a USD price (e.g. Selora Cloud credits).
* **Hard limits** block all non-exempt cloud requests until the period rolls
  over. Local providers (Ollama / Selora AI Local) are exempt by default so an
  offline model keeps working regardless of cloud spend.
* **Soft limits** allow interactive chat but put background work (scheduled
  analysis, suggestions, title/next-prompt calls, health checks) on an
  exponential pacing backoff, while surfacing a warning state.

State is exposed as a snapshot (websocket + Home Assistant sensors) and
announced on ``SIGNAL_BUDGET_STATE`` / ``EVENT_LLM_BUDGET_STATUS``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
import inspect
import logging
import math
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util

from .const import (
    BUDGET_MAX_SOFT_BACKOFF_SECONDS,
    BUDGET_MODE_HARD,
    BUDGET_MODE_SOFT,
    BUDGET_MODES,
    BUDGET_NOTIFICATION_ID,
    BUDGET_STATUS_DISABLED,
    BUDGET_STATUS_HARD_LIMIT,
    BUDGET_STATUS_OK,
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
    DEFAULT_BUDGET_DAILY_MODE,
    DEFAULT_BUDGET_DAILY_TOKENS,
    DEFAULT_BUDGET_DAILY_USD,
    DEFAULT_BUDGET_ENABLED,
    DEFAULT_BUDGET_EXEMPT_LOCAL,
    DEFAULT_BUDGET_MONTHLY_MODE,
    DEFAULT_BUDGET_MONTHLY_TOKENS,
    DEFAULT_BUDGET_MONTHLY_USD,
    DEFAULT_BUDGET_SOFT_PACING_SECONDS,
    DOMAIN,
    EVENT_LLM_BUDGET_STATUS,
    LLM_PROVIDER_OLLAMA,
    LLM_PROVIDER_SELORA_LOCAL,
    MAX_BUDGET_SOFT_PACING_SECONDS,
    MIN_BUDGET_SOFT_PACING_SECONDS,
    SIGNAL_BUDGET_STATE,
)

if TYPE_CHECKING:
    from .usage_store import UsageStore

_LOGGER = logging.getLogger(__name__)

# Providers that run locally and spend no cloud budget.
LOCAL_LLM_PROVIDERS: frozenset[str] = frozenset(
    {LLM_PROVIDER_OLLAMA, LLM_PROVIDER_SELORA_LOCAL}
)

# Request kinds that are user-facing and therefore not paced by a soft limit.
# Everything else (scheduled suggestions, titles, next-prompt, "raw" helper
# calls) is treated as background work and backed off.
INTERACTIVE_LLM_KINDS: frozenset[str] = frozenset({"chat", "command", "chat_tool_round"})

BUDGET_OPTION_KEYS: tuple[str, ...] = (
    CONF_BUDGET_ENABLED,
    CONF_BUDGET_DAILY_USD,
    CONF_BUDGET_MONTHLY_USD,
    CONF_BUDGET_DAILY_TOKENS,
    CONF_BUDGET_MONTHLY_TOKENS,
    CONF_BUDGET_DAILY_MODE,
    CONF_BUDGET_MONTHLY_MODE,
    CONF_BUDGET_EXEMPT_LOCAL,
    CONF_BUDGET_SOFT_PACING_SECONDS,
)

_DAY_KEY_FORMAT = "%Y-%m-%d"
_MONTH_KEY_FORMAT = "%Y-%m"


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


def _coerce_money(value: Any, default: float) -> float:
    if isinstance(value, bool) or value is None or value == "":
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(parsed) or parsed < 0:
        return default
    return round(parsed, 6)


def _coerce_tokens(value: Any, default: int) -> int:
    if isinstance(value, bool) or value is None or value == "":
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(parsed) or parsed < 0:
        return default
    return int(parsed)


def _coerce_pacing(value: Any, default: int) -> int:
    if isinstance(value, bool) or value is None or value == "":
        return default
    try:
        parsed = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return default
    return max(MIN_BUDGET_SOFT_PACING_SECONDS, min(MAX_BUDGET_SOFT_PACING_SECONDS, parsed))


def _coerce_mode(value: Any, default: str) -> str:
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in BUDGET_MODES:
            return lowered
    return default


@dataclass(frozen=True)
class BudgetConfig:
    """Normalized budget options."""

    enabled: bool = DEFAULT_BUDGET_ENABLED
    daily_usd: float = DEFAULT_BUDGET_DAILY_USD
    monthly_usd: float = DEFAULT_BUDGET_MONTHLY_USD
    daily_tokens: int = DEFAULT_BUDGET_DAILY_TOKENS
    monthly_tokens: int = DEFAULT_BUDGET_MONTHLY_TOKENS
    daily_mode: str = DEFAULT_BUDGET_DAILY_MODE
    monthly_mode: str = DEFAULT_BUDGET_MONTHLY_MODE
    exempt_local: bool = DEFAULT_BUDGET_EXEMPT_LOCAL
    soft_pacing_seconds: int = DEFAULT_BUDGET_SOFT_PACING_SECONDS

    @property
    def has_limits(self) -> bool:
        return bool(
            self.daily_usd > 0
            or self.monthly_usd > 0
            or self.daily_tokens > 0
            or self.monthly_tokens > 0
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            CONF_BUDGET_ENABLED: self.enabled,
            CONF_BUDGET_DAILY_USD: self.daily_usd,
            CONF_BUDGET_MONTHLY_USD: self.monthly_usd,
            CONF_BUDGET_DAILY_TOKENS: self.daily_tokens,
            CONF_BUDGET_MONTHLY_TOKENS: self.monthly_tokens,
            CONF_BUDGET_DAILY_MODE: self.daily_mode,
            CONF_BUDGET_MONTHLY_MODE: self.monthly_mode,
            CONF_BUDGET_EXEMPT_LOCAL: self.exempt_local,
            CONF_BUDGET_SOFT_PACING_SECONDS: self.soft_pacing_seconds,
        }


def budget_config_from_options(options: Mapping[str, Any] | None) -> BudgetConfig:
    """Build a normalized config from a config-entry options mapping."""
    opts = options or {}
    return BudgetConfig(
        enabled=_coerce_bool(opts.get(CONF_BUDGET_ENABLED), DEFAULT_BUDGET_ENABLED),
        daily_usd=_coerce_money(opts.get(CONF_BUDGET_DAILY_USD), DEFAULT_BUDGET_DAILY_USD),
        monthly_usd=_coerce_money(
            opts.get(CONF_BUDGET_MONTHLY_USD), DEFAULT_BUDGET_MONTHLY_USD
        ),
        daily_tokens=_coerce_tokens(
            opts.get(CONF_BUDGET_DAILY_TOKENS), DEFAULT_BUDGET_DAILY_TOKENS
        ),
        monthly_tokens=_coerce_tokens(
            opts.get(CONF_BUDGET_MONTHLY_TOKENS), DEFAULT_BUDGET_MONTHLY_TOKENS
        ),
        daily_mode=_coerce_mode(opts.get(CONF_BUDGET_DAILY_MODE), DEFAULT_BUDGET_DAILY_MODE),
        monthly_mode=_coerce_mode(
            opts.get(CONF_BUDGET_MONTHLY_MODE), DEFAULT_BUDGET_MONTHLY_MODE
        ),
        exempt_local=_coerce_bool(
            opts.get(CONF_BUDGET_EXEMPT_LOCAL), DEFAULT_BUDGET_EXEMPT_LOCAL
        ),
        soft_pacing_seconds=_coerce_pacing(
            opts.get(CONF_BUDGET_SOFT_PACING_SECONDS),
            DEFAULT_BUDGET_SOFT_PACING_SECONDS,
        ),
    )


def sanitize_budget_updates(updates: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize only the budget keys present in *updates* for persistence."""
    out: dict[str, Any] = {}
    if CONF_BUDGET_ENABLED in updates:
        out[CONF_BUDGET_ENABLED] = _coerce_bool(
            updates[CONF_BUDGET_ENABLED], DEFAULT_BUDGET_ENABLED
        )
    if CONF_BUDGET_DAILY_USD in updates:
        out[CONF_BUDGET_DAILY_USD] = _coerce_money(
            updates[CONF_BUDGET_DAILY_USD], 0.0
        )
    if CONF_BUDGET_MONTHLY_USD in updates:
        out[CONF_BUDGET_MONTHLY_USD] = _coerce_money(
            updates[CONF_BUDGET_MONTHLY_USD], 0.0
        )
    if CONF_BUDGET_DAILY_TOKENS in updates:
        out[CONF_BUDGET_DAILY_TOKENS] = _coerce_tokens(
            updates[CONF_BUDGET_DAILY_TOKENS], 0
        )
    if CONF_BUDGET_MONTHLY_TOKENS in updates:
        out[CONF_BUDGET_MONTHLY_TOKENS] = _coerce_tokens(
            updates[CONF_BUDGET_MONTHLY_TOKENS], 0
        )
    if CONF_BUDGET_DAILY_MODE in updates:
        out[CONF_BUDGET_DAILY_MODE] = _coerce_mode(
            updates[CONF_BUDGET_DAILY_MODE], DEFAULT_BUDGET_DAILY_MODE
        )
    if CONF_BUDGET_MONTHLY_MODE in updates:
        out[CONF_BUDGET_MONTHLY_MODE] = _coerce_mode(
            updates[CONF_BUDGET_MONTHLY_MODE], DEFAULT_BUDGET_MONTHLY_MODE
        )
    if CONF_BUDGET_EXEMPT_LOCAL in updates:
        out[CONF_BUDGET_EXEMPT_LOCAL] = _coerce_bool(
            updates[CONF_BUDGET_EXEMPT_LOCAL], DEFAULT_BUDGET_EXEMPT_LOCAL
        )
    if CONF_BUDGET_SOFT_PACING_SECONDS in updates:
        out[CONF_BUDGET_SOFT_PACING_SECONDS] = _coerce_pacing(
            updates[CONF_BUDGET_SOFT_PACING_SECONDS],
            DEFAULT_BUDGET_SOFT_PACING_SECONDS,
        )
    return out


@dataclass(frozen=True)
class BudgetDecision:
    """Result of a preflight budget check."""

    allowed: bool
    status: str
    code: str | None = None
    message: str = ""
    retry_after: int | None = None
    local_exempt: bool = False
    paced: bool = False


def _period_status(
    *,
    usd: float,
    tokens: int,
    usd_limit: float,
    tokens_limit: int,
    mode: str,
) -> str:
    exceeded = (usd_limit > 0 and usd >= usd_limit) or (
        tokens_limit > 0 and tokens >= tokens_limit
    )
    if not exceeded:
        return BUDGET_STATUS_OK
    return BUDGET_STATUS_HARD_LIMIT if mode == BUDGET_MODE_HARD else BUDGET_STATUS_SOFT_LIMIT


class BudgetGovernor:
    """Enforces daily/monthly LLM budgets and paces background work."""

    def __init__(
        self,
        hass: HomeAssistant,
        options: Mapping[str, Any] | None = None,
        *,
        store: UsageStore | None = None,
    ) -> None:
        self._hass = hass
        self._config = budget_config_from_options(options)
        self._store: UsageStore | None = store
        now = dt_util.now()
        self._period_day = now.strftime(_DAY_KEY_FORMAT)
        self._period_month = now.strftime(_MONTH_KEY_FORMAT)
        self._daily_usd = 0.0
        self._daily_tokens = 0
        self._monthly_usd = 0.0
        self._monthly_tokens = 0
        self._loaded = False
        self._load_task: asyncio.Task[None] | None = None
        self._pending_events: list[dict[str, Any]] = []
        self._pacing_next_allowed: datetime | None = None
        self._backoff_seconds = self._config.soft_pacing_seconds
        self._blocked_calls = 0
        self._paced_calls = 0
        self._last_status: str | None = None
        self._last_provider_type: str | None = None
        self._last_provider_local: bool = False

    # ── Configuration ────────────────────────────────────────────────

    @property
    def config(self) -> BudgetConfig:
        return self._config

    def _get_store(self) -> UsageStore:
        if self._store is None:
            from .usage_store import get_usage_store  # noqa: PLC0415

            self._store = get_usage_store(self._hass)
        return self._store

    async def async_setup(self) -> None:
        """Load persisted period totals before the first LLM call."""
        await self._ensure_loaded()
        self._emit_state()

    async def async_reconfigure(self, options: Mapping[str, Any]) -> None:
        """Apply updated options live and reload period totals if needed."""
        new_config = budget_config_from_options(options)
        old_config = self._config
        self._config = new_config
        self._backoff_seconds = new_config.soft_pacing_seconds
        if old_config.exempt_local != new_config.exempt_local:
            # Cached totals may have included or excluded local providers;
            # reload from the persistent store so future checks are accurate.
            self._loaded = False
            self._load_task = None
            await self._ensure_loaded()
        else:
            self._sync_period_keys()
        self._reset_pacing_if_not_soft(self.snapshot()["status"])
        self._emit_state()

    # ── Loading and usage accounting ─────────────────────────────────

    async def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        if self._load_task is None:
            self._load_task = self._hass.async_create_task(self._do_load())
        await self._load_task

    async def _do_load(self) -> None:
        store = self._get_store()
        exclude = LOCAL_LLM_PROVIDERS if self._config.exempt_local else None
        today = await store.get_totals("today", exclude_providers=exclude)
        month = await store.get_totals("month", exclude_providers=exclude)
        now = dt_util.now()
        self._period_day = now.strftime(_DAY_KEY_FORMAT)
        self._period_month = now.strftime(_MONTH_KEY_FORMAT)
        self._daily_usd = float(today.get("cost_usd", 0.0) or 0.0)
        self._daily_tokens = int(today.get("input", 0) or 0) + int(
            today.get("output", 0) or 0
        )
        self._monthly_usd = float(month.get("cost_usd", 0.0) or 0.0)
        self._monthly_tokens = int(month.get("input", 0) or 0) + int(
            month.get("output", 0) or 0
        )
        self._loaded = True
        pending = self._pending_events
        self._pending_events = []
        for event in pending:
            self._apply_event(event)

    def _sync_period_keys(self) -> bool:
        """Reset cached period totals when the local day/month rolls over."""
        now = dt_util.now()
        day = now.strftime(_DAY_KEY_FORMAT)
        month = now.strftime(_MONTH_KEY_FORMAT)
        changed = False
        if day != self._period_day:
            self._period_day = day
            self._daily_usd = 0.0
            self._daily_tokens = 0
            changed = True
        if month != self._period_month:
            self._period_month = month
            self._monthly_usd = 0.0
            self._monthly_tokens = 0
            changed = True
        return changed

    def record_event(self, event: Mapping[str, Any]) -> None:
        """Account for one flushed LLM usage event immediately."""
        event_dict = dict(event)
        if not self._loaded:
            self._pending_events.append(event_dict)
            return
        self._sync_period_keys()
        if not self._apply_event(event_dict):
            return
        self._emit_state()

    def _apply_event(self, event: Mapping[str, Any]) -> bool:
        provider = str(event.get("provider") or "")
        if not provider:
            return False
        if self._config.exempt_local and provider in LOCAL_LLM_PROVIDERS:
            return False
        timestamp = event.get("timestamp")
        try:
            parsed = datetime.fromisoformat(str(timestamp)) if timestamp else None
        except (TypeError, ValueError):
            parsed = None
        local_time = dt_util.as_local(parsed) if parsed is not None else dt_util.now()
        day_key = local_time.strftime(_DAY_KEY_FORMAT)
        month_key = local_time.strftime(_MONTH_KEY_FORMAT)
        cost = float(event.get("cost_usd", 0.0) or 0.0)
        tokens = int(event.get("input_tokens", 0) or 0) + int(
            event.get("output_tokens", 0) or 0
        )
        now = dt_util.now()
        current_day = now.strftime(_DAY_KEY_FORMAT)
        current_month = now.strftime(_MONTH_KEY_FORMAT)
        if day_key == current_day:
            self._daily_usd = round(self._daily_usd + cost, 6)
            self._daily_tokens += tokens
        if month_key == current_month:
            self._monthly_usd = round(self._monthly_usd + cost, 6)
            self._monthly_tokens += tokens
        return True

    # ── Evaluation ───────────────────────────────────────────────────

    @staticmethod
    def _next_reset(now: datetime, *, monthly: bool) -> str:
        if monthly:
            year, month = now.year, now.month
            if month == 12:
                next_start = now.replace(
                    year=year + 1, month=1, day=1, hour=0, minute=0, second=0, microsecond=0
                )
            else:
                next_start = now.replace(
                    month=month + 1, day=1, hour=0, minute=0, second=0, microsecond=0
                )
        else:
            next_start = (now + timedelta(days=1)).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
        return next_start.isoformat()

    def _period_snapshot(
        self,
        *,
        usd: float,
        tokens: int,
        usd_limit: float,
        tokens_limit: int,
        mode: str,
        reset_at: str,
    ) -> dict[str, Any]:
        status = _period_status(
            usd=usd,
            tokens=tokens,
            usd_limit=usd_limit,
            tokens_limit=tokens_limit,
            mode=mode,
        )
        exceeded: list[str] = []
        if usd_limit > 0 and usd >= usd_limit:
            exceeded.append("usd")
        if tokens_limit > 0 and tokens >= tokens_limit:
            exceeded.append("tokens")
        return {
            "usd": round(usd, 6),
            "tokens": int(tokens),
            "usd_limit": round(usd_limit, 6) if usd_limit > 0 else None,
            "tokens_limit": int(tokens_limit) if tokens_limit > 0 else None,
            "usd_remaining": round(max(0.0, usd_limit - usd), 6) if usd_limit > 0 else None,
            "tokens_remaining": (
                int(max(0, tokens_limit - tokens)) if tokens_limit > 0 else None
            ),
            "usd_percent": (
                round((usd / usd_limit) * 100.0, 1)
                if usd_limit > 0
                else None
            ),
            "tokens_percent": (
                round((tokens / tokens_limit) * 100.0, 1)
                if tokens_limit > 0
                else None
            ),
            "mode": mode,
            "status": status,
            "exceeded": exceeded,
            "reset_at": reset_at,
        }

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-safe view of budget state for sensors and the panel."""
        self._sync_period_keys()
        now = dt_util.now()
        daily = self._period_snapshot(
            usd=self._daily_usd,
            tokens=self._daily_tokens,
            usd_limit=self._config.daily_usd,
            tokens_limit=self._config.daily_tokens,
            mode=self._config.daily_mode,
            reset_at=self._next_reset(now, monthly=False),
        )
        monthly = self._period_snapshot(
            usd=self._monthly_usd,
            tokens=self._monthly_tokens,
            usd_limit=self._config.monthly_usd,
            tokens_limit=self._config.monthly_tokens,
            mode=self._config.monthly_mode,
            reset_at=self._next_reset(now, monthly=True),
        )
        if not self._config.enabled or not self._config.has_limits:
            status = BUDGET_STATUS_DISABLED
        elif BUDGET_STATUS_HARD_LIMIT in (daily["status"], monthly["status"]):
            status = BUDGET_STATUS_HARD_LIMIT
        elif BUDGET_STATUS_SOFT_LIMIT in (daily["status"], monthly["status"]):
            status = BUDGET_STATUS_SOFT_LIMIT
        else:
            status = BUDGET_STATUS_OK
        return {
            "enabled": self._config.enabled,
            "configured": self._config.has_limits,
            "status": status,
            "daily": daily,
            "monthly": monthly,
            "exempt_local": self._config.exempt_local,
            "soft_pacing_seconds": self._config.soft_pacing_seconds,
            "backoff_seconds": self._backoff_seconds,
            "next_background_at": (
                self._pacing_next_allowed.isoformat()
                if self._pacing_next_allowed is not None
                else None
            ),
            "blocked_calls": self._blocked_calls,
            "paced_calls": self._paced_calls,
            "last_provider": self._last_provider_type,
            "last_provider_local": self._last_provider_local,
        }

    # ── Preflight ────────────────────────────────────────────────────

    async def check_call(
        self,
        kind: str | None = None,
        *,
        provider_type: str = "",
        is_local: bool = False,
    ) -> BudgetDecision:
        """Decide whether one LLM request may proceed right now."""
        await self._ensure_loaded()
        self._sync_period_keys()
        self._last_provider_type = provider_type or None
        self._last_provider_local = bool(is_local)
        local = bool(is_local or provider_type in LOCAL_LLM_PROVIDERS)
        if local and self._config.exempt_local:
            return BudgetDecision(
                allowed=True,
                status="exempt",
                local_exempt=True,
            )
        snapshot = self.snapshot()
        status = snapshot["status"]
        if status == BUDGET_STATUS_DISABLED or status == BUDGET_STATUS_OK:
            self._reset_pacing_if_not_soft(status)
            return BudgetDecision(allowed=True, status=status)
        if status == BUDGET_STATUS_HARD_LIMIT:
            self._blocked_calls += 1
            decision = BudgetDecision(
                allowed=False,
                status=status,
                code="budget_hard_limit",
                message=self._limit_message(snapshot, hard=True),
                retry_after=None,
            )
            self._emit_state()
            return decision
        # Soft limit: interactive calls are allowed, background work is paced.
        normalized_kind = (kind or "raw").strip().lower()
        if normalized_kind in INTERACTIVE_LLM_KINDS:
            self._reset_pacing_if_not_soft(status)
            self._pacing_next_allowed = dt_util.utcnow() + timedelta(
                seconds=self._backoff_seconds
            )
            return BudgetDecision(
                allowed=True,
                status=status,
                paced=False,
            )
        now = dt_util.utcnow()
        if self._pacing_next_allowed is not None and now < self._pacing_next_allowed:
            retry_after = max(
                1, math.ceil((self._pacing_next_allowed - now).total_seconds())
            )
            self._blocked_calls += 1
            decision = BudgetDecision(
                allowed=False,
                status=status,
                code="budget_soft_pacing",
                message=self._limit_message(snapshot, hard=False, retry_after=retry_after),
                retry_after=retry_after,
            )
            self._emit_state()
            return decision
        delay = self._backoff_seconds
        self._pacing_next_allowed = now + timedelta(seconds=delay)
        self._backoff_seconds = min(
            BUDGET_MAX_SOFT_BACKOFF_SECONDS,
            max(self._config.soft_pacing_seconds, self._backoff_seconds * 2),
        )
        self._paced_calls += 1
        decision = BudgetDecision(
            allowed=True,
            status=status,
            paced=True,
        )
        self._emit_state()
        return decision

    def _limit_message(
        self, snapshot: Mapping[str, Any], *, hard: bool, retry_after: int | None = None
    ) -> str:
        parts: list[str] = []
        for key, label in (("daily", "Daily"), ("monthly", "Monthly")):
            period = snapshot.get(key) or {}
            if period.get("status") not in (
                BUDGET_STATUS_HARD_LIMIT,
                BUDGET_STATUS_SOFT_LIMIT,
            ):
                continue
            if period.get("usd_limit") is not None and "usd" in (period.get("exceeded") or []):
                parts.append(
                    f"{label.lower()} spend ${period['usd']:.2f} / "
                    f"${period['usd_limit']:.2f}"
                )
            if period.get("tokens_limit") is not None and "tokens" in (
                period.get("exceeded") or []
            ):
                parts.append(
                    f"{label.lower()} tokens {period['tokens']:,} / "
                    f"{period['tokens_limit']:,}"
                )
        detail = "; ".join(parts) or "configured limit reached"
        if hard:
            return (
                f"LLM budget hard limit reached ({detail}). Cloud requests are blocked "
                "until the budget period resets; local providers are unaffected."
            )
        if retry_after is not None:
            return (
                f"LLM budget soft limit reached ({detail}). Background requests are "
                f"paced; try again in {retry_after}s."
            )
        return f"LLM budget soft limit reached ({detail}); background requests will be paced."

    # ── State emission & warnings ────────────────────────────────────

    def _reset_pacing_if_not_soft(self, status: str) -> None:
        if status == BUDGET_STATUS_SOFT_LIMIT:
            return
        self._pacing_next_allowed = None
        self._backoff_seconds = self._config.soft_pacing_seconds

    def _emit_state(self) -> None:
        snapshot = self.snapshot()
        status = snapshot["status"]
        previous = self._last_status
        if previous == status:
            async_dispatcher_send(self._hass, SIGNAL_BUDGET_STATE, snapshot)
            return
        self._last_status = status
        async_dispatcher_send(self._hass, SIGNAL_BUDGET_STATE, snapshot)
        self._hass.bus.async_fire(EVENT_LLM_BUDGET_STATUS, snapshot)
        self._handle_status_transition(previous, status, snapshot)

    def _handle_status_transition(
        self, previous: str | None, status: str, snapshot: Mapping[str, Any]
    ) -> None:
        try:
            from homeassistant.components import persistent_notification  # noqa: PLC0415
        except Exception:  # noqa: BLE001 — notification is best-effort
            return
        try:
            if status in (BUDGET_STATUS_SOFT_LIMIT, BUDGET_STATUS_HARD_LIMIT):
                if previous in (
                    BUDGET_STATUS_SOFT_LIMIT,
                    BUDGET_STATUS_HARD_LIMIT,
                ):
                    return
                title = "Selora AI: LLM budget limit reached"
                message = self._limit_message(
                    snapshot, hard=status == BUDGET_STATUS_HARD_LIMIT
                )
                reset = (snapshot.get("daily") or {}).get("reset_at")
                if reset:
                    message += f" Daily budget resets at {reset}."
                result = persistent_notification.async_create(
                    self._hass, message, title, BUDGET_NOTIFICATION_ID
                )
                if inspect.isawaitable(result):
                    self._hass.async_create_task(result)
            elif previous in (BUDGET_STATUS_SOFT_LIMIT, BUDGET_STATUS_HARD_LIMIT):
                result = persistent_notification.async_dismiss(
                    self._hass, BUDGET_NOTIFICATION_ID
                )
                if inspect.isawaitable(result):
                    self._hass.async_create_task(result)
        except Exception:  # noqa: BLE001 — warning must never break LLM calls
            _LOGGER.debug("Failed to update budget notification", exc_info=True)


def get_budget_governor(hass: HomeAssistant) -> BudgetGovernor:
    """Return the shared BudgetGovernor, creating it lazily."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    governor = domain_data.get("_budget_governor")
    if governor is None:
        governor = BudgetGovernor(hass)
        domain_data["_budget_governor"] = governor
    return governor

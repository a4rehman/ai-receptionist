"""Per-tenant settings, resolved the same way for the agent and the REST API."""

from dataclasses import dataclass, field

import structlog
from sqlalchemy import select

from receptionist.db.models import Tenant, TenantSetting
from receptionist.utils.datetime_utils import is_valid_timezone

logger = structlog.get_logger()

RULE_DEFAULTS = {
    "min_cancellation_hours": 24,
    "max_booking_horizon_days": 90,
    "buffer_minutes": 0,
}


@dataclass
class TenantConfig:
    timezone: str = "UTC"
    values: dict[str, str | None] = field(default_factory=dict)
    enabled_tools: list[str] = field(default_factory=list)
    business_rules: dict[str, int] = field(default_factory=lambda: dict(RULE_DEFAULTS))


def _int_setting(values: dict[str, str | None], key: str) -> int:
    raw = values.get(key)
    try:
        return max(0, int(raw)) if raw not in (None, "") else RULE_DEFAULTS[key]
    except ValueError:
        logger.warning("invalid_tenant_setting", key=key)
        return RULE_DEFAULTS[key]


async def load_tenant_config(session, tenant_id: str) -> TenantConfig:
    rows = (await session.execute(
        select(TenantSetting).where(TenantSetting.tenant_id == tenant_id)
    )).scalars().all()
    values = {s.key: s.value for s in rows}
    tenant_tz = (await session.execute(
        select(Tenant.timezone).where(Tenant.id == tenant_id)
    )).scalar_one_or_none()

    timezone = values.get("timezone") or tenant_tz or "UTC"
    if not is_valid_timezone(timezone):
        logger.warning("invalid_tenant_timezone", tenant_id=tenant_id, timezone=timezone)
        timezone = "UTC"

    return TenantConfig(
        timezone=timezone,
        values=values,
        enabled_tools=[t.strip() for t in (values.get("enabled_tools") or "").split(",") if t.strip()],
        business_rules={key: _int_setting(values, key) for key in RULE_DEFAULTS},
    )

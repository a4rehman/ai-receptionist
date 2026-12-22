import hashlib
import uuid
from datetime import date, datetime, time, timedelta

import structlog
from pydantic import BaseModel, Field
from sqlalchemy import select

from receptionist.db.models import (
    Appointment,
    AppointmentStatus,
    AppointmentStatusHistory,
    Customer,
    Service,
    Staff,
)
from receptionist.services.availability import AvailabilityService
from receptionist.tools.registry import ToolContext, ToolResult, tool
from receptionist.utils.idempotency import check_idempotency, generate_idempotency_key, save_idempotency_result

logger = structlog.get_logger()


class CreateBookingArgs(BaseModel):
    customer_id: str = Field(..., description="Customer ID")
    service_id: str = Field(..., description="Service ID")
    staff_id: str | None = Field(None, description="Preferred staff ID")
    date: str = Field(..., description="Appointment date (YYYY-MM-DD)")
    time: str = Field(..., description="Appointment time (HH:MM)")
    timezone: str = Field("UTC", description="Timezone")
    notes: str | None = Field(None, description="Optional notes")
    idempotency_key: str | None = Field(None, description="Idempotency key for safe retries")


async def has_conflict(
    session, tenant_id: str, staff_id: str, start: datetime, end: datetime, exclude_id: str | None = None
) -> bool:
    """Check for an overlapping appointment while holding a lock on the staff row.

    Locking only the overlapping appointments would lock nothing when the slot is
    still free, so two simultaneous requests could both book it. The staff row
    always exists, which makes it a reliable per-calendar lock.
    """
    await session.execute(select(Staff.id).where(Staff.id == staff_id).with_for_update())
    query = select(Appointment.id).where(
        Appointment.tenant_id == tenant_id,
        Appointment.staff_id == staff_id,
        Appointment.status.notin_([AppointmentStatus.CANCELLED, AppointmentStatus.NO_SHOW]),
        Appointment.start_time < end,
        Appointment.end_time > start,
    )
    if exclude_id:
        query = query.where(Appointment.id != exclude_id)
    return (await session.execute(query.with_for_update())).scalars().first() is not None


def _tenant_scoped_key(tenant_id: str, key: str) -> str:
    # appointments.idempotency_key is unique across all tenants, so two tenants
    # sending the same client key must not collide. The digest fits String(64).
    return hashlib.sha256(f"{tenant_id}:{key}".encode()).hexdigest()


@tool(name="create_booking", description="Create a new appointment booking", input_schema=CreateBookingArgs, permission="write")
async def create_booking(args: CreateBookingArgs, ctx: ToolContext) -> ToolResult:
    if ctx.db_session is not None:
        return await _create_booking_with_session(args, ctx, ctx.db_session)
    from receptionist.db.engine import async_session_factory
    async with async_session_factory() as session:
        return await _create_booking_with_session(args, ctx, session)


async def _create_booking_with_session(args: CreateBookingArgs, ctx: ToolContext, session) -> ToolResult:
    idem_key = args.idempotency_key or generate_idempotency_key()

    existing = await check_idempotency(session, ctx.tenant_id, "create_booking", idem_key)
    if existing:
        return ToolResult(success=True, data=existing)

    service_result = await session.execute(
        select(Service).where(Service.id == args.service_id, Service.tenant_id == ctx.tenant_id)
    )
    service = service_result.scalar_one_or_none()
    if not service:
        return ToolResult(success=False, error="Service not found")

    customer_result = await session.execute(
        select(Customer).where(Customer.id == args.customer_id, Customer.tenant_id == ctx.tenant_id)
    )
    customer = customer_result.scalar_one_or_none()
    if not customer:
        return ToolResult(success=False, error="Customer not found")
    customer_email = customer.email

    try:
        target_date = date.fromisoformat(args.date)
        hour, minute = map(int, args.time.split(":"))
        start_dt = datetime.combine(target_date, time(hour, minute))
    except (ValueError, AttributeError):
        return ToolResult(success=False, error="Invalid date or time format")
    end_dt = start_dt + timedelta(minutes=service.duration_minutes)

    slots = await AvailabilityService(session).get_available_slots(
        tenant_id=ctx.tenant_id,
        service_id=args.service_id,
        target_date=target_date,
        staff_id=args.staff_id,
        timezone=args.timezone,
        buffer_minutes=ctx.business_rules.get("buffer_minutes", 0),
        max_horizon_days=ctx.business_rules.get("max_booking_horizon_days"),
    )
    selected_slot = next((s for s in slots if s["start_time"] == start_dt.strftime("%H:%M")), None)
    if not selected_slot:
        return ToolResult(success=False, error="Selected time slot is not available")

    try:
        if await has_conflict(session, ctx.tenant_id, selected_slot["staff_id"], start_dt, end_dt):
            await session.rollback()
            return ToolResult(success=False, error="Selected time slot is no longer available")

        appointment = Appointment(
            id=f"apt_{uuid.uuid4().hex[:12]}",
            tenant_id=ctx.tenant_id,
            customer_id=args.customer_id,
            staff_id=selected_slot["staff_id"],
            service_id=args.service_id,
            start_time=start_dt,
            end_time=end_dt,
            status=AppointmentStatus.CONFIRMED,
            idempotency_key=_tenant_scoped_key(ctx.tenant_id, idem_key),
            notes=args.notes,
        )
        session.add(appointment)
        await session.flush()
        session.add(AppointmentStatusHistory(
            appointment_id=appointment.id,
            to_status=AppointmentStatus.CONFIRMED.value,
            changed_by="agent",
        ))
        result_data = {
            "appointment_id": appointment.id,
            "date": args.date,
            "time": selected_slot["start_time"],
            "service": service.name,
            "staff": selected_slot.get("staff_name"),
            "status": "confirmed",
        }
        # Saved in the same transaction, so a retry can never see one without the other.
        await save_idempotency_result(session, ctx.tenant_id, "create_booking", idem_key, result_data)
        await session.commit()
    except Exception:
        await session.rollback()
        # A simultaneous request with the same key may have won the race.
        existing = await check_idempotency(session, ctx.tenant_id, "create_booking", idem_key)
        if existing:
            return ToolResult(success=True, data=existing)
        logger.exception("booking_failed", tenant_id=ctx.tenant_id)
        return ToolResult(
            success=False,
            error="The booking could not be completed due to an unexpected error. Please try again.",
        )

    from receptionist.services.notification import notify_safely
    await notify_safely(session, "send_appointment_confirmation", appointment, customer_email)
    return ToolResult(success=True, data=result_data)

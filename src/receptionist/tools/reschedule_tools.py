from datetime import date, datetime, time, timedelta

from pydantic import BaseModel, Field
from sqlalchemy import select

from receptionist.db.models import Appointment, AppointmentStatus, AppointmentStatusHistory, Customer, Service
from receptionist.services.availability import AvailabilityService
from receptionist.tools.booking_tools import has_conflict
from receptionist.tools.registry import ToolContext, ToolResult, tool
from receptionist.utils.idempotency import check_idempotency, generate_idempotency_key, save_idempotency_result

CLOSED_STATUSES = (AppointmentStatus.CANCELLED, AppointmentStatus.COMPLETED, AppointmentStatus.NO_SHOW)


class RescheduleBookingArgs(BaseModel):
    appointment_id: str = Field(..., description="Appointment ID to reschedule")
    customer_id: str = Field(..., description="Customer ID (for verification)")
    new_date: str = Field(..., description="New date (YYYY-MM-DD)")
    new_time: str | None = Field(None, description="New time (HH:MM); keeps the current time if omitted")
    timezone: str = Field("UTC", description="Timezone")
    idempotency_key: str | None = Field(None, description="Idempotency key")


@tool(name="reschedule_booking", description="Reschedule an existing appointment to a new date/time", input_schema=RescheduleBookingArgs, permission="write")
async def reschedule_booking(args: RescheduleBookingArgs, ctx: ToolContext) -> ToolResult:
    from receptionist.db.engine import async_session_factory
    async with async_session_factory() as session:
        idem_key = args.idempotency_key or generate_idempotency_key()

        existing = await check_idempotency(session, ctx.tenant_id, "reschedule_booking", idem_key)
        if existing:
            return ToolResult(success=True, data=existing)

        result = await session.execute(
            select(Appointment).where(
                Appointment.id == args.appointment_id,
                Appointment.tenant_id == ctx.tenant_id,
                Appointment.customer_id == args.customer_id,
            )
        )
        appointment = result.scalar_one_or_none()
        if not appointment:
            return ToolResult(success=False, error="Appointment not found or does not belong to this customer")

        if appointment.status in CLOSED_STATUSES:
            label = appointment.status.value.replace("_", "-")
            return ToolResult(success=False, error=f"Cannot reschedule a {label} appointment")

        old_start = appointment.start_time
        duration = appointment.end_time - appointment.start_time
        if appointment.service_id:
            service = (await session.execute(
                select(Service).where(Service.id == appointment.service_id, Service.tenant_id == ctx.tenant_id)
            )).scalar_one_or_none()
            if service:
                duration = timedelta(minutes=service.duration_minutes)

        try:
            target_date = date.fromisoformat(args.new_date)
            hour, minute = map(int, (args.new_time or old_start.strftime("%H:%M")).split(":"))
            new_start = datetime.combine(target_date, time(hour, minute))
        except (ValueError, AttributeError):
            return ToolResult(success=False, error="Invalid date or time format")
        new_end = new_start + duration
        new_time = new_start.strftime("%H:%M")

        slots = await AvailabilityService(session).get_available_slots(
            tenant_id=ctx.tenant_id,
            service_id=appointment.service_id,
            target_date=target_date,
            staff_id=appointment.staff_id,
            timezone=args.timezone,
            buffer_minutes=ctx.business_rules.get("buffer_minutes", 0),
            max_horizon_days=ctx.business_rules.get("max_booking_horizon_days"),
            exclude_appointment_id=appointment.id,
        )
        selected_slot = next((s for s in slots if s["start_time"] == new_time), None)
        if not selected_slot:
            return ToolResult(success=False, error="Selected time slot is not available")

        if await has_conflict(
            session, ctx.tenant_id, selected_slot["staff_id"], new_start, new_end, exclude_id=appointment.id
        ):
            await session.rollback()
            return ToolResult(success=False, error="Selected time slot is no longer available")

        appointment.start_time = new_start
        appointment.end_time = new_end
        appointment.staff_id = selected_slot["staff_id"]
        session.add(AppointmentStatusHistory(
            appointment_id=appointment.id,
            from_status=appointment.status.value,
            to_status=appointment.status.value,
            changed_by="agent",
        ))
        result_data = {
            "appointment_id": appointment.id,
            "old_date": old_start.isoformat(),
            "old_time": old_start.strftime("%H:%M"),
            "new_date": args.new_date,
            "new_time": new_time,
            "status": "rescheduled",
        }
        await save_idempotency_result(session, ctx.tenant_id, "reschedule_booking", idem_key, result_data)
        customer_email = (await session.execute(
            select(Customer.email).where(
                Customer.id == appointment.customer_id, Customer.tenant_id == ctx.tenant_id
            )
        )).scalar_one_or_none()
        await session.commit()

        from receptionist.services.notification import notify_safely
        await notify_safely(session, "send_appointment_confirmation", appointment, customer_email)
        return ToolResult(success=True, data=result_data)

from datetime import timedelta

from pydantic import BaseModel, Field
from sqlalchemy import select

from receptionist.db.models import Appointment, AppointmentStatus, AppointmentStatusHistory, Customer
from receptionist.tools.registry import ToolContext, ToolResult, tool
from receptionist.utils.datetime_utils import local_now
from receptionist.utils.idempotency import check_idempotency, generate_idempotency_key, save_idempotency_result


class CancelBookingArgs(BaseModel):
    appointment_id: str = Field(..., description="Appointment ID to cancel")
    customer_id: str = Field(..., description="Customer ID (for verification)")
    reason: str | None = Field(None, description="Cancellation reason")
    timezone: str = Field("UTC", description="Timezone")
    idempotency_key: str | None = Field(None, description="Idempotency key")


@tool(name="cancel_booking", description="Cancel an existing appointment", input_schema=CancelBookingArgs, permission="write")
async def cancel_booking(args: CancelBookingArgs, ctx: ToolContext) -> ToolResult:
    from receptionist.db.engine import async_session_factory
    async with async_session_factory() as session:
        idem_key = args.idempotency_key or generate_idempotency_key()

        existing = await check_idempotency(session, ctx.tenant_id, "cancel_booking", idem_key)
        if existing:
            return ToolResult(success=True, data=existing)

        result = await session.execute(
            select(Appointment).where(
                Appointment.id == args.appointment_id,
                Appointment.tenant_id == ctx.tenant_id,
                Appointment.customer_id == args.customer_id,
            ).with_for_update()
        )
        appointment = result.scalar_one_or_none()
        if not appointment:
            return ToolResult(success=False, error="Appointment not found or does not belong to this customer")

        old_status = appointment.status
        if old_status == AppointmentStatus.CANCELLED:
            return ToolResult(success=False, error="Appointment is already cancelled")
        if old_status in (AppointmentStatus.COMPLETED, AppointmentStatus.NO_SHOW):
            return ToolResult(success=False, error="This appointment is in the past and can't be cancelled")

        min_hours = ctx.business_rules.get("min_cancellation_hours", 0)
        starts_at = appointment.start_time.replace(tzinfo=None)
        if min_hours and starts_at < local_now(args.timezone) + timedelta(hours=min_hours):
            return ToolResult(
                success=False,
                error=(
                    f"appointments need at least {min_hours} hours' notice to cancel online. "
                    "Would you like me to connect you with our team?"
                ),
            )

        appointment.status = AppointmentStatus.CANCELLED
        session.add(AppointmentStatusHistory(
            appointment_id=appointment.id,
            from_status=old_status.value if old_status else None,
            to_status=AppointmentStatus.CANCELLED.value,
            changed_by="agent",
        ))
        result_data = {
            "appointment_id": appointment.id,
            "status": "cancelled",
            "previous_status": old_status.value if old_status else None,
        }
        await save_idempotency_result(session, ctx.tenant_id, "cancel_booking", idem_key, result_data)
        customer_email = (await session.execute(
            select(Customer.email).where(
                Customer.id == appointment.customer_id, Customer.tenant_id == ctx.tenant_id
            )
        )).scalar_one_or_none()
        await session.commit()

        from receptionist.services.notification import notify_safely
        await notify_safely(session, "send_cancellation_notice", appointment, customer_email)
        return ToolResult(success=True, data=result_data)

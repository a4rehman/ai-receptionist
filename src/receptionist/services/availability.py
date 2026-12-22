from datetime import date, datetime, time, timedelta

from sqlalchemy import select

from receptionist.db.models import (
    Appointment,
    AppointmentStatus,
    BusinessHours,
    Holiday,
    Service,
    Staff,
    StaffSchedule,
    StaffService,
)
from receptionist.utils.datetime_utils import local_now, minutes_to_time, time_to_minutes

MIN_LEAD_MINUTES = 30


class AvailabilityService:
    def __init__(self, session):
        self.session = session

    async def get_available_slots(
        self,
        tenant_id: str,
        service_id: str,
        target_date: date,
        staff_id: str | None = None,
        timezone: str = "UTC",
        duration_minutes: int | None = None,
        buffer_minutes: int = 0,
        max_horizon_days: int | None = None,
        exclude_appointment_id: str | None = None,
    ) -> list[dict]:
        """Open slots, in time order. Times are wall-clock times in `timezone`."""
        now = local_now(timezone)
        if target_date < now.date():
            return []
        if max_horizon_days is not None and target_date > now.date() + timedelta(days=max_horizon_days):
            return []

        service_result = await self.session.execute(
            select(Service).where(
                Service.id == service_id, Service.tenant_id == tenant_id, Service.is_active == True
            )
        )
        service = service_result.scalar_one_or_none()
        if not service:
            return []

        duration = duration_minutes or service.duration_minutes

        # Only active staff who actually perform this service can be offered.
        staff_query = (
            select(Staff)
            .join(StaffService, StaffService.staff_id == Staff.id)
            .where(
                StaffService.service_id == service_id,
                Staff.tenant_id == tenant_id,
                Staff.is_active == True,
            )
        )
        if staff_id:
            staff_query = staff_query.where(Staff.id == staff_id)
        staff_names = {s.id: s.name for s in (await self.session.execute(staff_query)).scalars().all()}
        if not staff_names:
            return []

        holiday_result = await self.session.execute(
            select(Holiday.id).where(Holiday.tenant_id == tenant_id, Holiday.date == target_date.isoformat())
        )
        if holiday_result.scalars().first() is not None:
            return []

        day_of_week = target_date.weekday()
        schedule_result = await self.session.execute(
            select(StaffSchedule).where(
                StaffSchedule.staff_id.in_(staff_names),
                StaffSchedule.day_of_week == day_of_week,
                StaffSchedule.is_active == True,
            )
        )
        schedules = schedule_result.scalars().all()
        if not schedules:
            return []

        business_hours_result = await self.session.execute(
            select(BusinessHours).where(
                BusinessHours.tenant_id == tenant_id,
                BusinessHours.day_of_week == day_of_week,
                BusinessHours.is_closed == False,
            )
        )
        biz_hours = business_hours_result.scalars().first()
        if not biz_hours:
            return []

        busy = await self._busy_intervals(tenant_id, list(staff_names), target_date, exclude_appointment_id)
        earliest = now + timedelta(minutes=MIN_LEAD_MINUTES)
        all_slots = []

        for schedule in schedules:
            slot_start = max(time_to_minutes(schedule.start_time), time_to_minutes(biz_hours.start_time))
            slot_end = min(time_to_minutes(schedule.end_time), time_to_minutes(biz_hours.end_time))

            current = slot_start
            while current + duration <= slot_end:
                slot_dt = datetime.combine(target_date, time(current // 60, current % 60))
                # Each staff member's calendar is independent of their colleagues'.
                is_free = all(
                    current >= busy_end + buffer_minutes or current + duration + buffer_minutes <= busy_start
                    for busy_start, busy_end in busy.get(schedule.staff_id, [])
                )
                if slot_dt > earliest and is_free:
                    all_slots.append({
                        "start_time": minutes_to_time(current),
                        "end_time": minutes_to_time(current + duration),
                        "staff_id": schedule.staff_id,
                        "staff_name": staff_names[schedule.staff_id],
                    })
                current += duration + buffer_minutes

        all_slots.sort(key=lambda s: (s["start_time"], s["staff_name"] or ""))
        return all_slots

    async def _busy_intervals(
        self,
        tenant_id: str,
        staff_ids: list[str],
        target_date: date,
        exclude_appointment_id: str | None,
    ) -> dict[str, list[tuple[int, int]]]:
        """Booked (start, end) minutes from midnight on target_date, per staff member."""
        day_start = datetime.combine(target_date, time(0, 0))
        day_end = day_start + timedelta(days=1)
        query = select(Appointment.staff_id, Appointment.start_time, Appointment.end_time).where(
            Appointment.tenant_id == tenant_id,
            Appointment.staff_id.in_(staff_ids),
            Appointment.status.notin_([AppointmentStatus.CANCELLED, AppointmentStatus.NO_SHOW]),
            Appointment.start_time < day_end,
            Appointment.end_time > day_start,
        )
        if exclude_appointment_id:
            query = query.where(Appointment.id != exclude_appointment_id)

        busy: dict[str, list[tuple[int, int]]] = {}
        for staff_id, start, end in (await self.session.execute(query)).all():
            start, end = start.replace(tzinfo=None), end.replace(tzinfo=None)
            busy.setdefault(staff_id, []).append((
                int((start - day_start).total_seconds() // 60),
                int((end - day_start).total_seconds() // 60),
            ))
        return busy

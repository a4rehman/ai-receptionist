"""One test per bug found in the December 2026 review."""

import re
from datetime import UTC, date, datetime, time, timedelta

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from openai.lib._parsing._completions import type_to_response_format_param
from sqlalchemy import select, text

from receptionist.config import Settings
from receptionist.db.models import (
    Appointment,
    AppointmentStatus,
    BusinessHours,
    Conversation,
    Customer,
    Service,
    Staff,
    StaffSchedule,
    StaffService,
    Tenant,
    TenantSetting,
)
from receptionist.llm.classifier import RuleBasedIntentClassifier
from receptionist.llm.intent import LLMIntent
from receptionist.main import app
from receptionist.services.availability import AvailabilityService
from receptionist.tools.booking_tools import CreateBookingArgs, create_booking
from receptionist.tools.cancellation_tools import CancelBookingArgs, cancel_booking
from receptionist.tools.registry import ToolContext
from receptionist.tools.reschedule_tools import RescheduleBookingArgs, reschedule_booking
from receptionist.tools.staff_tools import GetStaffScheduleArgs, get_staff_schedule
from receptionist.utils.datetime_utils import local_now, parse_relative_date, parse_time_of_day

HEADERS = {"X-API-Key": "test-api-key-123"}
TODAY = datetime.now(UTC).date()


def weekday_after(days: int) -> date:
    day = TODAY + timedelta(days=days)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day


DAY = weekday_after(7)


async def add_clinic(session, tenant_id: str, prefix: str = "", timezone: str = "UTC"):
    session.add(Tenant(id=tenant_id, business_type="dental_clinic", business_name="Clinic", timezone=timezone))
    await session.flush()
    for name in ("ahmed", "sarah", "michael"):
        session.add(Staff(id=prefix + name, tenant_id=tenant_id, name=f"Dr. {name.title()}"))
    session.add(Service(id=prefix + "checkup", tenant_id=tenant_id, name="Checkup", duration_minutes=60, price=50))
    session.add(Service(id=prefix + "botox", tenant_id=tenant_id, name="Botox", duration_minutes=60, price=90))
    await session.flush()
    for name in ("ahmed", "sarah"):
        session.add(StaffService(staff_id=prefix + name, service_id=prefix + "checkup"))
    session.add(StaffService(staff_id=prefix + "ahmed", service_id=prefix + "botox"))
    for day in range(7):
        for name in ("ahmed", "sarah", "michael"):
            session.add(StaffSchedule(staff_id=prefix + name, day_of_week=day, start_time="09:00", end_time="17:00"))
        session.add(BusinessHours(tenant_id=tenant_id, day_of_week=day, start_time="09:00", end_time="17:00"))
    session.add(Customer(id=prefix + "cust", tenant_id=tenant_id, first_name="John", last_name="Doe",
                         email="john_doe@example.com", phone="+1 415 555 1234"))
    await session.commit()


@pytest_asyncio.fixture
async def clinic(db_session):
    await add_clinic(db_session, "clinic_001")
    return db_session


def appointment(apt_id: str, start: datetime, staff: str = "ahmed", **kwargs) -> Appointment:
    values = {"tenant_id": "clinic_001", "customer_id": "cust", "service_id": "checkup",
              "status": AppointmentStatus.CONFIRMED, **kwargs}
    return Appointment(id=apt_id, staff_id=staff, start_time=start, end_time=start + timedelta(minutes=60), **values)


def ctx(session=None, tenant="clinic_001", **rules) -> ToolContext:
    return ToolContext(tenant_id=tenant, conversation_id="c", db_session=session, business_rules=rules)


class Chat:
    def __init__(self):
        self.client = TestClient(app)
        self.conversation_id = None

    def say(self, message: str) -> dict:
        r = self.client.post("/api/v1/chat", headers=HEADERS,
                             json={"message": message, "conversation_id": self.conversation_id})
        assert r.status_code == 200, r.text
        self.conversation_id = r.json()["conversation_id"]
        return r.json()


# --- understanding the customer -------------------------------------------------

@pytest.mark.parametrize(("message", "intent"), [
    ("I want to cancel my appointment", "cancel"),
    ("I'd like to cancel my booking", "cancel"),
    ("I need to reschedule my appointment", "reschedule"),
    ("I need to move my appointment to friday", "reschedule"),
    ("show my appointments", "appointment_lookup"),
    ("what appointments are available tomorrow?", "availability"),
    ("how much is a cleaning?", "service_lookup"),
    ("is parking available?", "faq"),
    ("What is your cancellation policy?", "faq"),
    ("I want to book a cleaning", "booking"),
    ("I can\u2019t breathe", "emergency"),
])
def test_intents(message, intent):
    assert RuleBasedIntentClassifier().classify(message).intent == intent


def test_dates():
    assert parse_relative_date("day after tomorrow") == TODAY + timedelta(days=2)
    assert parse_relative_date("on 2030-03-12 please") == date(2030, 3, 12)
    assert parse_relative_date("12/25/2030") == date(2030, 12, 25)
    assert parse_relative_date("25/12/2030") == date(2030, 12, 25)
    assert parse_relative_date("December 28th, 2030") == date(2030, 12, 28)
    assert parse_relative_date("the 3rd of March 2030") == date(2030, 3, 3)
    assert parse_relative_date("between 2-3 pm") is None
    assert parse_relative_date("may I book?") is None
    yesterday = TODAY - timedelta(days=1)
    assert parse_relative_date(f"{yesterday.day}/{yesterday.month}") > TODAY


def test_today_uses_the_tenant_timezone():
    assert parse_relative_date("today", "Pacific/Kiritimati") == local_now("Pacific/Kiritimati").date()
    assert parse_relative_date("today", "Pacific/Kiritimati") != parse_relative_date("today", "Pacific/Pago_Pago")


def test_times():
    assert parse_time_of_day("3 p.m.") == "15:00"
    assert parse_time_of_day("midnight") == "00:00"
    assert parse_time_of_day("Good morning, can I book a cleaning?") is None


# --- availability ---------------------------------------------------------------

async def slots(session, **kwargs):
    args = {"tenant_id": "clinic_001", "service_id": "checkup", "target_date": DAY, **kwargs}
    return await AvailabilityService(session).get_available_slots(**args)


@pytest.mark.asyncio
async def test_one_busy_doctor_does_not_block_the_others(clinic):
    clinic.add(appointment("a1", datetime.combine(DAY, time(10))))
    await clinic.commit()
    at_ten = [s["staff_id"] for s in await slots(clinic) if s["start_time"] == "10:00"]
    assert at_ten == ["sarah"]


@pytest.mark.asyncio
async def test_no_slots_in_the_past_or_beyond_the_horizon(clinic):
    assert await slots(clinic, target_date=TODAY - timedelta(days=7)) == []
    assert await slots(clinic, max_horizon_days=3) == []
    assert await slots(clinic, max_horizon_days=30)


@pytest.mark.asyncio
async def test_only_active_staff_who_do_the_service(clinic):
    assert await slots(clinic, staff_id="michael") == []
    (await clinic.get(Staff, "sarah")).is_active = False
    await clinic.commit()
    assert {s["staff_id"] for s in await slots(clinic)} == {"ahmed"}


# --- booking, rescheduling, cancelling ------------------------------------------

def booking(**kwargs) -> CreateBookingArgs:
    return CreateBookingArgs(**{"customer_id": "cust", "service_id": "checkup", "date": DAY.isoformat(),
                                "time": "10:00", **kwargs})


@pytest.mark.asyncio
async def test_two_tenants_can_use_the_same_idempotency_key(clinic):
    await add_clinic(clinic, "other_tenant", prefix="o_")
    first = await create_booking(booking(idempotency_key="k1"), ctx(clinic))
    second = await create_booking(
        booking(idempotency_key="k1", customer_id="o_cust", service_id="o_checkup"), ctx(clinic, "other_tenant"))
    assert first.success and second.success, second.error
    assert first.data["appointment_id"] != second.data["appointment_id"]


@pytest.mark.asyncio
async def test_failed_notification_does_not_report_a_failed_booking(clinic, monkeypatch):
    async def boom(*args, **kwargs):
        raise RuntimeError("mail table unavailable")

    monkeypatch.setattr(
        "receptionist.services.notification.NotificationService.send_appointment_confirmation", boom)
    result = await create_booking(booking(), ctx(clinic))
    assert result.success


@pytest.mark.asyncio
async def test_reschedule_keeps_time_and_ignores_itself(clinic):
    clinic.add(appointment("a1", datetime.combine(DAY, time(14))))
    clinic.add(appointment("done", datetime.combine(DAY, time(9)), status=AppointmentStatus.COMPLETED))
    await clinic.commit()
    new_day = DAY + timedelta(days=1)
    moved = await reschedule_booking(
        RescheduleBookingArgs(appointment_id="a1", customer_id="cust", new_date=new_day.isoformat()), ctx())
    assert moved.success, moved.error
    assert moved.data["new_time"] == "14:00"
    same = await reschedule_booking(RescheduleBookingArgs(
        appointment_id="a1", customer_id="cust", new_date=new_day.isoformat(), new_time="14:00"), ctx())
    assert same.success, same.error
    closed = await reschedule_booking(RescheduleBookingArgs(
        appointment_id="done", customer_id="cust", new_date=new_day.isoformat()), ctx())
    assert not closed.success


@pytest.mark.asyncio
async def test_cancellation_notice_period(clinic):
    clinic.add(appointment("soon", local_now() + timedelta(hours=3)))
    clinic.add(appointment("later", local_now() + timedelta(hours=60)))
    await clinic.commit()
    rules = ctx(min_cancellation_hours=24)
    late = await cancel_booking(CancelBookingArgs(appointment_id="soon", customer_id="cust"), rules)
    assert not late.success and "24 hours" in late.error
    assert (await cancel_booking(CancelBookingArgs(appointment_id="later", customer_id="cust"), rules)).success


@pytest.mark.asyncio
async def test_staff_schedule_is_tenant_scoped(clinic):
    assert (await get_staff_schedule(GetStaffScheduleArgs(staff_id="ahmed"), ctx())).data
    assert (await get_staff_schedule(GetStaffScheduleArgs(staff_id="ahmed"), ctx(tenant="x"))).data == []


# --- whole conversations through the API ----------------------------------------

@pytest.mark.asyncio
async def test_booking_conversation_then_cancel(clinic):
    chat = Chat()
    assert "What day" in chat.say("I want to book a Botox appointment")["response"]
    assert "Which time" in chat.say(f"on {DAY.isoformat()}")["response"]
    assert "phone number or email" in chat.say("3pm please")["response"]
    done = chat.say("my email is John_Doe@example.com")
    assert "confirmed" in done["response"] and "03:00 PM" in done["response"], done

    # The finished booking must not leak its date and time into the next request.
    again = chat.say("I want to book a checkup")
    assert "What day" in again["response"], again

    cancelled = chat.say("I want to cancel my appointment")
    assert cancelled["intent"] == "cancel" and "has been cancelled" in cancelled["response"], cancelled
    async with _session() as session:
        rows = (await session.execute(select(Appointment))).scalars().all()
        assert [r.status for r in rows] == [AppointmentStatus.CANCELLED]


def _session():
    from receptionist.db import engine
    return engine.async_session_factory()


@pytest.mark.asyncio
async def test_similar_phone_number_is_not_matched(clinic):
    chat = Chat()
    chat.say("show my appointments")
    assert "phone number or email" in chat.say("+1 212 555 1234")["response"]
    assert "don't have any appointments" in chat.say("(415) 555-1234")["response"]


@pytest.mark.asyncio
async def test_phone_number_containing_911_is_not_an_emergency(clinic):
    assert "emergency" not in Chat().say("my number is 415 559 1122")["response"]
    assert "emergency" in Chat().say("I can\u2019t breathe")["response"]


@pytest.mark.asyncio
async def test_opening_hours_are_answered(clinic):
    assert "Monday: 09:00 AM to 05:00 PM" in Chat().say("what are your opening hours?")["response"]


@pytest.mark.asyncio
async def test_tenant_timezone_column_and_bad_settings(clinic):
    from receptionist.services.tenant_config import load_tenant_config

    (await clinic.get(Tenant, "clinic_001")).timezone = "Asia/Karachi"
    clinic.add(TenantSetting(tenant_id="clinic_001", key="buffer_minutes", value=None))
    clinic.add(TenantSetting(tenant_id="clinic_001", key="max_booking_horizon_days", value="lots"))
    clinic.add(TenantSetting(tenant_id="clinic_001", key="enabled_tools", value="search_faq, list_services"))
    await clinic.commit()
    config = await load_tenant_config(clinic, "clinic_001")
    assert config.timezone == "Asia/Karachi"
    assert config.business_rules["buffer_minutes"] == 0
    assert config.business_rules["max_booking_horizon_days"] == 90
    assert config.enabled_tools == ["search_faq", "list_services"]


@pytest.mark.asyncio
async def test_bad_input_is_rejected_not_a_500(clinic):
    clinic.add(Conversation(id="conv1", tenant_id="clinic_001"))
    await clinic.commit()
    client = TestClient(app, raise_server_exceptions=False)

    def get(path, **params):
        return client.get(f"/api/v1{path}", params=params, headers=HEADERS).status_code

    def post(path, **body):
        return client.post(f"/api/v1{path}", json=body, headers=HEADERS).status_code

    assert get("/availability", service_id="checkup", date="nonsense") == 422
    assert get("/availability", service_id="checkup", date=DAY.isoformat(), timezone="Mars/Base") == 422
    assert get("/availability", service_id="checkup", date=DAY.isoformat()) == 200
    assert get("/appointments", status="nonsense") == 422
    assert get("/appointments", status="confirmed") == 200
    assert get("/analytics") == 200
    assert post("/handoff", conversation_id="conv1", reason="help", priority="nonsense") == 422
    assert post("/handoff", conversation_id="missing", reason="help") == 404
    assert post("/handoff", conversation_id="conv1", reason="help") == 200
    assert post("/chat", message="") == 422
    assert post("/chat", message="hi", customer_id="missing") == 404


# --- configuration --------------------------------------------------------------

@pytest.mark.asyncio
async def test_default_sqlite_database_connects(tmp_path):
    from sqlalchemy.ext.asyncio import create_async_engine

    from receptionist.db.connection import build_connect_args

    settings = Settings(_env_file=None, tidb_host="", database_url=f"sqlite+aiosqlite:///{tmp_path / 'a.db'}")
    engine = create_async_engine(settings.database_url_async, connect_args=build_connect_args(settings))
    async with engine.connect() as conn:
        assert (await conn.execute(text("select 1"))).scalar() == 1
    await engine.dispose()


def test_database_url_edge_cases():
    from sqlalchemy import make_url

    assert Settings(_env_file=None, tidb_host="", database_url="").database_url_async.startswith("sqlite")
    url = Settings(_env_file=None, tidb_host="db", tidb_user="a.root", tidb_password="p@ss/w:rd#1").database_url_async
    assert make_url(url).password == "p@ss/w:rd#1"
    assert make_url(url).host == "db"


def test_llm_schema_is_accepted_by_strict_mode():
    schema = type_to_response_format_param(LLMIntent)["json_schema"]["schema"]
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == set(schema["properties"])
    assert not any(p.get("type") == "object" for p in schema["properties"].values())


def test_default_secret_key_cannot_sign_tokens_in_production(monkeypatch):
    from fastapi import HTTPException

    from receptionist.api import auth

    settings = Settings(_env_file=None, app_env="production", secret_key="dev-secret-change-me")
    monkeypatch.setattr(auth, "get_settings", lambda: settings)
    with pytest.raises(HTTPException):
        auth.verify_token(auth.create_access_token({"sub": "x", "role": "admin"}))


@pytest.mark.parametrize("number", ["(415) 555-1234", "415-555-1234", "+1 415 555 1234", "0300 1234567", "+923001234567"])
def test_phone_numbers_are_recognised_and_redacted(number):
    from receptionist.llm.classifier import ENTITY_PATTERNS
    from receptionist.utils.pii import redact_pii

    match = re.search(ENTITY_PATTERNS["phone"], f"it is {number}")
    assert match and match.group(1) == number
    assert redact_pii(f"call {number} now") == "call [REDACTED_PHONE] now"


@pytest.mark.parametrize("text", ["2027-03-12", "at 10:30 on 03/12/2027", "4111 1111 1111 1111"])
def test_dates_and_cards_are_not_phone_numbers(text):
    from receptionist.llm.classifier import ENTITY_PATTERNS

    assert not re.search(ENTITY_PATTERNS["phone"], text)

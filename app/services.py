"""Clinic operations shared by the HTTP routes and the front desk assistant.

Every function takes a connection opened with clinic_session(clinic_id), so
row-level security limits it to that one clinic. Nothing here chooses a clinic:
the caller's API key does, before any of this runs."""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class NotFound(Exception):
    """The row does not exist, or belongs to another clinic (RLS hides both the same way)."""


class Invalid(Exception):
    """The request is well formed but cannot be carried out."""


PATIENT_COLUMNS = "id, full_name, phone, email, created_at"

APPOINTMENT_SELECT = (
    "SELECT a.id, a.patient_id, a.starts_at, a.status, a.created_at, r.status AS reminder "
    "FROM appointments a LEFT JOIN reminders r ON r.appointment_id = a.id"
)

STATUSES = ("booked", "completed", "no_show", "cancelled")


# ---- patients --------------------------------------------------------------

def create_patient(conn, clinic_id, full_name, phone=None, email=None):
    return conn.execute(
        f"INSERT INTO patients (clinic_id, full_name, phone, email) "
        f"VALUES (%s, %s, %s, %s) RETURNING {PATIENT_COLUMNS}",
        (clinic_id, full_name, phone, email),
    ).fetchone()


def _like_pattern(text):
    """A LIKE pattern that matches text literally anywhere in a value."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def list_patients(conn, query=None, limit=50, offset=0):
    """All patients, or those whose name or phone contains query (case-insensitive)."""
    if query and query.strip():
        pattern = _like_pattern(query.strip())
        return conn.execute(
            f"SELECT {PATIENT_COLUMNS} FROM patients "
            f"WHERE full_name ILIKE %s OR phone ILIKE %s "
            f"ORDER BY full_name, id LIMIT %s OFFSET %s",
            (pattern, pattern, limit, offset),
        ).fetchall()
    return conn.execute(
        f"SELECT {PATIENT_COLUMNS} FROM patients ORDER BY created_at, id LIMIT %s OFFSET %s",
        (limit, offset),
    ).fetchall()


def get_patient(conn, patient_id):
    row = conn.execute(
        f"SELECT {PATIENT_COLUMNS} FROM patients WHERE id = %s", (patient_id,)
    ).fetchone()
    if row is None:
        raise NotFound("patient not found")
    return row


# ---- appointments ----------------------------------------------------------

def get_appointment(conn, appointment_id):
    row = conn.execute(APPOINTMENT_SELECT + " WHERE a.id = %s", (appointment_id,)).fetchone()
    if row is None:
        raise NotFound("appointment not found")
    return row


def book_appointment(conn, clinic_id, patient_id, starts_at):
    if starts_at.tzinfo is None:
        raise Invalid("starts_at must include a time zone")
    if starts_at <= datetime.now(timezone.utc):
        raise Invalid("starts_at must be in the future")
    # Row-level security hides other clinics' patients, so they look missing.
    patient = conn.execute("SELECT email FROM patients WHERE id = %s", (patient_id,)).fetchone()
    if patient is None:
        raise NotFound("patient not found")
    appointment = conn.execute(
        "INSERT INTO appointments (clinic_id, patient_id, starts_at) VALUES (%s, %s, %s) "
        "RETURNING id",
        (clinic_id, patient_id, starts_at),
    ).fetchone()
    if patient["email"]:
        # Remind 24 hours before, or straight away when the visit is sooner than that.
        conn.execute(
            "INSERT INTO reminders (appointment_id, clinic_id, remind_at) "
            "VALUES (%s, %s, GREATEST(%s::timestamptz - interval '24 hours', now()))",
            (appointment["id"], clinic_id, starts_at),
        )
    return get_appointment(conn, appointment["id"])


def list_appointments(conn, starts_after=None, starts_before=None, status=None,
                      patient_id=None, limit=50, offset=0):
    where, params = [], []
    if starts_after:
        where.append("a.starts_at >= %s")
        params.append(starts_after)
    if starts_before:
        where.append("a.starts_at < %s")
        params.append(starts_before)
    if status:
        where.append("a.status = %s")
        params.append(status)
    if patient_id:
        where.append("a.patient_id = %s")
        params.append(patient_id)
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    return conn.execute(
        APPOINTMENT_SELECT + clause + " ORDER BY a.starts_at, a.id LIMIT %s OFFSET %s",
        (*params, limit, offset),
    ).fetchall()


def set_appointment_status(conn, appointment_id, status):
    updated = conn.execute(
        "UPDATE appointments SET status = %s WHERE id = %s RETURNING id",
        (status, appointment_id),
    ).fetchone()
    if updated is None:
        raise NotFound("appointment not found")
    if status != "booked":
        # No reminder for a visit that is cancelled, done or missed.
        conn.execute(
            "UPDATE reminders SET status = 'cancelled' "
            "WHERE appointment_id = %s AND status <> 'cancelled'",
            (appointment_id,),
        )
    return get_appointment(conn, appointment_id)


def reschedule_appointment(conn, clinic_id, appointment_id, new_starts_at):
    """Move a booked visit: cancel it and book the same patient at the new time,
    in one transaction. The dispatcher already removes the old reminder's schedule
    when its reminder is cancelled, so no reminder logic changes."""
    old = conn.execute(
        "SELECT patient_id, status FROM appointments WHERE id = %s FOR UPDATE",
        (appointment_id,),
    ).fetchone()
    if old is None:
        raise NotFound("appointment not found")
    if old["status"] != "booked":
        raise Invalid(f"only a booked appointment can be rescheduled (this one is {old['status']})")
    set_appointment_status(conn, appointment_id, "cancelled")
    return book_appointment(conn, clinic_id, old["patient_id"], new_starts_at)


# ---- clinic settings and free slots ----------------------------------------

DEFAULT_SETTINGS = {
    "timezone": "UTC",
    "opens_at": time(9, 0),
    "closes_at": time(17, 0),
    "slot_minutes": 15,
    "open_days": [1, 2, 3, 4, 5],  # ISO weekdays, Monday is 1
}


def check_timezone(name):
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise Invalid(f"unknown time zone: {name}")


def get_settings(conn):
    row = conn.execute(
        "SELECT timezone, opens_at, closes_at, slot_minutes, open_days FROM clinic_settings"
    ).fetchone()
    return dict(row) if row else dict(DEFAULT_SETTINGS)


def save_settings(conn, clinic_id, settings):
    check_timezone(settings["timezone"])
    if settings["closes_at"] <= settings["opens_at"]:
        raise Invalid("closes_at must be later than opens_at")
    days = sorted(set(settings["open_days"]))
    if not days or any(d < 1 or d > 7 for d in days):
        raise Invalid("open_days must hold ISO weekdays from 1 (Monday) to 7 (Sunday)")
    conn.execute(
        "INSERT INTO clinic_settings (clinic_id, timezone, opens_at, closes_at, slot_minutes, open_days) "
        "VALUES (%s, %s, %s, %s, %s, %s) "
        "ON CONFLICT (clinic_id) DO UPDATE SET timezone = EXCLUDED.timezone, "
        "opens_at = EXCLUDED.opens_at, closes_at = EXCLUDED.closes_at, "
        "slot_minutes = EXCLUDED.slot_minutes, open_days = EXCLUDED.open_days, updated_at = now()",
        (clinic_id, settings["timezone"], settings["opens_at"], settings["closes_at"],
         settings["slot_minutes"], days),
    )
    return get_settings(conn)


PARTS_OF_DAY = {
    "morning": (time(0, 0), time(12, 0)),
    "afternoon": (time(12, 0), time(17, 0)),
    "evening": (time(17, 0), time(23, 59, 59)),
}

MAX_SLOT_DAYS = 31


@dataclass
class Slot:
    starts_at: datetime
    ends_at: datetime


def free_slots(conn, date_from, date_to, part_of_day=None, limit=50, now=None):
    """Open slots between two local dates (inclusive), in the clinic's time zone.

    A booked appointment is taken to last one slot. Slots in the past, outside opening
    hours, on closed days, or overlapping a booked appointment are left out."""
    if date_to < date_from:
        raise Invalid("date_to must not be before date_from")
    if (date_to - date_from).days >= MAX_SLOT_DAYS:
        raise Invalid(f"ask for at most {MAX_SLOT_DAYS} days at a time")
    if part_of_day is not None and part_of_day not in PARTS_OF_DAY:
        raise Invalid("part_of_day must be morning, afternoon or evening")

    settings = get_settings(conn)
    zone = check_timezone(settings["timezone"])
    length = timedelta(minutes=settings["slot_minutes"])
    now = now or datetime.now(timezone.utc)

    window_start = datetime.combine(date_from, time(0, 0), zone)
    window_end = datetime.combine(date_to + timedelta(days=1), time(0, 0), zone)
    busy = [
        row["starts_at"]
        for row in conn.execute(
            "SELECT starts_at FROM appointments WHERE status = 'booked' "
            "AND starts_at > %s AND starts_at < %s",
            (window_start - length, window_end),
        ).fetchall()
    ]

    slots = []
    day = date_from
    while day <= date_to and len(slots) < limit:
        if day.isoweekday() in settings["open_days"]:
            opens = datetime.combine(day, settings["opens_at"], zone)
            closes = datetime.combine(day, settings["closes_at"], zone)
            if part_of_day:
                lo, hi = PARTS_OF_DAY[part_of_day]
                opens = max(opens, datetime.combine(day, lo, zone))
                closes = min(closes, datetime.combine(day, hi, zone))
            start = opens
            while start + length <= closes and len(slots) < limit:
                end = start + length
                taken = any(b < end and start < b + length for b in busy)
                if start > now and not taken:
                    slots.append(Slot(start, end))
                start = end
        day += timedelta(days=1)
    return slots


def local_today(conn):
    """Today's date where the clinic is."""
    return datetime.now(check_timezone(get_settings(conn)["timezone"])).date()


def parse_date(value):
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise Invalid(f"not a date (expected YYYY-MM-DD): {value}")

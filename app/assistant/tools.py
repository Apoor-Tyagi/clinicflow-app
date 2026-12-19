"""What the assistant may do: read tools, and propose tools that only write a
pending row to assistant_actions.

Every tool runs inside clinic_session for the clinic whose API key made the request,
so row-level security bounds the model exactly as it bounds the API. The model never
names a clinic. Its arguments are untrusted input and are validated here.

Times are given to and taken from the model in the clinic's local time zone, which
is easier for it to get right than UTC offsets."""
import json
from datetime import date, datetime, timedelta, timezone
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, ValidationError

from app import services
from app.db import clinic_session

EMAIL_PATTERN = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"


class ToolError(Exception):
    """Told back to the model as a failed tool call, so it can correct itself."""


# ---- time helpers ----------------------------------------------------------

def clinic_zone(conn):
    return services.check_timezone(services.get_settings(conn)["timezone"])


def to_local(dt, zone):
    return dt.astimezone(zone).strftime("%Y-%m-%dT%H:%M")


def human_time(dt, zone):
    return dt.astimezone(zone).strftime("%a %d %b %Y at %H:%M")


def parse_local(value, zone):
    """A time from the model: local wall time in the clinic's zone, or with an offset."""
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise ToolError(f"not a date and time (expected YYYY-MM-DDTHH:MM): {value}")
    return dt.replace(tzinfo=zone) if dt.tzinfo is None else dt


def local_day_bounds(day, zone):
    start = datetime.combine(day, datetime.min.time(), zone)
    return start, datetime.combine(day + timedelta(days=1), datetime.min.time(), zone)


# ---- tool inputs (also the JSON schema the model sees) ---------------------

class SearchPatients(BaseModel):
    query: str = Field(min_length=1, max_length=100,
                       description="Part of the patient's name or phone number")


class ListAppointments(BaseModel):
    date_from: date = Field(description="First local date, YYYY-MM-DD")
    date_to: date = Field(description="Last local date, YYYY-MM-DD (inclusive)")
    patient_id: UUID | None = Field(None, description="Only this patient's visits")
    status: Literal["booked", "completed", "no_show", "cancelled"] | None = None


class FindFreeSlots(BaseModel):
    date_from: date = Field(description="First local date, YYYY-MM-DD")
    date_to: date = Field(description="Last local date, YYYY-MM-DD (inclusive)")
    part_of_day: Literal["morning", "afternoon", "evening"] | None = None


class ProposeBooking(BaseModel):
    patient_id: UUID = Field(description="From search_patients; never guessed")
    starts_at: str = Field(description="Local time at the clinic, YYYY-MM-DDTHH:MM")


class ProposeCancel(BaseModel):
    appointment_id: UUID = Field(description="From list_appointments")


class ProposeReschedule(BaseModel):
    appointment_id: UUID = Field(description="From list_appointments")
    starts_at: str = Field(description="New local time at the clinic, YYYY-MM-DDTHH:MM")


class ProposeNewPatient(BaseModel):
    full_name: str = Field(min_length=1, max_length=200)
    phone: str | None = Field(None, max_length=40)
    email: str | None = Field(None, max_length=254, pattern=EMAIL_PATTERN)


# ---- read tools ------------------------------------------------------------

def search_patients(conn, clinic_id, args):
    rows = services.list_patients(conn, args.query, limit=10)
    # Only what the front desk needs to tell patients apart. The email address stays out.
    return {"patients": [
        {"patient_id": str(r["id"]), "full_name": r["full_name"], "phone": r["phone"],
         "has_email": bool(r["email"])}
        for r in rows
    ]}


def list_appointments(conn, clinic_id, args):
    if args.date_to < args.date_from or (args.date_to - args.date_from).days > 31:
        raise ToolError("date range must run forwards and cover at most 31 days")
    zone = clinic_zone(conn)
    start, _ = local_day_bounds(args.date_from, zone)
    _, end = local_day_bounds(args.date_to, zone)
    rows = services.list_appointments(conn, start, end, args.status, args.patient_id, limit=50)
    names = {}
    if rows:
        names = {r["id"]: r["full_name"] for r in conn.execute(
            "SELECT id, full_name FROM patients WHERE id = ANY(%s)",
            ([r["patient_id"] for r in rows],)).fetchall()}
    return {"appointments": [
        {"appointment_id": str(r["id"]), "patient_id": str(r["patient_id"]),
         "patient_name": names.get(r["patient_id"]), "starts_at": to_local(r["starts_at"], zone),
         "status": r["status"], "reminder": r["reminder"]}
        for r in rows
    ]}


def find_free_slots(conn, clinic_id, args):
    zone = clinic_zone(conn)
    slots = services.free_slots(conn, args.date_from, args.date_to, args.part_of_day, limit=20)
    return {"free_slots": [to_local(s.starts_at, zone) for s in slots]}


# ---- propose tools ---------------------------------------------------------

def _overlap_note(conn, starts_at, ignore_id=None):
    settings = services.get_settings(conn)
    zone = services.check_timezone(settings["timezone"])
    length = timedelta(minutes=settings["slot_minutes"])
    notes = []
    clash = conn.execute(
        "SELECT count(*) AS n FROM appointments WHERE status = 'booked' "
        "AND starts_at > %s AND starts_at < %s AND id IS DISTINCT FROM %s",
        (starts_at - length, starts_at + length, ignore_id),
    ).fetchone()["n"]
    if clash:
        notes.append("overlaps another booking")
    local = starts_at.astimezone(zone)
    if (local.isoweekday() not in settings["open_days"]
            or not settings["opens_at"] <= local.time() < settings["closes_at"]):
        notes.append("outside opening hours")
    return f" ({', '.join(notes)})" if notes else ""


def _check_future(starts_at):
    if starts_at <= datetime.now(timezone.utc):
        raise ToolError("that time is in the past")


def _propose(conn, clinic_id, kind, payload, summary):
    row = conn.execute(
        "INSERT INTO assistant_actions (clinic_id, kind, payload, summary) "
        "VALUES (%s, %s, %s, %s) RETURNING id, expires_at",
        (clinic_id, kind, json.dumps(payload), summary),
    ).fetchone()
    return {"proposal_id": str(row["id"]), "summary": summary,
            "note": "Shown to staff with a Confirm button. Nothing has changed yet."}


def propose_booking(conn, clinic_id, args):
    zone = clinic_zone(conn)
    starts_at = parse_local(args.starts_at, zone)
    _check_future(starts_at)
    patient = services.get_patient(conn, args.patient_id)
    summary = (f"Book {patient['full_name']} on {human_time(starts_at, zone)}"
               f"{_overlap_note(conn, starts_at)}")
    return _propose(conn, clinic_id, "book",
                    {"patient_id": str(args.patient_id), "starts_at": starts_at.isoformat()},
                    summary)


def _booked_appointment(conn, appointment_id):
    appointment = services.get_appointment(conn, appointment_id)
    if appointment["status"] != "booked":
        raise ToolError(f"that appointment is {appointment['status']}, not booked")
    patient = services.get_patient(conn, appointment["patient_id"])
    return appointment, patient


def propose_cancel(conn, clinic_id, args):
    zone = clinic_zone(conn)
    appointment, patient = _booked_appointment(conn, args.appointment_id)
    summary = f"Cancel {patient['full_name']}'s visit on {human_time(appointment['starts_at'], zone)}"
    return _propose(conn, clinic_id, "cancel", {"appointment_id": str(args.appointment_id)}, summary)


def propose_reschedule(conn, clinic_id, args):
    zone = clinic_zone(conn)
    starts_at = parse_local(args.starts_at, zone)
    _check_future(starts_at)
    appointment, patient = _booked_appointment(conn, args.appointment_id)
    summary = (f"Move {patient['full_name']} from {human_time(appointment['starts_at'], zone)} "
               f"to {human_time(starts_at, zone)}"
               f"{_overlap_note(conn, starts_at, ignore_id=args.appointment_id)}")
    return _propose(conn, clinic_id, "reschedule",
                    {"appointment_id": str(args.appointment_id),
                     "starts_at": starts_at.isoformat()}, summary)


def propose_new_patient(conn, clinic_id, args):
    contact = ", ".join(x for x in (args.phone, args.email) if x)
    summary = f"Add patient {args.full_name}" + (f" ({contact})" if contact else "")
    return _propose(conn, clinic_id, "new_patient", args.model_dump(), summary)


# ---- registry --------------------------------------------------------------

TOOLS = {
    "search_patients": (SearchPatients, search_patients,
                        "Find patients by part of their name or phone number."),
    "list_appointments": (ListAppointments, list_appointments,
                          "List appointments between two local dates, optionally for one "
                          "patient or one status."),
    "find_free_slots": (FindFreeSlots, find_free_slots,
                        "Open appointment slots between two local dates, within opening hours."),
    "propose_booking": (ProposeBooking, propose_booking,
                        "Propose booking a patient at a local time. Staff must confirm it."),
    "propose_cancel": (ProposeCancel, propose_cancel,
                       "Propose cancelling a booked appointment. Staff must confirm it."),
    "propose_reschedule": (ProposeReschedule, propose_reschedule,
                           "Propose moving a booked appointment to a new local time. "
                           "Staff must confirm it."),
    "propose_new_patient": (ProposeNewPatient, propose_new_patient,
                            "Propose adding a new patient. Staff must confirm it. Once confirmed, "
                            "the patient can be found with search_patients."),
}


def tool_specs():
    specs = []
    for name, (model, _, description) in TOOLS.items():
        schema = model.model_json_schema()
        schema.pop("title", None)
        specs.append({"name": name, "description": description, "inputSchema": {"json": schema}})
    return specs


def run_tool(clinic_id, name, raw_args):
    """Run one tool for one clinic. Returns (ok, result) where result is JSON-ready."""
    if name not in TOOLS:
        return False, {"error": f"unknown tool: {name}"}
    model, handler, _ = TOOLS[name]
    try:
        args = model.model_validate(raw_args if isinstance(raw_args, dict) else {})
    except ValidationError as exc:
        problems = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())
        return False, {"error": f"invalid arguments: {problems}"}
    try:
        with clinic_session(clinic_id) as conn:
            return True, handler(conn, clinic_id, args)
    except (ToolError, services.Invalid, services.NotFound) as exc:
        return False, {"error": str(exc)}


# ---- staff decisions on proposals ------------------------------------------

class ActionGone(Exception):
    """The proposal was already decided, or it expired."""


def confirm_action(conn, clinic_id, action_id):
    """Carry out a pending proposal with the normal service code. Runs once: the row is
    locked and must still be pending, so a double click cannot book twice."""
    action = conn.execute(
        "SELECT id, kind, payload, status, expires_at < now() AS expired "
        "FROM assistant_actions WHERE id = %s FOR UPDATE", (action_id,),
    ).fetchone()
    if action is None:
        raise services.NotFound("proposal not found")
    if action["status"] != "pending":
        raise ActionGone(f"this proposal is already {action['status']}")
    if action["expired"]:
        raise ActionGone("this proposal has expired; ask the assistant again")
    p = action["payload"]
    if action["kind"] == "book":
        result = services.book_appointment(conn, clinic_id, UUID(p["patient_id"]),
                                           datetime.fromisoformat(p["starts_at"]))
    elif action["kind"] == "cancel":
        result = services.set_appointment_status(conn, UUID(p["appointment_id"]), "cancelled")
    elif action["kind"] == "reschedule":
        result = services.reschedule_appointment(conn, clinic_id, UUID(p["appointment_id"]),
                                                 datetime.fromisoformat(p["starts_at"]))
    else:
        result = services.create_patient(conn, clinic_id, p["full_name"], p.get("phone"),
                                         p.get("email"))
    conn.execute(
        "UPDATE assistant_actions SET status = 'done', result_id = %s, decided_at = now() "
        "WHERE id = %s", (result["id"], action_id),
    )
    return action["kind"], result


def dismiss_action(conn, action_id):
    row = conn.execute(
        "UPDATE assistant_actions SET status = 'dismissed', decided_at = now() "
        "WHERE id = %s AND status = 'pending' RETURNING id", (action_id,),
    ).fetchone()
    if row is None:
        if conn.execute("SELECT 1 FROM assistant_actions WHERE id = %s",
                        (action_id,)).fetchone() is None:
            raise services.NotFound("proposal not found")
        raise ActionGone("this proposal was already decided")

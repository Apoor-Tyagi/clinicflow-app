"""Clinic API: patients and appointments for one clinic at a time.

The clinic comes from the API key, never from the request body, and the database
enforces the boundary again with row-level security."""
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field, field_validator

from app import services
from app.auth import current_clinic, hash_key, new_api_key, require_admin
from app.db import clinic_session, connect

router = APIRouter(prefix="/api/v1")

EMAIL_PATTERN = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"


# ---- models ----------------------------------------------------------------

class ClinicIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)


class ClinicCreated(BaseModel):
    id: UUID
    name: str
    api_key: str  # shown once, only its hash is stored


class PatientIn(BaseModel):
    full_name: str = Field(min_length=1, max_length=200)
    phone: str | None = Field(default=None, max_length=40)
    email: str | None = Field(default=None, max_length=254, pattern=EMAIL_PATTERN)


class PatientOut(BaseModel):
    id: UUID
    full_name: str
    phone: str | None
    email: str | None
    created_at: datetime


def must_have_timezone(value):
    if value.tzinfo is None:
        raise ValueError("starts_at must include a time zone, for example 2026-12-01T10:00:00+05:30")
    return value


class AppointmentIn(BaseModel):
    patient_id: UUID
    starts_at: datetime

    _starts_at_has_timezone = field_validator("starts_at")(must_have_timezone)


class AppointmentPatch(BaseModel):
    status: Literal["booked", "completed", "no_show", "cancelled"]


class AppointmentMove(BaseModel):
    starts_at: datetime

    _starts_at_has_timezone = field_validator("starts_at")(must_have_timezone)


class AppointmentOut(BaseModel):
    id: UUID
    patient_id: UUID
    starts_at: datetime
    status: str
    reminder: str | None = None  # pending, scheduled, cancelled, or None when no reminder applies
    created_at: datetime


class SettingsIn(BaseModel):
    timezone: str = Field(min_length=1, max_length=64, examples=["Asia/Kolkata"])
    opens_at: time = Field(examples=["09:00"])
    closes_at: time = Field(examples=["17:00"])
    slot_minutes: int = Field(ge=5, le=240)
    open_days: list[int] = Field(min_length=1, max_length=7, examples=[[1, 2, 3, 4, 5, 6]])


class SettingsOut(SettingsIn):
    pass


class SlotOut(BaseModel):
    starts_at: datetime
    ends_at: datetime


@contextmanager
def clinic_call(clinic_id):
    """clinic_session, with service errors turned into HTTP answers."""
    try:
        with clinic_session(clinic_id) as conn:
            yield conn
    except services.NotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    except services.Invalid as exc:
        raise HTTPException(422, str(exc))


# ---- admin -----------------------------------------------------------------

@router.post("/admin/clinics", status_code=status.HTTP_201_CREATED,
             response_model=ClinicCreated, dependencies=[Depends(require_admin)])
def create_clinic(body: ClinicIn):
    api_key = new_api_key()
    with connect() as conn:
        row = conn.execute(
            "SELECT create_clinic(%s, %s) AS id", (body.name, hash_key(api_key))
        ).fetchone()
    return {"id": row["id"], "name": body.name, "api_key": api_key}


# ---- patients --------------------------------------------------------------

@router.post("/patients", status_code=status.HTTP_201_CREATED, response_model=PatientOut)
def create_patient(body: PatientIn, clinic_id: UUID = Depends(current_clinic)):
    with clinic_call(clinic_id) as conn:
        return services.create_patient(conn, clinic_id, body.full_name, body.phone, body.email)


@router.get("/patients", response_model=list[PatientOut])
def list_patients(q: str | None = Query(None, max_length=100,
                                        description="Part of a name or phone number"),
                  limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                  clinic_id: UUID = Depends(current_clinic)):
    with clinic_call(clinic_id) as conn:
        return services.list_patients(conn, q, limit, offset)


@router.get("/patients/{patient_id}", response_model=PatientOut)
def get_patient(patient_id: UUID, clinic_id: UUID = Depends(current_clinic)):
    with clinic_call(clinic_id) as conn:
        return services.get_patient(conn, patient_id)


# ---- appointments ----------------------------------------------------------

@router.post("/appointments", status_code=status.HTTP_201_CREATED, response_model=AppointmentOut)
def book_appointment(body: AppointmentIn, clinic_id: UUID = Depends(current_clinic)):
    with clinic_call(clinic_id) as conn:
        return services.book_appointment(conn, clinic_id, body.patient_id, body.starts_at)


@router.get("/appointments", response_model=list[AppointmentOut])
def list_appointments(
    starts_after: datetime | None = None,
    starts_before: datetime | None = None,
    status_filter: Literal["booked", "completed", "no_show", "cancelled"] | None = Query(
        None, alias="status"),
    patient_id: UUID | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    clinic_id: UUID = Depends(current_clinic),
):
    with clinic_call(clinic_id) as conn:
        return services.list_appointments(conn, starts_after, starts_before, status_filter,
                                          patient_id, limit, offset)


@router.get("/appointments/{appointment_id}", response_model=AppointmentOut)
def get_appointment(appointment_id: UUID, clinic_id: UUID = Depends(current_clinic)):
    with clinic_call(clinic_id) as conn:
        return services.get_appointment(conn, appointment_id)


@router.patch("/appointments/{appointment_id}", response_model=AppointmentOut)
def update_appointment(appointment_id: UUID, body: AppointmentPatch,
                       clinic_id: UUID = Depends(current_clinic)):
    with clinic_call(clinic_id) as conn:
        return services.set_appointment_status(conn, appointment_id, body.status)


@router.post("/appointments/{appointment_id}/reschedule", status_code=status.HTTP_201_CREATED,
             response_model=AppointmentOut)
def reschedule_appointment(appointment_id: UUID, body: AppointmentMove,
                           clinic_id: UUID = Depends(current_clinic)):
    """Cancel a booked visit and book the same patient at the new time, together.
    Answers with the new appointment."""
    with clinic_call(clinic_id) as conn:
        return services.reschedule_appointment(conn, clinic_id, appointment_id, body.starts_at)


# ---- settings and free slots -----------------------------------------------

@router.get("/settings", response_model=SettingsOut)
def get_settings(clinic_id: UUID = Depends(current_clinic)):
    with clinic_call(clinic_id) as conn:
        return services.get_settings(conn)


@router.put("/settings", response_model=SettingsOut)
def put_settings(body: SettingsIn, clinic_id: UUID = Depends(current_clinic)):
    with clinic_call(clinic_id) as conn:
        return services.save_settings(conn, clinic_id, body.model_dump())


@router.get("/slots", response_model=list[SlotOut])
def list_free_slots(
    date_from: date | None = Query(None, description="First local date, default today"),
    date_to: date | None = Query(None, description="Last local date, default date_from + 6 days"),
    part_of_day: Literal["morning", "afternoon", "evening"] | None = None,
    limit: int = Query(50, ge=1, le=200),
    clinic_id: UUID = Depends(current_clinic),
):
    with clinic_call(clinic_id) as conn:
        first = date_from or services.local_today(conn)
        last = date_to or (first + timedelta(days=6))
        return [vars(s) for s in services.free_slots(conn, first, last, part_of_day, limit)]

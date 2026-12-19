"""Patient search, clinic settings, free slots and rescheduling."""
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import psycopg

from tests.conftest import ADMIN_URL, in_days, needs_db

pytestmark = needs_db

IST = ZoneInfo("Asia/Kolkata")
HOURS = {"timezone": "Asia/Kolkata", "opens_at": "09:00", "closes_at": "11:00",
         "slot_minutes": 30, "open_days": [1, 2, 3, 4, 5]}


def a_monday_ahead():
    """A Monday at least two weeks away, so no slot on it is in the past."""
    day = date.today() + timedelta(days=14)
    return day + timedelta(days=(7 - day.weekday()) % 7)


def add_patient(client, headers, name="Alice", email="alice@example.com", phone=None):
    response = client.post("/api/v1/patients", headers=headers,
                           json={"full_name": name, "email": email, "phone": phone})
    assert response.status_code == 201
    return response.json()


def book(client, headers, patient_id, starts_at):
    return client.post("/api/v1/appointments", headers=headers,
                       json={"patient_id": patient_id, "starts_at": starts_at})


# ---- patient search --------------------------------------------------------

def test_patients_can_be_searched_by_name_or_phone(client, make_clinic):
    _, headers = make_clinic("Clinic A")
    ravi = add_patient(client, headers, "Ravi Sharma", phone="+91 98100 12345")
    add_patient(client, headers, "Anita Rao")

    def names(q):
        found = client.get("/api/v1/patients", headers=headers, params={"q": q}).json()
        return [p["full_name"] for p in found]

    assert names("ravi") == ["Ravi Sharma"]
    assert names("SHARMA") == ["Ravi Sharma"]
    assert names("98100") == ["Ravi Sharma"]
    assert names("nobody") == []
    assert sorted(names("a")) == ["Anita Rao", "Ravi Sharma"]
    assert client.get(f"/api/v1/patients/{ravi['id']}", headers=headers).status_code == 200


def test_search_wildcards_are_taken_literally(client, make_clinic):
    _, headers = make_clinic("Clinic A")
    add_patient(client, headers, "Ravi Sharma")
    for q in ("%", "_", "\\"):
        assert client.get("/api/v1/patients", headers=headers, params={"q": q}).json() == []


def test_search_never_finds_another_clinics_patients(client, make_clinic):
    _, headers_a = make_clinic("Clinic A")
    _, headers_b = make_clinic("Clinic B")
    add_patient(client, headers_a, "Ravi Sharma")
    assert client.get("/api/v1/patients", headers=headers_b, params={"q": "Ravi"}).json() == []


# ---- settings --------------------------------------------------------------

def test_a_new_clinic_has_default_settings(client, make_clinic):
    _, headers = make_clinic("Clinic A")
    settings = client.get("/api/v1/settings", headers=headers).json()
    assert settings == {"timezone": "UTC", "opens_at": "09:00:00", "closes_at": "17:00:00",
                        "slot_minutes": 15, "open_days": [1, 2, 3, 4, 5]}


def test_settings_are_saved_and_read_back(client, make_clinic):
    _, headers = make_clinic("Clinic A")
    response = client.put("/api/v1/settings", headers=headers, json=HOURS)
    assert response.status_code == 200
    again = client.put("/api/v1/settings", headers=headers, json={**HOURS, "slot_minutes": 20})
    assert again.status_code == 200
    settings = client.get("/api/v1/settings", headers=headers).json()
    assert settings["timezone"] == "Asia/Kolkata" and settings["slot_minutes"] == 20


def test_bad_settings_are_rejected(client, make_clinic):
    _, headers = make_clinic("Clinic A")
    for bad in ({"timezone": "Mars/Olympus"}, {"closes_at": "08:00"}, {"open_days": [0]},
                {"open_days": [8]}, {"open_days": []}, {"slot_minutes": 1}):
        response = client.put("/api/v1/settings", headers=headers, json={**HOURS, **bad})
        assert response.status_code == 422, bad


def test_settings_are_per_clinic(client, make_clinic):
    _, headers_a = make_clinic("Clinic A")
    _, headers_b = make_clinic("Clinic B")
    client.put("/api/v1/settings", headers=headers_a, json=HOURS)
    assert client.get("/api/v1/settings", headers=headers_b).json()["timezone"] == "UTC"


# ---- free slots ------------------------------------------------------------

def slot_times(client, headers, **params):
    response = client.get("/api/v1/slots", headers=headers, params=params)
    assert response.status_code == 200, response.text
    return [datetime.fromisoformat(s["starts_at"]).astimezone(IST).strftime("%H:%M")
            for s in response.json()]


def test_free_slots_follow_opening_hours_and_skip_bookings(client, make_clinic):
    _, headers = make_clinic("Clinic A")
    client.put("/api/v1/settings", headers=headers, json=HOURS)
    monday = a_monday_ahead()
    day = {"date_from": monday.isoformat(), "date_to": monday.isoformat()}

    assert slot_times(client, headers, **day) == ["09:00", "09:30", "10:00", "10:30"]

    patient = add_patient(client, headers)
    taken = datetime.combine(monday, datetime.min.time(), IST).replace(hour=9, minute=30)
    assert book(client, headers, patient["id"], taken.isoformat()).status_code == 201
    assert slot_times(client, headers, **day) == ["09:00", "10:00", "10:30"]

    # A booking off the grid blocks every slot it overlaps.
    odd = taken.replace(hour=10, minute=15)
    assert book(client, headers, patient["id"], odd.isoformat()).status_code == 201
    assert slot_times(client, headers, **day) == ["09:00"]


def test_cancelled_visits_free_their_slot(client, make_clinic):
    _, headers = make_clinic("Clinic A")
    client.put("/api/v1/settings", headers=headers, json=HOURS)
    monday = a_monday_ahead()
    patient = add_patient(client, headers)
    at = datetime.combine(monday, datetime.min.time(), IST).replace(hour=9)
    appointment = book(client, headers, patient["id"], at.isoformat()).json()
    client.patch(f"/api/v1/appointments/{appointment['id']}", headers=headers,
                 json={"status": "cancelled"})
    day = {"date_from": monday.isoformat(), "date_to": monday.isoformat()}
    assert slot_times(client, headers, **day)[0] == "09:00"


def test_free_slots_skip_closed_days_and_filter_by_part_of_day(client, make_clinic):
    _, headers = make_clinic("Clinic A")
    client.put("/api/v1/settings", headers=headers,
               json={**HOURS, "opens_at": "09:00", "closes_at": "18:00", "slot_minutes": 60})
    monday = a_monday_ahead()
    sunday = monday - timedelta(days=1)
    assert slot_times(client, headers, date_from=sunday.isoformat(),
                      date_to=sunday.isoformat()) == []
    afternoon = slot_times(client, headers, date_from=monday.isoformat(),
                           date_to=monday.isoformat(), part_of_day="afternoon")
    assert afternoon == ["12:00", "13:00", "14:00", "15:00", "16:00"]
    evening = slot_times(client, headers, date_from=monday.isoformat(),
                         date_to=monday.isoformat(), part_of_day="evening")
    assert evening == ["17:00"]


def test_other_clinics_bookings_do_not_block_slots(client, make_clinic):
    _, headers_a = make_clinic("Clinic A")
    _, headers_b = make_clinic("Clinic B")
    for headers in (headers_a, headers_b):
        client.put("/api/v1/settings", headers=headers, json=HOURS)
    monday = a_monday_ahead()
    patient_b = add_patient(client, headers_b, "Bob")
    at = datetime.combine(monday, datetime.min.time(), IST).replace(hour=9)
    book(client, headers_b, patient_b["id"], at.isoformat())
    day = {"date_from": monday.isoformat(), "date_to": monday.isoformat()}
    assert slot_times(client, headers_a, **day)[0] == "09:00"


def test_slot_requests_are_bounded(client, make_clinic):
    _, headers = make_clinic("Clinic A")
    today = date.today()
    backwards = client.get("/api/v1/slots", headers=headers, params={
        "date_from": today.isoformat(), "date_to": (today - timedelta(days=1)).isoformat()})
    too_long = client.get("/api/v1/slots", headers=headers, params={
        "date_from": today.isoformat(), "date_to": (today + timedelta(days=60)).isoformat()})
    assert backwards.status_code == 422 and too_long.status_code == 422
    assert client.get("/api/v1/slots", headers=headers).status_code == 200


# ---- reschedule ------------------------------------------------------------

def test_reschedule_cancels_the_old_visit_and_books_the_new_one(client, make_clinic):
    _, headers = make_clinic("Clinic A")
    patient = add_patient(client, headers)
    old = book(client, headers, patient["id"], in_days(3)).json()
    response = client.post(f"/api/v1/appointments/{old['id']}/reschedule", headers=headers,
                           json={"starts_at": in_days(5)})
    assert response.status_code == 201
    new = response.json()
    assert new["id"] != old["id"] and new["patient_id"] == patient["id"]
    assert new["status"] == "booked" and new["reminder"] == "pending"
    old_now = client.get(f"/api/v1/appointments/{old['id']}", headers=headers).json()
    assert old_now["status"] == "cancelled" and old_now["reminder"] == "cancelled"


def test_a_failed_reschedule_changes_nothing(client, make_clinic):
    _, headers = make_clinic("Clinic A")
    patient = add_patient(client, headers)
    old = book(client, headers, patient["id"], in_days(3)).json()
    past = client.post(f"/api/v1/appointments/{old['id']}/reschedule", headers=headers,
                       json={"starts_at": in_days(-1)})
    assert past.status_code == 422
    # The cancel ran before the booking failed; the rollback must undo it.
    still = client.get(f"/api/v1/appointments/{old['id']}", headers=headers).json()
    assert still["status"] == "booked" and still["reminder"] == "pending"
    assert len(client.get("/api/v1/appointments", headers=headers).json()) == 1


def test_only_booked_visits_can_be_rescheduled(client, make_clinic):
    _, headers = make_clinic("Clinic A")
    patient = add_patient(client, headers)
    old = book(client, headers, patient["id"], in_days(3)).json()
    client.patch(f"/api/v1/appointments/{old['id']}", headers=headers, json={"status": "cancelled"})
    response = client.post(f"/api/v1/appointments/{old['id']}/reschedule", headers=headers,
                           json={"starts_at": in_days(5)})
    assert response.status_code == 422


def test_reschedule_needs_a_time_zone(client, make_clinic):
    _, headers = make_clinic("Clinic A")
    patient = add_patient(client, headers)
    old = book(client, headers, patient["id"], in_days(3)).json()
    response = client.post(f"/api/v1/appointments/{old['id']}/reschedule", headers=headers,
                           json={"starts_at": "2030-01-01T10:00:00"})
    assert response.status_code == 422


def test_another_clinic_cannot_reschedule(client, make_clinic):
    _, headers_a = make_clinic("Clinic A")
    _, headers_b = make_clinic("Clinic B")
    patient = add_patient(client, headers_a)
    old = book(client, headers_a, patient["id"], in_days(3)).json()
    response = client.post(f"/api/v1/appointments/{old['id']}/reschedule", headers=headers_b,
                           json={"starts_at": in_days(5)})
    assert response.status_code == 404
    with psycopg.connect(ADMIN_URL) as admin:
        count = admin.execute("SELECT count(*) FROM appointments WHERE patient_id = %s",
                              (patient["id"],)).fetchone()[0]
    assert count == 1
    assert client.get(f"/api/v1/appointments/{old['id']}",
                      headers=headers_a).json()["status"] == "booked"


def test_appointments_can_be_filtered_by_patient(client, make_clinic):
    _, headers = make_clinic("Clinic A")
    alice = add_patient(client, headers)
    bob = add_patient(client, headers, "Bob", email=None)
    mine = book(client, headers, alice["id"], in_days(2)).json()
    book(client, headers, bob["id"], in_days(2))
    found = client.get("/api/v1/appointments", headers=headers,
                       params={"patient_id": alice["id"]}).json()
    assert [a["id"] for a in found] == [mine["id"]]

"""Shared fixtures for tests that need a real PostgreSQL with the migrations applied."""
import os
from datetime import datetime, timedelta, timezone

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.main import app

ADMIN_URL = os.getenv("TENANT_TEST_ADMIN_URL")
APP_URL = os.getenv("TENANT_TEST_APP_URL")
ADMIN_TOKEN = "test-admin-token"

needs_db = pytest.mark.skipif(
    not (ADMIN_URL and APP_URL),
    reason="set TENANT_TEST_ADMIN_URL and TENANT_TEST_APP_URL to run these tests",
)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", APP_URL)
    monkeypatch.setenv("ADMIN_TOKEN", ADMIN_TOKEN)
    return TestClient(app)


@pytest.fixture
def make_clinic(client):
    created = []

    def make(name):
        response = client.post(
            "/api/v1/admin/clinics", json={"name": name}, headers={"X-Admin-Token": ADMIN_TOKEN}
        )
        assert response.status_code == 201
        body = response.json()
        created.append(body["id"])
        return body["id"], {"X-API-Key": body["api_key"]}

    yield make

    if created:
        with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
            for table, column in (
                ("assistant_actions", "clinic_id"), ("clinic_settings", "clinic_id"),
                ("reminders", "clinic_id"), ("appointments", "clinic_id"),
                ("patients", "clinic_id"), ("clinic_api_keys", "clinic_id"), ("clinics", "id"),
            ):
                admin.execute(f"DELETE FROM {table} WHERE {column} = ANY(%s::uuid[])", (created,))


def in_days(days):
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()

import http.client
import json
import time
from urllib.error import HTTPError
from urllib.request import urlopen

import pytest

from tests.fake_schedule import FakeResponse, FakeScheduleServer


def test_fake_schedule_server_with_configured_slots_returns_contract_response() -> None:
    # Arrange
    slots = [
        {
            "start_time": "2026-12-14T10:00:00+05:00",
            "end_time": "2026-12-14T11:30:00+05:00",
            "title": "Алгоритмы",
        }
    ]
    with FakeScheduleServer() as fake:
        fake.set_schedule("ROOM-301", slots)

        # Act
        with urlopen(f"{fake.base_url}/v1/spaces/ROOM-301/schedule", timeout=2) as resp:
            status = resp.status
            content_type = resp.headers.get("Content-Type")
            contract = resp.headers.get("X-Schedule-Contract")
            payload = json.loads(resp.read().decode("utf-8"))

    # Assert
    assert status == 200
    assert content_type == "application/json; charset=utf-8"
    assert contract == "v1"
    assert payload == {"space_id": "ROOM-301", "slots": slots}
    assert len(fake.requests) == 1
    assert fake.requests[0].path == "/v1/spaces/ROOM-301/schedule"


def test_fake_schedule_server_with_queued_responses_replays_failure_then_success() -> None:
    # Arrange
    with FakeScheduleServer() as fake:
        fake.enqueue(
            FakeResponse.error(503, code="TEMP_OUTAGE", message="Try again"),
            FakeResponse.json_ok("ROOM-301", []),
        )
        url = f"{fake.base_url}/v1/spaces/ROOM-301/schedule"

        # Act
        with pytest.raises(HTTPError) as first_error:
            urlopen(url, timeout=2)
        with urlopen(url, timeout=2) as second_resp:
            second_status = second_resp.status
            second_body = json.loads(second_resp.read().decode("utf-8"))

    # Assert
    assert first_error.value.code == 503
    assert second_status == 200
    assert second_body == {"space_id": "ROOM-301", "slots": []}
    assert len(fake.requests) == 2


def test_fake_schedule_server_with_custom_headers_reproduces_contract_violation() -> None:
    # Arrange
    with FakeScheduleServer() as fake:
        fake.set_default_response(
            FakeResponse(
                status=200,
                body={"space_id": "ROOM-301", "slots": []},
                headers={"Content-Type": "text/plain"},
            )
        )

        # Act
        with urlopen(f"{fake.base_url}/v1/spaces/ROOM-301/schedule", timeout=2) as resp:
            status = resp.status
            content_type = resp.headers.get("Content-Type")
            contract = resp.headers.get("X-Schedule-Contract")

    # Assert
    assert status == 200
    assert content_type == "text/plain"
    assert contract is None


def test_fake_schedule_server_with_delay_slows_response() -> None:
    # Arrange
    with FakeScheduleServer() as fake:
        fake.enqueue(FakeResponse.json_ok("ROOM-301", [], delay_seconds=0.05))

        # Act
        started = time.monotonic()
        with urlopen(f"{fake.base_url}/v1/spaces/ROOM-301/schedule", timeout=2) as resp:
            status = resp.status
        elapsed = time.monotonic() - started

    # Assert
    assert status == 200
    assert elapsed >= 0.04


def test_fake_schedule_server_with_drop_connection_closes_socket() -> None:
    # Arrange
    with FakeScheduleServer() as fake:
        fake.enqueue(FakeResponse(drop_connection=True))

        # Act & Assert
        with pytest.raises(http.client.RemoteDisconnected):
            urlopen(f"{fake.base_url}/v1/spaces/ROOM-301/schedule", timeout=2)

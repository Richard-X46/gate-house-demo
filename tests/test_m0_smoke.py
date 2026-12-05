from fastapi.testclient import TestClient
import pytest

from gatehouse.core_pagination import decode_cursor, encode_cursor, parse_limit
from gatehouse.main import app

client = TestClient(app, raise_server_exceptions=False)


def test_health():
    response = client.get("/api/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_unknown_api_route_is_not_found_envelope():
    response = client.get("/api/nope")

    assert response.status_code == 404
    assert response.json() == {"error": {"code": "not_found", "message": "Not found"}}


def test_pagination_helpers():
    assert parse_limit(None) == 50
    assert parse_limit(200) == 100

    with pytest.raises(ValueError):
        parse_limit(0)

    with pytest.raises(ValueError):
        decode_cursor("not-a-valid-cursor")

    token = encode_cursor("2027-01-01T00:00:00Z", "some-id")
    assert decode_cursor(token) == ("2027-01-01T00:00:00Z", "some-id")

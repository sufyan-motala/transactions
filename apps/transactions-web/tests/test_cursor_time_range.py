"""The infinite-scroll cursor's time comes from the URL, so it can be any datetime a client sends."""

import pytest


@pytest.fixture
def lenient_client(client, register):
    register()
    client.raise_server_exceptions = False
    return client


@pytest.mark.parametrize(
    "at",
    [
        "0001-01-01T00:00:00Z",  # Shifting back into America/Toronto (the test TZ) underflows.
        "0001-01-01T00:00:00+05:00",  # Converting to UTC underflows.
        "9999-12-31T23:59:59-05:00",  # Converting to UTC overflows.
        "9999-12-31T23:59:59Z",  # Fine in Toronto, but would overflow in any zone east of UTC.
        "0002-01-01T05:00:00+14:00",  # Year 1 once in UTC.
    ],
)
def test_out_of_range_cursor_time_is_refused_not_a_server_error(lenient_client, at):
    response = lenient_client.get("/transactions", params={"before": 1, "at": at})

    assert response.status_code == 422


@pytest.mark.parametrize("at", ["0002-01-01T00:00:00Z", "9998-12-31T23:59:59Z", "2026-12-21T12:00:00+05:30"])
def test_in_range_cursor_time_is_accepted(lenient_client, at):
    response = lenient_client.get("/transactions", params={"before": 1, "at": at})

    assert response.status_code == 200

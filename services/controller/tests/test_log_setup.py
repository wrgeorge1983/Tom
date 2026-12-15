"""Which requests the access log leaves out."""

import logging

import pytest

from tom_controller.log_setup import PolledPathFilter


@pytest.mark.parametrize(
    ("path", "status", "logged"),
    [
        ("/health", 200, False),
        ("/api/metrics", 200, False),
        ("/health?from=lb", 200, False),
        ("/health", 503, True),
        ("/api/metrics", 500, True),
        ("/api/device/router1/send_command", 200, True),
    ],
)
def test_successful_polls_are_left_out(path, status, logged):
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        "",
        0,
        '%s - "%s %s HTTP/%s" %d',
        ("192.0.2.1:50000", "GET", path, "1.1", status),
        None,
    )

    assert PolledPathFilter().filter(record) is logged

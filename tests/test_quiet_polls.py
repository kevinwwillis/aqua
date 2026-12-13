"""Routine polls that succeed leave no access line; everything else, and every failure, still does."""

import logging

import pytest

from aqua.server import QuietPolls


def record(method, path, status):
    return logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
                             ("127.0.0.1:5000", method, path, "1.1", status), None)


@pytest.mark.parametrize("method,path", [("POST", "/api/deliveries/abc123/claim"),
                                         ("POST", "/api/deliveries/abc123/claim?notices=true&desktop=x"),
                                         ("GET", "/api/changes?since=4&wait=25"), ("POST", "/api/dictation/relay")])
def test_a_successful_poll_is_not_logged(method, path):
    assert not QuietPolls().filter(record(method, path, 200))


@pytest.mark.parametrize("method,path,status", [("POST", "/api/deliveries/abc123/claim", 409),
                                                ("GET", "/api/changes", 500), ("POST", "/api/dictation/relay", 403),
                                                ("POST", "/api/questions", 201), ("GET", "/api/questions", 200),
                                                ("POST", "/api/questions/q1/delivery", 200),
                                                ("GET", "/api/changesX", 200)])
def test_errors_and_other_requests_are_logged(method, path, status):
    assert QuietPolls().filter(record(method, path, status))


def test_an_unexpected_record_is_kept():
    odd = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, "plain message", None, None)
    assert QuietPolls().filter(odd)


def test_the_server_installs_the_filter_at_startup(tmp_path):
    """If the install moved out of startup, the flood would come back with every unit test still passing."""
    from fastapi.testclient import TestClient

    from aqua.server import create_app
    access = logging.getLogger("uvicorn.access")
    for f in [f for f in access.filters if isinstance(f, QuietPolls)]:
        access.removeFilter(f)
    with TestClient(create_app(tmp_path, allowed_hosts=["testserver"])):
        assert sum(isinstance(f, QuietPolls) for f in access.filters) == 1
    with TestClient(create_app(tmp_path, allowed_hosts=["testserver"])):  # a second start does not stack it
        assert sum(isinstance(f, QuietPolls) for f in access.filters) == 1

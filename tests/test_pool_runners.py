"""Unit tests for GitHub runner cleanup shared by the module and migration tests."""

from collections import deque
from json import dumps
from typing import Iterator, Optional

import pytest
from infrahouse_core.github import GitHubActions, GitHubAuth
from requests import HTTPError, PreparedRequest, Response, Session

from tests import conftest

POOL_LABEL = "installation_id:pool"
RUNNERS_URL = "https://api.github.com/orgs/example/actions/runners"


class FakeGitHub:
    """Serve queued responses and fail on any unexpected request."""

    def __init__(self) -> None:
        self.responses = deque()
        self.token = "fake-auth-marker"
        self.pool = conftest.PoolRunners(
            GitHubActions(GitHubAuth(self.token, "example")), POOL_LABEL
        )

    def expect(
        self,
        method: str,
        status: int,
        *,
        runner_id: Optional[int] = None,
        data: Optional[dict] = None,
        page: str = "",
        next_page: str = "",
    ) -> None:
        """
        Queue a response for the list or runner endpoint.

        :param method: Expected HTTP method.
        :param status: Response status.
        :param runner_id: Runner endpoint ID, or None for the list.
        :param data: JSON response body.
        :param page: Query string for this list page, including the question mark.
        :param next_page: Query string for the next list page, including the question mark.
        """
        url = RUNNERS_URL + (f"/{runner_id}" if runner_id is not None else page)
        response = Response()
        response.status_code = status
        response._content = dumps(data).encode() if data is not None else b""
        response.url = url
        if next_page:
            response.headers["Link"] = f'<{RUNNERS_URL}{next_page}>; rel="next"'
        self.responses.append((method, response))

    def list_runners(self, *runners: dict, page: str = "", next_page: str = "") -> None:
        """
        Queue one page of the organization runner list.

        :param runners: Runners in the page.
        :param page: Query string for this page.
        :param next_page: Query string for the next page.
        """
        self.expect(
            "GET", 200, data={"runners": runners}, page=page, next_page=next_page
        )

    def send(self, request: PreparedRequest, **kwargs: object) -> Response:
        """
        Return the response for a prepared HTTP request.

        :param request: The request from the real GitHub client.
        :param kwargs: Session options such as the request timeout.
        :return: The next queued response.
        """
        assert self.responses, f"Unexpected {request.method} {request.url}"
        method, response = self.responses.popleft()
        assert (request.method, request.url) == (method, response.url)
        response.request = request
        return response

    @staticmethod
    def runner(runner_id: int, *, busy: bool = False, label: str = POOL_LABEL) -> dict:
        """
        Build a runner in the list response.

        :param runner_id: ID of the runner.
        :param busy: Whether this runner is executing a job.
        :param label: Installation label attached to the runner.
        :return: Runner information as sent by GitHub.
        """
        return {
            "id": runner_id,
            "name": f"runner-{runner_id}",
            "status": "online",
            "busy": busy,
            "labels": [{"name": label}],
        }


class FakeClock:
    """Advance monotonic time only when the cleanup sleeps."""

    def __init__(self) -> None:
        self.now = 0.0
        self.delays = []

    def monotonic(self) -> float:
        """:return: Current fake monotonic time."""
        return self.now

    def sleep(self, seconds: float) -> None:
        """
        Advance the clock by the requested delay.

        :param seconds: Number of seconds to advance.
        """
        self.delays.append(seconds)
        self.now += seconds


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeGitHub]:
    """Exercise the pinned client with fake responses and no real GitHub requests."""
    fake = FakeGitHub()
    monkeypatch.setattr(Session, "send", fake.send)
    yield fake
    assert not fake.responses


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    """Replace real waits and time reads with a deterministic clock."""
    clock = FakeClock()
    monkeypatch.setattr(conftest, "monotonic", clock.monotonic, raising=False)
    monkeypatch.setattr(conftest, "sleep", clock.sleep)
    return clock


def test_deregister_all_snapshots_only_matching_runners(github: FakeGitHub) -> None:
    """Read all pages before deleting and leave differently labeled runners alone."""
    github.list_runners(
        github.runner(11),
        github.runner(22, label=POOL_LABEL + "-other"),
        next_page="?page=2",
    )
    github.list_runners(github.runner(33), page="?page=2")
    github.expect("DELETE", 204, runner_id=11)
    github.expect("DELETE", 204, runner_id=33)

    github.pool.deregister_all()


@pytest.mark.parametrize(("status", "busy"), [("online", False), ("offline", True)])
def test_deregister_all_refreshes_busy_runner(
    github: FakeGitHub, clock: FakeClock, status: str, busy: bool
) -> None:
    """Poll a listed busy runner by ID until it is idle or offline."""
    github.list_runners(github.runner(11, busy=True))
    github.expect("GET", 200, runner_id=11, data={"status": "online", "busy": True})
    github.expect("GET", 200, runner_id=11, data={"status": status, "busy": busy})
    github.expect("DELETE", 204, runner_id=11)

    github.pool.deregister_all()

    assert len(clock.delays) == 1


@pytest.mark.parametrize("explicit_reply", [True, False])
def test_deregister_all_handles_job_assigned_after_snapshot(
    github: FakeGitHub, clock: FakeClock, explicit_reply: bool
) -> None:
    """Retry a raced deletion when its reply or a fresh lookup identifies a busy runner."""
    github.list_runners(github.runner(11))
    message = (
        "Runner runner-11 is currently running a job and cannot be deleted."
        if explicit_reply
        else "Unprocessable Entity"
    )
    github.expect("DELETE", 422, runner_id=11, data={"message": message})
    if not explicit_reply:
        github.expect("GET", 200, runner_id=11, data={"status": "online", "busy": True})
    github.expect("GET", 200, runner_id=11, data={"status": "online", "busy": False})
    github.expect("DELETE", 204, runner_id=11)

    github.pool.deregister_all()

    assert len(clock.delays) == 1


@pytest.mark.parametrize("operation", ["GET", "DELETE"])
def test_deregister_all_handles_runner_removed_by_another_cleanup(
    github: FakeGitHub, operation: str
) -> None:
    """Treat a runner that disappears during polling or deletion as removed."""
    github.list_runners(github.runner(11, busy=operation == "GET"))
    github.expect(operation, 404, runner_id=11)

    github.pool.deregister_all()


def test_deregister_all_stops_at_deadline(
    github: FakeGitHub, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Share one deadline across the pool and identify the runner still busy at expiry."""
    monkeypatch.setattr(conftest.PoolRunners, "DEREGISTRATION_TIMEOUT", 3)
    monkeypatch.setattr(conftest.PoolRunners, "DEREGISTRATION_POLL_INTERVAL", 2)
    github.list_runners(github.runner(11, busy=True), github.runner(22, busy=True))
    github.expect("GET", 200, runner_id=11, data={"status": "online", "busy": True})
    github.expect("GET", 200, runner_id=11, data={"status": "online", "busy": False})
    github.expect("DELETE", 204, runner_id=11)
    github.expect("GET", 200, runner_id=22, data={"status": "online", "busy": True})

    with pytest.raises(TimeoutError, match=r"Runner 22.*busy-runner.*deadline"):
        github.pool.deregister_all()

    assert clock.delays == [2, 1]


@pytest.mark.parametrize(
    ("operation", "status"), [("GET", 403), ("DELETE", 403), ("DELETE", 422)]
)
def test_deregister_all_logs_and_propagates_unexpected_error(
    github: FakeGitHub, caplog: pytest.LogCaptureFixture, operation: str, status: int
) -> None:
    """Log the operation, runner ID, status and response text with the token redacted."""
    github.list_runners(github.runner(11, busy=operation == "GET"))
    github.expect(
        operation,
        status,
        runner_id=11,
        data={"message": f"Runner access denied {github.token}"},
    )
    if status == 422:
        github.expect(
            "GET", 200, runner_id=11, data={"status": "online", "busy": False}
        )

    with pytest.raises(HTTPError) as exc_info:
        github.pool.deregister_all()

    assert exc_info.value.response.status_code == status
    assert f"GitHub {operation} failed for runner 11 (HTTP {status})" in caplog.text
    assert "Runner access denied [redacted]" in caplog.text
    assert github.token not in caplog.text

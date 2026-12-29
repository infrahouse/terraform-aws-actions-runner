"""
What test_runnerd_mode needs on GitHub (SEC-95, slices 2 and 5): a job that runs in a slot of its pool, with what it
says about that slot, and a watch of the pool's listening runners.
"""

import logging
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from threading import Event, Thread
from time import monotonic, sleep
from typing import Dict, List, Optional, Set
from uuid import uuid4

import requests
from infrahouse_core.github import GitHubActionsRunner
from requests.adapters import HTTPAdapter
from requests.exceptions import RequestException
from urllib3.util import Retry

from tests.conftest import PoolRunners
from tests.runnerd_slot_checks import Checks

LOG = logging.getLogger(__name__)

#: A runner's name: its host's instance ID, its slot, and 8 hex digits that differ for every runner.
RUNNER_NAME_RE = re.compile(r"^(?P<host>i-[0-9a-f]+)-(?P<slot>\d+)-[0-9a-f]{8}$")


class SlotJob:
    """
    One run of ``.github/workflows/runnerd-slot-job.yml``: the test pushes a branch, whose name is a label of its pool's
    runners only, and GitHub gives the job to one of them.

    :param github_token: A token that may write to the repository: the classic scope ``public_repo`` or ``repo``.
    """

    API = "https://api.github.com/repos/infrahouse/terraform-aws-actions-runner"
    WORKFLOW = ".github/workflows/runnerd-slot-job.yml"
    BRANCH_PREFIX = "runnerd-slot-job-"
    #: The step that holds the slot, once the job has checked it.
    HOLD_STEP = "Hold the slot while the group replaces its host"
    LOG_TIMEOUT = 120
    POLL_SECONDS = 10
    ADDRESS_RE = re.compile(r"\b\d{1,3}(\.\d{1,3}){3}\b")

    def __init__(self, github_token: str):
        self._session = requests.Session()
        self._session.headers.update(
            {
                "Authorization": f"Bearer {github_token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            }
        )
        # Every call here may be repeated: a second creation of the branch says that it exists.
        self._session.mount(
            "https://",
            HTTPAdapter(
                max_retries=Retry(
                    total=5,
                    backoff_factor=1,
                    status_forcelist=(429, 500, 502, 503, 504),
                    allowed_methods=None,
                    raise_on_status=False,
                )
            ),
        )
        self._branch = f"{self.BRANCH_PREFIX}{uuid4().hex[:12]}"
        self._run_id: Optional[int] = None

    # --- Public properties ---

    @property
    def branch(self) -> str:
        """
        :return: The run's branch, which is also the label its job asks for.
        """
        return self._branch

    @property
    def job(self) -> Dict:
        """
        :return: The run's job as GitHub reports it now, or an empty dictionary if there is none yet.
        """
        if self._run_id is None:
            runs = self._get("/actions/runs", branch=self._branch, event="push")
            for run in runs["workflow_runs"]:
                if run["path"].partition("@")[0] == self.WORKFLOW:
                    self._run_id = run["id"]
                    LOG.info("The slot job's run: %s", run["html_url"])
        if self._run_id is None:
            return {}
        jobs = self._get(f"/actions/runs/{self._run_id}/jobs")["jobs"]
        return jobs[0] if jobs else {}

    @property
    def log(self) -> str:
        """
        :return: The job's log. GitHub has it once the job is over, a little later than that.
        :raises requests.exceptions.HTTPError: If GitHub has none after ``LOG_TIMEOUT`` seconds, or refuses.
        """
        deadline = monotonic() + self.LOG_TIMEOUT
        while True:
            response = self._session.get(
                f"{self.API}/actions/jobs/{self.job['id']}/logs", timeout=30
            )
            if response.status_code != 404 or monotonic() >= deadline:
                break
            sleep(self.POLL_SECONDS)
        response.raise_for_status()
        return response.text

    # --- Public methods ---

    def assert_checked(self, names: List[str]) -> None:
        """
        Fail unless the job's own log has each of its checks of the slot, each right, and no address in what they say.

        :param names: The checks' names, in order.
        :raises AssertionError: If one is missing or wrong, there is another, or a line has an address.
        """
        results = Checks.parse(self.log)
        for name, result in results.items():
            LOG.info("The slot job: %s: %s", name, result)
        assert list(results) == names, f"The job checked {list(results)}, not {names}"
        wrong = {
            name: result
            for name, result in results.items()
            if not result.startswith(f"{Checks.RIGHT}: ")
        }
        assert not wrong, wrong
        # A package's version may look like one.
        addresses = {
            name: result
            for name, result in results.items()
            if not name.startswith("package ") and self.ADDRESS_RE.search(result)
        }
        assert not addresses, addresses

    def delete_branch(self) -> None:
        """
        Delete the branch, if it exists. Its run, if it still goes on, ends by itself.

        :raises requests.exceptions.HTTPError: If GitHub refuses.
        """
        response = self._session.delete(
            f"{self.API}/git/refs/heads/{self._branch}", timeout=30
        )
        # 422: the reference doesn't exist.
        if response.status_code not in (404, 422):
            response.raise_for_status()
        LOG.info("Branch %s: deleted (HTTP %s)", self._branch, response.status_code)

    @staticmethod
    def github_time(value: str) -> datetime:
        """
        :param value: A time in GitHub's form, ``2026-12-22T18:00:00Z``.
        :return: The time.
        """
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc
        )

    def push(self) -> None:
        """
        Make the branch, on the commit the tests run from, which starts the job.

        :raises AssertionError: If GitHub doesn't have that commit, or its workflow isn't the checkout's.
        :raises requests.exceptions.HTTPError: If GitHub refuses.
        """
        root = Path(__file__).resolve().parent.parent
        commit = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        response = self._session.get(
            f"{self.API}/contents/{self.WORKFLOW}",
            params={"ref": commit},
            headers={"Accept": "application/vnd.github.raw+json"},
            timeout=30,
        )
        assert response.status_code == 200, (
            f"GitHub has no {self.WORKFLOW} at the checkout's commit {commit} (HTTP {response.status_code}): push the "
            f"commit first, the test's job runs from it."
        )
        assert response.text == (root / self.WORKFLOW).read_text(
            encoding="utf-8"
        ), f"{self.WORKFLOW} differs from the one at {commit}: commit and push it, the test's job runs from there."
        self._session.post(
            f"{self.API}/git/refs",
            json={"ref": f"refs/heads/{self._branch}", "sha": commit},
            timeout=30,
        ).raise_for_status()
        LOG.info("Branch %s: made on %s", self._branch, commit)

    def wait_until_checked(self, timeout: int = 600) -> Dict:
        """
        Wait until the job has checked its slot and holds it. A check that goes wrong fails the job.

        :param timeout: How long to wait, in seconds.
        :return: The job.
        :raises AssertionError: If it isn't there after ``timeout`` seconds, or the job is over. GitHub shows a running
            job's log on its page only, so the message has the job's address.
        """
        deadline = monotonic() + timeout
        while True:
            job = self.job
            steps = {step["name"]: step for step in job.get("steps", [])}
            assert job.get("status") != "completed", (
                f"The slot job is over, before the group replaced its host. Its log says why: {job.get('html_url')}. "
                f"Its steps: { {name: step['conclusion'] for name, step in steps.items()} }"
            )
            if steps.get(self.HOLD_STEP, {}).get("status") == "in_progress":
                return job
            assert (
                monotonic() < deadline
            ), f"The slot job hasn't checked its slot in {timeout} seconds: {job.get('html_url')}"
            sleep(self.POLL_SECONDS)

    def wait_until_running(self, timeout: int = 600) -> Dict:
        """
        :param timeout: How long to wait, in seconds.
        :return: The job, once a runner has it.
        :raises AssertionError: If none has it after ``timeout`` seconds, or it is over already.
        """
        deadline = monotonic() + timeout
        while True:
            job = self.job
            if job.get("status") == "in_progress" and job.get("runner_name"):
                LOG.info("The slot job runs on %s", job["runner_name"])
                return job
            assert job.get("status") != "completed", f"The slot job is over: {job}"
            assert (
                monotonic() < deadline
            ), f"No runner took the slot job in {timeout} seconds: {job}"
            sleep(self.POLL_SECONDS)

    # --- Private methods ---

    def _get(self, path: str, **parameters: str) -> Dict:
        """
        :param path: A path under the repository's.
        :param parameters: The query's parameters.
        :return: GitHub's answer.
        :raises requests.exceptions.HTTPError: If GitHub refuses.
        """
        response = self._session.get(f"{self.API}{path}", params=parameters, timeout=30)
        response.raise_for_status()
        return response.json()


@dataclass
class ListeningAnswer:
    """
    One answer of GitHub about the pool's runners.

    :param at: When it came, on the monotonic clock.
    :param runners: The pool's runners, by name: ``idle``, ``busy`` or ``offline``.
    """

    at: float
    runners: Dict[str, str] = field(default_factory=dict)

    @property
    def idle(self) -> int:
        """
        :return: How many runners listen: online, and with no job.
        """
        return list(self.runners.values()).count("idle")

    @property
    def summary(self) -> str:
        """
        :return: The counts by host.
        """
        hosts: Dict[str, List[str]] = {}
        for name, state in self.runners.items():
            hosts.setdefault(name.rsplit("-", 2)[0], []).append(state)
        return (
            "; ".join(
                f"{host}: "
                + ", ".join(
                    f"{states.count(state)} {state}"
                    for state in ("idle", "busy", "offline")
                )
                for host, states in sorted(hosts.items())
            )
            or "no runner"
        )

    @staticmethod
    def state(runner: GitHubActionsRunner) -> str:
        """
        :param runner: A runner.
        :return: ``idle``, online with no job, ``busy`` or ``offline``.
        """
        if runner.status != "online":
            return "offline"
        return "busy" if runner.busy else "idle"


class ListeningWatch(Thread):
    """
    Asks GitHub about the pool's runners every 3 seconds, in a thread of its own, until it is stopped.

    A request that fails is logged and made again at once. It is no answer: the time between the answers around it is
    longer, and two answers more than 15 seconds apart fail the test, because nothing says whether a runner listened in
    between. Hence every 3 seconds: a request that GitHub leaves unanswered takes infrahouse-core 10 seconds before it
    asks again, and one of those must not cost the run.

    :param runners: The pool's runners.
    :param slots: A host's slots.
    """

    INTERVAL = 3
    #: The longest time between two answers, in seconds, that still proves something.
    LONGEST_GAP = 15
    #: How long the first answer may take, in seconds.
    FIRST_ANSWER_TIMEOUT = 120

    def __init__(self, runners: PoolRunners, slots: int):
        super().__init__(name="listening-watch", daemon=True)
        self._runners = runners
        self._slots = slots
        self._answers: List[ListeningAnswer] = []
        self._error: Optional[BaseException] = None
        self._answered = Event()
        self._stopped = Event()

    # --- Public properties ---

    @property
    def answers(self) -> List[ListeningAnswer]:
        """
        :return: The answers so far, in order.
        """
        return list(self._answers)

    @property
    def longest_gap(self) -> float:
        """
        :return: The longest time between two answers, in seconds.
        """
        answers = self.answers
        return max(
            (later.at - earlier.at for earlier, later in zip(answers, answers[1:])),
            default=0.0,
        )

    # --- Public methods ---

    def assert_always_listening(self, job_runner: str) -> None:
        """
        Fail unless every answer had a runner of the pool that listened.

        An answer without one is let through in one case: a host has a runner online in every slot and all of them have
        jobs, of which the test's own is at most one. Jobs of other repositories may land on the pool (SEC-100), and a
        host that they fill did listen.

        :param job_runner: The runner of the test's own job.
        :raises AssertionError: If an answer had none otherwise, there are too few answers, or two of them are more
            than ``LONGEST_GAP`` seconds apart.
        """
        answers = self.answers
        assert len(answers) > 1, f"GitHub gave {len(answers)} answers"
        assert self.longest_gap <= self.LONGEST_GAP, (
            f"Two of GitHub's answers are {self.longest_gap:.1f} s apart, more than {self.LONGEST_GAP} s: "
            "nothing says whether a runner listened in between"
        )
        for answer in answers:
            if answer.idle:
                continue
            assert self._filled_by_others(
                answer, job_runner
            ), f"No runner of the pool listened: {answer.summary}: {answer.runners}"
            LOG.warning("Other repositories' jobs fill the pool: %s", answer.summary)
        LOG.info(
            "Of GitHub's %d answers in %d s, each had a listening runner, at least %d. The longest time between two: "
            "%.1f s",
            len(answers),
            answers[-1].at - answers[0].at,
            min(answer.idle for answer in answers),
            self.longest_gap,
        )

    def assert_registered(self, names: Set[str], until: float) -> None:
        """
        Fail if one of a host's runners went away while the host was in service. One that took a job may go: it is for
        one job.

        :param names: The runners' names.
        :param until: The time until which they must be there, on the monotonic clock.
        :raises AssertionError: If one went away.
        """
        answers = [answer for answer in self.answers if answer.at <= until]
        assert answers, "GitHub gave no answer"
        for name in sorted(names):
            taken = False
            for answer in answers:
                state = answer.runners.get(name)
                taken = taken or state == "busy"
                assert (
                    state in ("idle", "busy") or taken
                ), f"Runner {name} was {state or 'gone'} while its host was in service: {answer.summary}"
        LOG.info(
            "%s stayed registered through %d answers while a second host of the image started",
            ", ".join(sorted(names)),
            len(answers),
        )

    def run(self) -> None:
        """
        Ask until ``stop``. An error that isn't a failed request ends the watch, and ``stop`` raises it.
        """
        try:
            while not self._stopped.is_set():
                started = monotonic()
                if self._ask():
                    self._stopped.wait(max(0.0, started + self.INTERVAL - monotonic()))
                else:
                    self._stopped.wait(1)
        except BaseException as error:  # pylint: disable=broad-exception-caught
            self._error = error
            # Whoever waits for the first answer gets the error at once.
            self._answered.set()
            raise

    def stop(self) -> None:
        """
        End the watch.

        :raises Exception: What ended it before, if something did.
        """
        self._stopped.set()
        self.join(timeout=300)
        if self._error is not None:
            raise self._error
        assert not self.is_alive(), "The watch of the runners didn't stop"

    def wait_for_first_answer(self) -> None:
        """
        Wait until GitHub has answered once: the watch has to begin before what it watches does.

        :raises AssertionError: If GitHub hasn't answered after ``FIRST_ANSWER_TIMEOUT`` seconds.
        :raises Exception: What ended the watch, if something did.
        """
        answered = self._answered.wait(self.FIRST_ANSWER_TIMEOUT)
        if self._error is not None:
            raise self._error
        assert answered, f"GitHub gave no answer in {self.FIRST_ANSWER_TIMEOUT} s"

    # --- Private methods ---

    def _ask(self) -> bool:
        """
        :return: Whether GitHub answered.
        """
        try:
            runners = self._runners.snapshot()
        except RequestException as error:
            # Its text may name the URL, never the token, which is in a header.
            LOG.warning("GitHub didn't answer, asking again: %s", type(error).__name__)
            return False
        answer = ListeningAnswer(
            monotonic(),
            {runner.name: ListeningAnswer.state(runner) for runner in runners},
        )
        self._answers.append(answer)
        self._answered.set()
        LOG.info("Listening: %d idle. %s", answer.idle, answer.summary)
        return True

    def _filled_by_others(self, answer: ListeningAnswer, job_runner: str) -> bool:
        """
        :param answer: An answer with no idle runner.
        :param job_runner: The runner of the test's own job.
        :return: Whether a host has a busy runner in every slot, one of which at most has the test's job.
        """
        busy: Dict[str, Set[str]] = {}
        for name, state in answer.runners.items():
            if state == "busy":
                busy.setdefault(name.rsplit("-", 2)[0], set()).add(name)
        return any(
            len(names) >= self._slots and names - {job_runner}
            for names in busy.values()
        )

"""
A runnerd host from the inside, over SSM (SEC-95, slice 2): that it converged as SEC-94's role should make it, what its
journals say, and how it drains. The steps are those of the acceptance run in infrahouse/puppet-code#312.
"""

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from time import monotonic, sleep
from typing import Dict, List, Set, Tuple

import boto3
from botocore.exceptions import ClientError
from infrahouse_core.aws.ec2_instance import EC2Instance

LOG = logging.getLogger(__name__)


class RunnerdHost:
    """
    One host of a runnerd pool, read and checked over SSM.

    :param boto3_session: Boto3 session for the test account.
    :param aws_region: The host's region.
    :param instance_id: The host.
    """

    UNITS = ("runnerd-slot-rules.service", "runnerd.service", "runnerd-drain.service")
    CLOUD_INIT_LOG = "/var/log/cloud-init-output.log"
    PUPPET_TIMEOUT = 900
    #: The drain records a heartbeat every 30 polls of 10 seconds, and each poll takes a little longer than its sleep.
    HEARTBEAT_INTERVAL = timedelta(minutes=5)
    HEARTBEAT_TOLERANCE = timedelta(seconds=45)
    DRAINING = "target lifecycle state: Terminated"
    STOPPING = "stopping runnerd"
    HEARTBEAT = "recorded a heartbeat of the lifecycle hook"
    #: What a message about a failure must not repeat: GitHub's tokens, a JWT, and AWS's access keys.
    SECRET_RE = re.compile(
        r"gh[a-z]_[A-Za-z0-9_]+|github_pat_\w+|eyJ[\w-]+\.[\w-]+(\.[\w-]*)?|\bA[KS]IA[A-Z0-9]{16}\b"
    )

    def __init__(self, boto3_session: boto3.Session, aws_region: str, instance_id: str):
        self._instance = EC2Instance(
            instance_id, region=aws_region, session=boto3_session
        )

    # --- Public properties ---

    @property
    def diagnostics(self) -> str:
        """
        :return: The ends of cloud-init's output and of runnerd's and the drain's journals, with no secret in them, or
            why SSM can't read them.
        """
        command = (
            f"echo '--- {self.CLOUD_INIT_LOG}'; tail -n 60 {self.CLOUD_INIT_LOG}; "
            "echo '--- journal of runnerd'; journalctl --boot --unit runnerd.service --no-pager --lines 60; "
            "echo '--- journal of runnerd-drain'; "
            "journalctl --boot --unit runnerd-drain.service --no-pager --lines 30"
        )
        try:
            _, stdout, _ = self._instance.execute_command(command, send_timeout=60)
        except (ClientError, RuntimeError, TimeoutError) as error:
            # The caller is about to report a failure: that SSM doesn't answer is a part of it, not another one.
            return f"{self.instance_id}: SSM doesn't answer: {error}"
        return f"{self.instance_id}:\n{self.SECRET_RE.sub('[redacted]', stdout)}"

    @property
    def drain_journal(self) -> List[Tuple[datetime, str]]:
        """
        :return: What the drain has logged since the host's boot: each entry's time and text.
        """
        entries = []
        for line in self.output(
            "journalctl --boot --unit runnerd-drain.service --output json --no-pager"
        ).splitlines():
            entry = json.loads(line)
            entries.append(
                (
                    datetime.fromtimestamp(
                        int(entry["__REALTIME_TIMESTAMP"]) / 1e6, tz=timezone.utc
                    ),
                    str(entry["MESSAGE"]),
                )
            )
        return entries

    @property
    def instance_id(self) -> str:
        """
        :return: The host's instance ID.
        """
        return self._instance.instance_id

    @property
    def ready_log(self) -> List[str]:
        """
        :return: What the ready script logged.
        """
        return self.output(
            f"grep '^runnerd-ready: ' {self.CLOUD_INIT_LOG}"
        ).splitlines()

    @property
    def runnerd_pid(self) -> int:
        """
        :return: runnerd's main process, 0 if it doesn't run.
        """
        return int(
            self.output("systemctl show runnerd.service --property=MainPID --value")
        )

    @property
    def runnerd_state(self) -> str:
        """
        :return: runnerd's unit's state: ``active``, or ``deactivating`` while it drains.
        """
        # is-active's exit code isn't 0 for any other state.
        return self.output("systemctl is-active runnerd.service || true").strip()

    @property
    def slots_with_a_job(self) -> Set[int]:
        """
        :return: The slots whose runners have taken a job since the host's boot.
        """
        return {
            int(slot)
            for slot in re.findall(
                r"\[runnerd-(\d+)\] .*: Running job: ",
                self.output(
                    "journalctl --boot --unit runnerd.service --output cat --no-pager | grep 'Running job: ' || true"
                ),
            )
        }

    # --- Public methods ---

    def assert_converged(self, facts: Dict) -> None:
        """
        Step 1 of the acceptance run: the bootstrap finished, a second Puppet run changes nothing for the worse, the
        config is the fact's with the instance ID as ``runner_prefix``, and the three units are active.

        :param facts: The ``runnerd`` fact of the pool's user data.
        :raises AssertionError: If something differs.
        """
        # In service is a little earlier than this: the ready script is the bootstrap's last command.
        status = self.output(
            "cloud-init status --wait --long && ls /var/run/puppet-done",
            execution_timeout=300,
        )
        assert "status: done" in status, status
        LOG.info("%s: %s", self.instance_id, " ".join(status.split()))
        self.run_puppet()

        config = json.loads(self.output("cat /etc/runnerd/runnerd.json"))
        expected = {
            "org": facts["github_org_name"],
            "labels": facts["labels"],
            "slots": facts["slots"],
            "cpus": facts["slot_vcpus"],
            "memory": f"{facts['slot_memory_gb']}G",
            "runner_prefix": self.instance_id,
        }
        actual = {key: config.get(key) for key in expected}
        assert actual == expected, f"runnerd's config {actual}, expected {expected}"

        states = self.output(
            f"systemctl is-active {' '.join(self.UNITS)} || true"
        ).split()
        assert states == ["active"] * len(self.UNITS), dict(zip(self.UNITS, states))
        LOG.info(
            "%s converged: the config is the fact's, %s are active",
            self.instance_id,
            ", ".join(self.UNITS),
        )

    def assert_drained_by_heartbeats(self, journal: List[Tuple[datetime, str]]) -> None:
        """
        Step 4 of the acceptance run: the drain saw the termination, stopped runnerd, and recorded a heartbeat at once
        and then every 5 minutes.

        :param journal: ``drain_journal``, read while the job still ran.
        :raises AssertionError: If an entry is missing, or the heartbeats came at other times.
        """
        text = "\n".join(f"{when:%H:%M:%S} {message}" for when, message in journal)
        LOG.info("%s's drain:\n%s", self.instance_id, text)
        started = [when for when, message in journal if message == self.DRAINING]
        assert started, f"The drain never saw the termination:\n{text}"
        assert any(
            message.startswith(self.STOPPING) for _, message in journal
        ), f"The drain didn't stop runnerd:\n{text}"
        heartbeats = [
            when for when, message in journal if message.startswith(self.HEARTBEAT)
        ]
        assert len(heartbeats) >= 2, f"Fewer than two heartbeats:\n{text}"
        assert heartbeats[0] - started[0] < timedelta(
            seconds=60
        ), f"The first heartbeat wasn't at once:\n{text}"
        for earlier, later in zip(heartbeats, heartbeats[1:]):
            assert (
                abs(later - earlier - self.HEARTBEAT_INTERVAL)
                < self.HEARTBEAT_TOLERANCE
            ), f"Heartbeats {later - earlier} apart:\n{text}"

    def assert_leaves_runners_alone(self, other_host: str) -> None:
        """
        Fail if this host took a runner of another host of the same image for a leftover of its own.

        :param other_host: The other host's instance ID.
        :raises AssertionError: If its journal has a leftover with the other host's name.
        """
        leftovers = [
            line
            for line in self.output(
                "journalctl --boot --unit runnerd.service --output cat --no-pager | grep leftover || true"
            ).splitlines()
            if other_host in line
        ]
        assert (
            not leftovers
        ), f"{self.instance_id} took {other_host}'s runners for its own: {leftovers}"
        LOG.info(
            "%s's journal names no runner of %s as a leftover",
            self.instance_id,
            other_host,
        )

    def assert_no_token(self) -> None:
        """
        Step 2 of the acceptance run: no GitHub token in the whole journal, the process list, ``/etc/runnerd`` or
        ``/var/log``. Only counts leave the host.

        :raises AssertionError: If there is one.
        """
        # [g]hs_ doesn't match itself, in the process list or in a log of this command.
        counts = self.output(
            "journalctl --no-pager | grep -c '[g]hs_'; ps -eo args | grep -c '[g]hs_'; "
            "grep -rIl '[g]hs_' /etc/runnerd /var/log | wc -l"
        ).split()
        places = ("journal lines", "processes", "files in /etc/runnerd and /var/log")
        LOG.info("%s: tokens in %s", self.instance_id, dict(zip(places, counts)))
        assert counts == ["0", "0", "0"], dict(zip(places, counts))

    def assert_utc_and_sources(self) -> None:
        """
        Step 5 of the acceptance run: UTC, one source for InfraHouse's release repository, and an ``apt-get update``
        without an error or a warning.

        :raises AssertionError: If something differs.
        """
        zone = self.output("timedatectl show --property=Timezone --value").strip()
        assert zone == "Etc/UTC", zone
        sources = self.output(
            "grep -rlE '^[^#]*release-noble\\.infrahouse\\.com' /etc/apt/sources.list /etc/apt/sources.list.d || true"
        ).split()
        assert len(sources) == 1, f"Sources of the release repository: {sources}"
        assert not sources[0].endswith("infrahouse-release.sources"), sources
        update = self.output(
            "apt-get -o DPkg::Lock::Timeout=120 -o APT::Get::List-Cleanup=true update 2>&1; echo exit=$?",
            execution_timeout=300,
        )
        problems = [line for line in update.splitlines() if re.match(r"^[EW]:", line)]
        assert not problems and update.rstrip().endswith("exit=0"), update
        LOG.info("%s: UTC, %s, and apt-get update works", self.instance_id, sources[0])

    def output(self, command: str, execution_timeout: int = 120) -> str:
        """
        :param command: A shell command for the host, run as root.
        :param execution_timeout: How long it may take, in seconds.
        :return: What it prints.
        :raises AssertionError: If it fails.
        """
        code, stdout, stderr = self._instance.execute_command(
            command, execution_timeout=execution_timeout
        )
        assert code == 0, f"{self.instance_id}: {command}: exit {code}: {stderr}"
        return stdout

    def run_puppet(self) -> int:
        """
        Run Puppet as the host's cron job does.

        :return: Its exit code: 0, nothing to change, or 2, changed.
        :raises AssertionError: If it is another one.
        """
        deadline = monotonic() + self.PUPPET_TIMEOUT
        while True:
            code, stdout, stderr = self._instance.execute_command(
                'out=$(/usr/local/bin/puppet-wrapper 2>&1); code=$?; echo "$out" | tail -n 60; exit $code',
                execution_timeout=self.PUPPET_TIMEOUT,
            )
            # Cron's own run was under way: that is no answer.
            if "already in progress" not in stdout or monotonic() >= deadline:
                break
            sleep(30)
        assert code in (0, 2), (
            f"{self.instance_id}: puppet-wrapper: exit {code}:\n"
            f"{self.SECRET_RE.sub('[redacted]', stdout + stderr)}"
        )
        LOG.info("%s: puppet-wrapper: exit %d", self.instance_id, code)
        return code

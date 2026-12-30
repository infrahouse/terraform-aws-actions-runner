"""
A runnerd host from the inside, over SSM (SEC-95, slices 2 and 5): that it converged as SEC-94's role should make it,
how it started, the slots it made, what its journals say, and how it drains. The steps are those of the acceptance run
in infrahouse/puppet-code#312.
"""

import base64
import gzip
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import monotonic, sleep
from typing import Dict, List, Set, Tuple

import boto3
from botocore.exceptions import ClientError
from infrahouse_core.aws.ec2_instance import EC2Instance

from tests import runnerd_slot_checks
from tests.runnerd_slot_checks import Checks, Requests, SlotReach
from tests.runnerd_start import HostStart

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
    #: Where the host keeps the slot image that its slots are made from.
    SLOT_IMAGE = "/var/snap/multipass/common/slot-cache/slot.qcow2"
    #: How much less than its config says a slot may have, by its own count: the kernel keeps some of the memory, and
    #: the file system some of the disk.
    SLOT_OVERHEAD = 0.1
    SLOTS_TIMEOUT = 300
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

    @property
    def slot_image_file(self) -> Tuple[int, str]:
        """
        :return: The size in bytes and the SHA-256 of the image that the host's slots are made from.
        """
        size, sha256 = self.output(
            f"stat --format=%s {self.SLOT_IMAGE} && sha256sum < {self.SLOT_IMAGE} | cut -d' ' -f1",
            execution_timeout=300,
        ).split()
        return int(size), sha256

    @property
    def slots(self) -> Dict[str, Dict]:
        """
        :return: The host's VMs as Multipass has them, by name. AppArmor keeps Multipass from SSM's own input and
            output, hence the pipes.
        """
        return json.loads(
            self.output(
                "true | /snap/bin/multipass info --format json 2>&1 | cat",
            )
        )["info"]

    @property
    def start(self) -> HostStart:
        """
        :return: How the host started, by its bootstrap's log.
        """
        booted, _, log = self.output(
            f"awk '/^btime/ {{ print $2 }}' /proc/stat; grep -E '{HostStart.LINES}' {self.CLOUD_INIT_LOG}"
        ).partition("\n")
        return HostStart(log, datetime.fromtimestamp(int(booted), tz=timezone.utc))

    # --- Public methods ---

    def assert_control(self) -> None:
        """
        Fail unless each request that a job's slot must get no answer to is answered when the host itself asks. Without
        that, a slot's silence would prove nothing.

        :raises CheckFailed: If a check is missing or there twice, there is another, or a result has an address.
        :raises AssertionError: If the checks didn't run, or one isn't answered.
        """
        script = Path(runnerd_slot_checks.__file__).read_bytes()
        packed = base64.b64encode(gzip.compress(script)).decode()
        code, stdout, stderr = self._instance.execute_command(
            f"echo {packed} | base64 --decode | gunzip | python3 - control",
            execution_timeout=300,
        )
        assert stdout, f"{self.instance_id}: exit {code}, and no result: {stderr}"
        results = Checks.read(stdout, SlotReach([], Requests()).control.names)
        for name, result in results.items():
            LOG.info("%s, from the host itself: %s: %s", self.instance_id, name, result)
        assert code == 0, f"{self.instance_id}: exit {code}: {stderr}"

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
            "disk": f"{facts['slot_disk_gb']}G",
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

    def assert_slots(self, facts: Dict) -> None:
        """
        Fail unless the host's VMs are the pool's slots and no other, each running, with a slot's vCPUs, and by its own
        count a slot's memory and disk, less what the kernel and the file system keep.

        :param facts: The ``runnerd`` fact of the pool's user data.
        :raises AssertionError: If something differs. A slot that is being restored after a job isn't running: it gets
            ``SLOTS_TIMEOUT`` seconds.
        """
        names = {f"runnerd-{number}" for number in range(1, facts["slots"] + 1)}
        deadline = monotonic() + self.SLOTS_TIMEOUT
        while True:
            slots = self.slots
            assert (
                set(slots) == names
            ), f"{self.instance_id} has the VMs {sorted(slots)}"
            states = {name: slot["state"] for name, slot in slots.items()}
            if set(states.values()) == {"Running"}:
                break
            assert monotonic() < deadline, states
            sleep(10)
        sizes = {
            name: (
                int(slot["cpu_count"]),
                int(slot["memory"]["total"]) / 2**30,
                max(int(disk["total"]) for disk in slot["disks"].values()) / 2**30,
            )
            for name, slot in slots.items()
        }
        LOG.info(
            "%s: each slot's vCPUs, and GiB of memory and disk: %s",
            self.instance_id,
            sizes,
        )
        least = 1 - self.SLOT_OVERHEAD
        memory_gb, disk_gb = facts["slot_memory_gb"], facts["slot_disk_gb"]
        for name, (vcpus, memory, disk) in sizes.items():
            assert vcpus == facts["slot_vcpus"], f"{name}: {vcpus} vCPUs"
            assert least * memory_gb < memory <= memory_gb, f"{name}: {memory} GiB"
            assert least * disk_gb < disk <= disk_gb, f"{name}: a disk of {disk} GiB"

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

    def bootstrap_lines(self, start: HostStart) -> List[str]:
        """
        :param start: The host's start, once cloud-init is done.
        :return: The first line of the bootstrap's log, those that the start was read from, and the last one.
        """
        first, last = HostStart.clean(
            self.output(f"grep . {self.CLOUD_INIT_LOG} | sed -n '1p; $p'")
        )
        return [first, *start.lines, last]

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

    def report_start(self) -> HostStart:
        """
        Log how the host started, and warn of each step of ``ih-github runnerd-host`` that failed on the way. Puppet's
        second run goes on from such a step, so the host can get ready all the same, and the reason is in a log that
        ends with the host.

        :return: The host's start.
        """
        start = self.start
        for line in start.summary:
            LOG.info("%s: %s", self.instance_id, line)
        for failure in start.failures:
            LOG.warning(
                "%s got ready only in Puppet's second run: %s",
                self.instance_id,
                self.SECRET_RE.sub("[redacted]", failure),
            )
        if start.failures:
            # Less than SSM returns: 24,000 characters.
            said = self.output(
                f"grep -a -m 1 -B 60 ': failed after ' {self.CLOUD_INIT_LOG} | tail -c 20000"
            )
            LOG.warning(
                "%s, up to the first failure:\n%s",
                self.instance_id,
                self.SECRET_RE.sub("[redacted]", "\n".join(HostStart.clean(said))),
            )
        return start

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

"""
How a runnerd host started, by its own bootstrap log (SEC-95, slice 5): where it got its slot image from, how long each
step took, and when Puppet and the ready script had their turns.

The log is ``/var/log/cloud-init-output.log``. Puppet repeats there what ``ih-github runnerd-host`` says, each line with
a prefix of its own and in color, so the lines are found by their messages.
"""

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, List

LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class SlotImageReport:
    """
    What ``ih-github runner-slot-image`` says at its end.

    :param image_id: The image's ID: 64 hex digits, from what the image is made of.
    :param how: How the host got it.
    :param size: Its size, in bytes.
    :param seconds: How long each step took, by its name: ``built``, ``uploaded``, ``downloaded`` and others.
    """

    image_id: str
    how: str
    size: int
    seconds: Dict[str, float]


class HostStart:
    """
    A host's start.

    :param log: The bootstrap's log, or its lines that match ``LINES``.
    :param booted: When the host booted.
    """

    #: What finds the lines that this reads, as grep's extended expression. The whole log is more than SSM returns.
    LINES = (
        "runnerd-ready: |: The run |: begins|: done \\(|: nothing to do \\(|: failed after "
        "|image came with its slots|has to make its slots|: runnerd is started"
        "|The slot image |building the slot image|waiting for another host"
    )
    BUILT = "built here and uploaded"
    DOWNLOADED = "downloaded"
    #: The step of ``ih-github runnerd-host`` that builds or downloads the slot image.
    IMAGE_STEP = "get the slot image"
    #: Puppet's colors.
    _COLOR_RE = re.compile(r"\x1b\[[0-9;]*m")
    _STEP_RE = re.compile(
        r": (?P<name>[^:]+): (?:(?:done|nothing to do) \((?P<seconds>\d+) s\)$|failed after (?P<failed>\d+) s, )"
    )
    _FAILED_RE = re.compile(r": (?P<failure>[^:]+: failed after \d+ s, .*)$")
    #: A step's first line, and the line after the last step, each with its time, in UTC as ih-puppet's.
    _BEGAN_RE = re.compile(
        r"returns: (?P<time>\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+: \w+: .*: (?P<name>[^:]+): begins$"
    )
    _STARTED_RE = re.compile(
        r"returns: (?P<time>\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+: \w+: .*: runnerd is started\.$"
    )
    _IMAGE_RE = re.compile(
        r"The slot image (?P<id>[0-9a-f]{64}) is at \S+: (?P<how>.+), (?P<size>\d+) bytes\. Steps: (?P<steps>.*)\.$"
    )
    _IMAGE_STEP_RE = re.compile(r"(?P<name>[^,]+?) in (?P<seconds>[0-9.]+) s(?:, |$)")
    #: ih-puppet's last line, whose time is in the host's zone, UTC.
    _PUPPET_RE = re.compile(
        r"^(?P<time>\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+: \w+: .*: The run (?P<result>.+)$"
    )
    _READY_RE = re.compile(
        r"every slot's runner has listened, (?P<script>\d+) s after this script began, (?P<boot>\d+) s after boot"
    )

    def __init__(self, log: str, booted: datetime) -> None:
        self._lines = self.clean(log)
        self._booted = booted

    # --- Public properties ---

    @property
    def command_began(self) -> datetime:
        """
        :return: When ``ih-github runnerd-host`` began its first step.
        :raises AssertionError: If it didn't.
        """
        return self.step_began()

    @property
    def command_ended(self) -> datetime:
        """
        :return: When ``ih-github runnerd-host`` had started runnerd, its last step.
        :raises AssertionError: If it didn't.
        """
        for line in self._lines:
            if match := self._STARTED_RE.search(line):
                return self._utc(match["time"])
        raise AssertionError(f"The host command didn't start runnerd: {self._lines}")

    @property
    def failures(self) -> List[str]:
        """
        :return: What the steps of ``ih-github runnerd-host`` said that failed. The bootstrap runs Puppet twice, so a
            host can get ready all the same: its second run goes on from the step that failed.
        """
        return [
            match["failure"]
            for line in self._lines
            if (match := self._FAILED_RE.search(line))
        ]

    @property
    def lines(self) -> List[str]:
        """
        :return: The log's lines, without colors.
        """
        return list(self._lines)

    @property
    def puppet_ended(self) -> datetime:
        """
        :return: When the bootstrap's Puppet run ended.
        :raises AssertionError: If it didn't, or it failed.
        """
        runs = [match for line in self._lines if (match := self._PUPPET_RE.match(line))]
        assert runs, f"The bootstrap's Puppet run didn't end: {self._lines}"
        assert runs[-1]["result"].startswith(
            "succeeded, and some resources were changed"
        ) or runs[-1]["result"].startswith("succeeded with no changes"), runs[-1][0]
        return self._utc(runs[-1]["time"])

    @property
    def ready_began(self) -> datetime:
        """
        :return: When the ready script began.
        :raises AssertionError: If it doesn't say that every slot's runner has listened.
        """
        found = [
            match for line in self._lines if (match := self._READY_RE.search(line))
        ]
        assert found, f"The ready script didn't see every runner listen: {self._lines}"
        return self._booted + timedelta(
            seconds=int(found[-1]["boot"]) - int(found[-1]["script"])
        )

    @property
    def slot_image(self) -> SlotImageReport:
        """
        :return: How the host got its slot image.
        :raises AssertionError: If it doesn't say so, or says it twice.
        """
        found = [
            match for line in self._lines if (match := self._IMAGE_RE.search(line))
        ]
        assert len(found) == 1, f"{len(found)} reports of a slot image: {self._lines}"
        return SlotImageReport(
            image_id=found[0]["id"],
            how=found[0]["how"],
            size=int(found[0]["size"]),
            seconds={
                step["name"]: float(step["seconds"])
                for step in self._IMAGE_STEP_RE.finditer(found[0]["steps"])
            },
        )

    @property
    def steps(self) -> Dict[str, int]:
        """
        :return: How long each step of ``ih-github runnerd-host`` took, in seconds, by its name: in all, if Puppet's
            second run did it again.
        """
        steps: Dict[str, int] = {}
        for line in self._lines:
            if match := self._STEP_RE.search(line):
                seconds = int(match["seconds"] or match["failed"])
                steps[match["name"]] = steps.get(match["name"], 0) + seconds
        return steps

    @property
    def summary(self) -> List[str]:
        """
        :return: The steps' times and the image's, a line for each, for the log.
        """
        report = self.slot_image
        return [f"{name}: {seconds} s" for name, seconds in self.steps.items()] + [
            f"slot image {report.how}, {report.size} bytes: "
            + ", ".join(
                f"{name} in {seconds} s" for name, seconds in report.seconds.items()
            )
        ]

    # --- Public methods ---

    def assert_built(self) -> SlotImageReport:
        """
        :return: How the host got its slot image: it built it, and uploaded it.
        :raises AssertionError: If it got it otherwise.
        """
        report = self.slot_image
        assert report.how == self.BUILT, report
        assert {"built", "uploaded"} <= set(report.seconds), report
        assert "downloaded" not in report.seconds, report
        return report

    def assert_downloaded(self, first: "HostStart") -> SlotImageReport:
        """
        Fail unless the host downloaded the slot image that another one built, and built none.

        :param first: The start of the host that built it.
        :return: How this host got it.
        :raises AssertionError: If it got it otherwise, it is another image, or the step took more than half of the
            time that it took the first host.
        """
        report = self.slot_image
        built = first.slot_image
        assert report.how == self.DOWNLOADED, report
        assert "built" not in report.seconds, report
        builds = [line for line in self._lines if "building the slot image" in line]
        assert not builds, builds
        assert (report.image_id, report.size) == (
            built.image_id,
            built.size,
        ), f"{report}, and the first host built {built}"
        took, first_took = self.steps[self.IMAGE_STEP], first.steps[self.IMAGE_STEP]
        assert (
            took * 2 < first_took
        ), f"The download took {took} s, and the build and the upload {first_took} s: hardly a difference"
        return report

    @classmethod
    def clean(cls, log: str) -> List[str]:
        """
        :param log: A bootstrap's log.
        :return: Its lines, without Puppet's colors.
        """
        return [cls._COLOR_RE.sub("", line).rstrip() for line in log.splitlines()]

    def step_began(self, name: str = "") -> datetime:
        """
        :param name: The name of a step of ``ih-github runnerd-host``. Left out: its first one, whatever its name.
        :return: When the step began, the first time that it did.
        :raises AssertionError: If it didn't.
        """
        for line in self._lines:
            if (match := self._BEGAN_RE.search(line)) and name in ("", match["name"]):
                return self._utc(match["time"])
        raise AssertionError(
            f"The host command's step {name!r} didn't begin: {self._lines}"
        )

    def times(self, launched: datetime, in_service: datetime) -> Dict[str, int]:
        """
        :param launched: When EC2 launched the host.
        :param in_service: When its group had it in service.
        :return: The seconds from the launch to the host command's start, its slot image step and its end, to Puppet's
            end, to the ready script's start and to in service.
        """
        return {
            name: round((when - launched).total_seconds())
            for name, when in (
                ("the host command's start", self.command_began),
                ("the slot image's step", self.step_began(self.IMAGE_STEP)),
                ("the host command's end", self.command_ended),
                ("Puppet's end", self.puppet_ended),
                ("the ready script's start", self.ready_began),
                ("in service", in_service),
            )
        }

    # --- Private methods ---

    @staticmethod
    def _utc(time: str) -> datetime:
        """
        :param time: A log line's time, to the second.
        :return: That time, in UTC, the hosts' time zone.
        """
        return datetime.strptime(time, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)

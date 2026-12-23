"""
The runnerd host's ready script (SEC-95, slice 2), without AWS: ``files/runnerd-ready.sh.tftpl``, rendered by Terraform
and run with stand-ins for ``aws``, ``journalctl`` and ``ec2metadata``.

The script completes the group's launch hook once every slot's runner has listened for a job, this boot. The journal
lines here are runnerd's own format: its timestamp and level, the slot, and what runnerd or the slot's runner says.
"""

import json
import re
import subprocess
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import pytest

REPOSITORY = Path(__file__).resolve().parent.parent
TEMPLATE = REPOSITORY / "files" / "runnerd-ready.sh.tftpl"
INSTANCE_ID = "i-0123456789abcdef0"
GROUP = "actions-runner-runnerd-AbCdEf"
HOOK = "ready"
REGION = "us-west-2"
HEARTBEAT = "record-lifecycle-action-heartbeat"
COMPLETE = "complete-lifecycle-action"

# Each stand-in writes the call's arguments, one call a line, to calls.<name>.
STAND_IN_AWS = """#!/bin/bash
echo "$*" >> "$STAND_INS/calls.aws"
operation=$2
failures=$(cat "$STAND_INS/failures.$operation" 2> /dev/null || echo 0)
if [ "$failures" -gt 0 ]; then
    echo $((failures - 1)) > "$STAND_INS/failures.$operation"
    echo "An error occurred (Throttling) when calling the $operation operation" >&2
    exit 254
fi
"""
# The nth call prints journal.<n>, and every call after the last one prints that one again. An empty file named
# journal.<n>.fails makes the nth call fail.
STAND_IN_JOURNALCTL = """#!/bin/bash
echo "$*" >> "$STAND_INS/calls.journalctl"
n=$(wc -l < "$STAND_INS/calls.journalctl")
if [ -e "$STAND_INS/journal.$((n)).fails" ]; then
    echo "Failed to open the journal" >&2
    exit 1
fi
while [ ! -e "$STAND_INS/journal.$((n))" ] && [ "$n" -gt 1 ]; do n=$((n - 1)); done
cat "$STAND_INS/journal.$((n))"
"""
STAND_IN_EC2METADATA = f"""#!/bin/bash
echo "$*" >> "$STAND_INS/calls.ec2metadata"
echo {INSTANCE_ID}
"""


class ReadyScript:
    """
    The rendered script, and the stand-ins it runs with.

    :param directory: A directory for them, empty.
    :param slots: The host's slots.
    :param wait_seconds: How long the script waits for the runners.
    """

    def __init__(self, directory: Path, slots: int = 3, wait_seconds: int = 30):
        self._directory = directory
        self._script = directory / "runnerd-ready"
        self._script.write_text(
            self._render(
                {
                    "REGION": REGION,
                    "ASG_NAME": GROUP,
                    "HOOK_NAME": HOOK,
                    "SLOTS": slots,
                    "WAIT_SECONDS": wait_seconds,
                    "POLL_SECONDS": 0,
                    "RETRY_SECONDS": 0,
                }
            )
        )
        for name, content in (
            ("aws", STAND_IN_AWS),
            ("journalctl", STAND_IN_JOURNALCTL),
            ("ec2metadata", STAND_IN_EC2METADATA),
        ):
            stand_in = directory / name
            stand_in.write_text(content)
            stand_in.chmod(0o755)

    # --- Public properties ---

    @property
    def aws_calls(self) -> List[str]:
        """
        :return: The arguments of each ``aws`` call, in order.
        """
        return self._calls("aws")

    @property
    def journal_calls(self) -> List[str]:
        """
        :return: The arguments of each ``journalctl`` call, in order.
        """
        return self._calls("journalctl")

    @property
    def operations(self) -> List[str]:
        """
        :return: Each ``aws autoscaling`` call's operation, with the result it gives, if any.
        """
        operations = []
        for call in self.aws_calls:
            result = re.search(r"--lifecycle-action-result (\S+)", call)
            operations.append(
                " ".join([call.split()[1]] + ([result.group(1)] if result else []))
            )
        return operations

    # --- Public methods ---

    def fail(self, operation: str, times: int) -> None:
        """
        Make an ``aws autoscaling`` operation fail before it works.

        :param operation: The operation.
        :param times: How many calls fail.
        """
        (self._directory / f"failures.{operation}").write_text(str(times))

    def fail_journal(self, call: int) -> None:
        """
        Make one ``journalctl`` call fail.

        :param call: Which one, from 1.
        """
        (self._directory / f"journal.{call}.fails").touch()

    def journal(self, *readings: Sequence[str]) -> None:
        """
        Set what each reading of runnerd's journal returns. The last one stays.

        :param readings: The journal's lines, one list a reading.
        """
        for number, lines in enumerate(readings, start=1):
            (self._directory / f"journal.{number}").write_text(
                "".join(f"{line}\n" for line in lines)
            )

    @staticmethod
    def line(slot: int, text: str) -> str:
        """
        :param slot: The slot's number.
        :param text: What runnerd, or the slot's runner, says.
        :return: The line as runnerd logs it.
        """
        return f"2026-12-22 18:00:00,123 INFO [runnerd-{slot}] {text}"

    @staticmethod
    def listening(slot: int) -> str:
        """
        :param slot: The slot's number.
        :return: The slot's runner's line once it listens.
        """
        return ReadyScript.line(slot, "2026-12-22 18:00:01Z: Listening for Jobs")

    @staticmethod
    def registered(slot: int) -> str:
        """
        :param slot: The slot's number.
        :return: runnerd's line about a runner it has registered.
        """
        return ReadyScript.line(
            slot,
            f"registered {INSTANCE_ID}-{slot}-0a1b2c3d (runner 4{slot}): waiting for a job",
        )

    def run(self) -> subprocess.CompletedProcess:
        """
        :return: The script's run, with everything it printed in ``stdout``.
        """
        return subprocess.run(
            ["bash", str(self._script)],
            env={
                "PATH": f"{self._directory}:/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
                "STAND_INS": str(self._directory),
            },
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=60,
        )

    # --- Private methods ---

    def _calls(self, name: str) -> List[str]:
        """
        :param name: A stand-in.
        :return: The arguments of each call of it, in order.
        """
        calls = self._directory / f"calls.{name}"
        return calls.read_text().splitlines() if calls.exists() else []

    def _render(self, values: Dict) -> str:
        """
        Render the template as the module does: with Terraform's ``templatefile``.

        :param values: The template's values.
        :return: The script.
        """
        expression = (
            f"jsonencode(templatefile({json.dumps(str(TEMPLATE))}, "
            f"jsondecode({json.dumps(json.dumps(values))})))"
        )
        rendered = subprocess.run(
            ["terraform", "console", "-no-color"],
            cwd=self._directory,
            input=expression,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert rendered.returncode == 0, rendered.stderr
        return json.loads(json.loads(rendered.stdout))


@pytest.fixture()
def ready(tmp_path: Path) -> ReadyScript:
    """
    :return: The script for three slots.
    """
    return ReadyScript(tmp_path)


def test_every_slot_listens(ready: ReadyScript) -> None:
    """
    A heartbeat first, then the wait, then CONTINUE: once, and only after the last slot's runner has listened.
    """
    ready.journal(
        [],
        [
            ReadyScript.registered(1),
            ReadyScript.registered(2),
            ReadyScript.listening(1),
        ],
        [
            ReadyScript.registered(1),
            ReadyScript.registered(2),
            ReadyScript.listening(1),
            ReadyScript.listening(2),
            ReadyScript.registered(3),
        ],
        [
            ReadyScript.listening(1),
            ReadyScript.listening(2),
            ReadyScript.registered(3),
            ReadyScript.listening(3),
        ],
    )
    run = ready.run()
    assert run.returncode == 0, run.stdout
    assert ready.operations == [HEARTBEAT, f"{COMPLETE} CONTINUE"], run.stdout
    # It read the journal until the fourth reading, the first with every slot.
    assert len(ready.journal_calls) == 4, run.stdout


def test_calls_name_the_region_the_group_the_hook_and_the_instance(
    ready: ReadyScript,
) -> None:
    """
    The host's role can't look its group up: every call names all four.
    """
    ready.journal(
        [ReadyScript.listening(1), ReadyScript.listening(2), ReadyScript.listening(3)]
    )
    run = ready.run()
    assert run.returncode == 0, run.stdout
    for call in ready.aws_calls:
        for argument in (
            f"--region {REGION}",
            f"--auto-scaling-group-name {GROUP}",
            f"--lifecycle-hook-name {HOOK}",
            f"--instance-id {INSTANCE_ID}",
        ):
            assert argument in call, call


def test_only_runnerds_journal_of_this_boot_counts(ready: ReadyScript) -> None:
    """
    The image carries the journal of the instance it was made on, so the script asks for this boot's lines only.
    """
    ready.journal(
        [ReadyScript.listening(1), ReadyScript.listening(2), ReadyScript.listening(3)]
    )
    run = ready.run()
    assert run.returncode == 0, run.stdout
    for call in ready.journal_calls:
        assert "--boot" in call.split(), call
        assert "--unit runnerd.service" in call, call


def test_a_slot_that_never_listens_abandons(tmp_path: Path) -> None:
    """
    The wait runs out: ABANDON and exit 1, and the log says what each slot did.
    """
    ready = ReadyScript(tmp_path, wait_seconds=1)
    ready.journal(
        [
            ReadyScript.listening(1),
            ReadyScript.line(2, "restoring the clean snapshot"),
            ReadyScript.line(2, "failed; retrying in 60 s"),
            ReadyScript.listening(3),
        ]
    )
    run = ready.run()
    assert run.returncode == 1, run.stdout
    assert ready.operations == [HEARTBEAT, f"{COMPLETE} ABANDON"], run.stdout
    assert "slot runnerd-1: its runner listened" in run.stdout
    assert "slot runnerd-2: its runner didn't listen" in run.stdout
    assert "[runnerd-2] failed; retrying in 60 s" in run.stdout
    assert "slot runnerd-3: its runner listened" in run.stdout


def test_an_empty_journal_abandons(tmp_path: Path) -> None:
    """
    runnerd never started: every slot is reported, and the script still abandons.
    """
    ready = ReadyScript(tmp_path, wait_seconds=1)
    ready.journal([])
    run = ready.run()
    assert run.returncode == 1, run.stdout
    assert ready.operations == [HEARTBEAT, f"{COMPLETE} ABANDON"], run.stdout
    assert run.stdout.count("its runner didn't listen") == 3, run.stdout


def test_a_slot_that_listens_twice_is_one_slot(tmp_path: Path) -> None:
    """
    Three lines from two slots aren't three slots.
    """
    ready = ReadyScript(tmp_path, wait_seconds=1)
    ready.journal(
        [
            ReadyScript.listening(1),
            ReadyScript.listening(2),
            ReadyScript.registered(1),
            ReadyScript.listening(1),
        ]
    )
    run = ready.run()
    assert run.returncode == 1, run.stdout
    assert ready.operations[-1] == f"{COMPLETE} ABANDON", run.stdout


def test_a_slot_that_took_a_job_has_listened(ready: ReadyScript) -> None:
    """
    A slot that takes a job before the last slot listens has listened once: the host is ready.
    """
    ready.journal(
        [
            ReadyScript.listening(1),
            ReadyScript.line(1, "2026-12-22 18:00:05Z: Running job: build"),
            ReadyScript.listening(2),
        ],
        [
            ReadyScript.listening(1),
            ReadyScript.line(1, "2026-12-22 18:00:05Z: Running job: build"),
            ReadyScript.listening(2),
            ReadyScript.listening(3),
        ],
    )
    run = ready.run()
    assert run.returncode == 0, run.stdout
    assert ready.operations == [HEARTBEAT, f"{COMPLETE} CONTINUE"], run.stdout


@pytest.mark.parametrize(
    "line",
    [
        # Registered, and not listening yet.
        ReadyScript.registered(3),
        # Another slot's, whose number starts with the same digit.
        ReadyScript.listening(33),
        # Not a slot's line.
        "2026-12-22 18:00:00,123 INFO Listening for Jobs",
        # A line that goes on after the words.
        ReadyScript.line(3, "2026-12-22 18:00:01Z: Listening for Jobs failed"),
        # Another slot's job, whose name has this slot and the words in it.
        ReadyScript.line(
            1,
            "2026-12-22 18:00:05Z: Running job: x [runnerd-3] y: Listening for Jobs",
        ),
        # A line that another slot's job appended to its runner's log.
        ReadyScript.line(1, "[runnerd-3] 2026-12-22 18:00:05Z: Listening for Jobs"),
        # The slot and the words, and not runnerd's line from its start.
        "[runnerd-3] 2026-12-22 18:00:01Z: Listening for Jobs",
        # Something other than the runner's time before the words.
        ReadyScript.line(3, "Running job: x: Listening for Jobs"),
    ],
)
def test_other_lines_are_not_a_slot_that_listens(tmp_path: Path, line: str) -> None:
    """
    Only the slot's own runner, saying that it listens, counts.
    """
    ready = ReadyScript(tmp_path, wait_seconds=1)
    ready.journal([ReadyScript.listening(1), ReadyScript.listening(2), line])
    run = ready.run()
    assert run.returncode == 1, run.stdout
    assert ready.operations[-1] == f"{COMPLETE} ABANDON", run.stdout


@pytest.mark.parametrize("operation", [HEARTBEAT, COMPLETE])
def test_a_failed_call_is_logged_and_tried_again(
    ready: ReadyScript, operation: str
) -> None:
    """
    A call that fails twice and then works: the third try counts, and the log has both failures.
    """
    ready.fail(operation, times=2)
    ready.journal(
        [ReadyScript.listening(1), ReadyScript.listening(2), ReadyScript.listening(3)]
    )
    run = ready.run()
    assert run.returncode == 0, run.stdout
    tries = [call for call in ready.operations if call.startswith(operation)]
    assert len(tries) == 3, run.stdout
    assert ready.operations[-1] == f"{COMPLETE} CONTINUE", run.stdout
    assert run.stdout.count("failed, try ") == 2, run.stdout


def test_a_failed_journal_read_is_tried_again(ready: ReadyScript) -> None:
    """
    A journalctl that fails is no answer: neither a listening slot nor the end of the wait.
    """
    ready.journal(
        [],
        [ReadyScript.listening(1), ReadyScript.listening(2), ReadyScript.listening(3)],
    )
    ready.fail_journal(1)
    run = ready.run()
    assert run.returncode == 0, run.stdout
    assert ready.operations == [HEARTBEAT, f"{COMPLETE} CONTINUE"], run.stdout


def test_a_heartbeat_that_never_works_doesnt_end_the_host(ready: ReadyScript) -> None:
    """
    Without its heartbeat the hook has less time left, and may still have enough: the script goes on.
    """
    ready.fail(HEARTBEAT, times=1000)
    ready.journal(
        [ReadyScript.listening(1), ReadyScript.listening(2), ReadyScript.listening(3)]
    )
    run = ready.run()
    assert run.returncode == 0, run.stdout
    assert ready.operations[-1] == f"{COMPLETE} CONTINUE", run.stdout


def test_an_action_that_cant_be_completed_fails_the_bootstrap(
    ready: ReadyScript,
) -> None:
    """
    The group is already ending the host, say, and has no launch action any more: the script gives up, and exits 1.
    """
    ready.fail(COMPLETE, times=1000)
    ready.journal(
        [ReadyScript.listening(1), ReadyScript.listening(2), ReadyScript.listening(3)]
    )
    run = ready.run()
    assert run.returncode == 1, run.stdout
    assert set(ready.operations) == {HEARTBEAT, f"{COMPLETE} CONTINUE"}, run.stdout


def test_the_wait_fits_in_the_hook() -> None:
    """
    From the heartbeat on, the longest wait and every try of the last call end before the hook times out.
    """
    module_locals = (REPOSITORY / "locals.tf").read_text()

    def number(name: str, text: str = module_locals) -> int:
        match: Optional[re.Match] = re.search(rf"\b{name}\s*=\s*(\d+)\b", text)
        assert match, f"{name} isn't set to a number"
        return int(match.group(1))

    script = TEMPLATE.read_text()
    tries, call_timeout = number("tries", script), number("call_seconds", script)
    longest = (
        number("runnerd_ready_wait_seconds")
        + number("runnerd_ready_poll_seconds")
        + tries * (call_timeout + number("runnerd_ready_retry_seconds"))
    )
    assert longest < number("runnerd_launch_hook_timeout")

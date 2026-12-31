"""
What CI's public log gets of the tests' output: everything but AWS account IDs and ARNs (issue #135).
"""

import os
import select
import signal
import subprocess
import sys
from pathlib import Path
from textwrap import dedent
from typing import List

import pytest

from tests.redacted_output import RedactedOutput

ROOT = Path(__file__).resolve().parent.parent
ACCOUNT = "123456789012"
KEY_ARN = f"arn:aws:kms:us-east-1:{ACCOUNT}:key/1234abcd-12ab-34cd-56ef-1234567890ab"


class Redacted:
    """
    Commands run through ``tests.redacted_output``, as ``make test`` runs pytest.
    """

    @staticmethod
    def start(script: str) -> subprocess.Popen:
        """
        :param script: A Python script, the command to run.
        :return: The running process. The command reads this one's standard input, until ``communicate`` closes it.
        """
        return subprocess.Popen(
            [
                sys.executable,
                "-m",
                "tests.redacted_output",
                sys.executable,
                "-u",
                "-c",
                dedent(script),
            ],
            cwd=ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )


@pytest.mark.parametrize(
    "text, expected",
    [
        # Terraform's plan, apply and destroy.
        (
            f'  + kms_master_key_id = "{KEY_ARN}"',
            '  + kms_master_key_id = "<ARN>"',
        ),
        (
            f'  - "account" = "{ACCOUNT}" -> null',
            '  - "account" = "<account>" -> null',
        ),
        (
            f"aws_sns_topic.alarms: Destroying... [id=arn:aws:sns:us-east-1:{ACCOUNT}:a-alarms]",
            "aws_sns_topic.alarms: Destroying... [id=<ARN>]",
        ),
        (
            f'"aws:SourceArn" = "arn:aws:cloudwatch:us-east-1:{ACCOUNT}:alarm:*"',
            '"aws:SourceArn" = "<ARN>"',
        ),
        # A policy as JSON in a string, and a Python literal.
        (
            f'{{\\"AWS\\":\\"arn:aws:iam::{ACCOUNT}:root\\"}}',
            '{\\"AWS\\":\\"<ARN>\\"}',
        ),
        (f"['{KEY_ARN}', '{ACCOUNT}']", "['<ARN>', '<account>']"),
        (f"\\narn:aws:iam::{ACCOUNT}:role/a", "\\n<ARN>"),
        # Errors of AWS and of Terraform.
        (
            f"User: arn:aws:sts::{ACCOUNT}:assumed-role/tester/ci is not authorized",
            "User: <ARN> is not authorized",
        ),
        (
            f"detaching IAM Policy ({KEY_ARN}) from a role",
            "detaching IAM Policy (<ARN>)" " from a role",
        ),
        # In names, in URLs, and in the other partitions.
        (f"bucket-{ACCOUNT}-logs_{ACCOUNT}_a", "bucket-<account>-logs_<account>_a"),
        (
            f"https://sqs.us-east-1.amazonaws.com/{ACCOUNT}/queue",
            "https://sqs.us-east-1.amazonaws.com/<account>/queue",
        ),
        (f"?TopicArn=arn%3Aaws%3Asns%3Aus-east-1%3A{ACCOUNT}%3Aa&b", "?TopicArn=<ARN>"),
        (f"arn:aws-us-gov:iam::{ACCOUNT}:role/a", "<ARN>"),
        ("arn:aws:iam::aws:policy/ReadOnlyAccess", "<ARN>"),
    ],
)
def test_identifiers_are_taken_out(text: str, expected: str) -> None:
    """
    :param text: What a test's run prints.
    :param expected: The same in CI's log.
    """
    assert RedactedOutput.redact(text) == expected


@pytest.mark.parametrize(
    "line",
    [
        "INFO: tests.conftest:test_module.test_runnerd_mode():533: 11s: an alarm of the module published to the "
        "module's topic, which has the module's own key",
        "11r: /runnerd/actions-runner-runnerd-j4JIj5 has the 1007 lines of the bootstrap's output of "
        "i-0c6e5a2d6518d9c13, read with the test's own role",
        "Destroy complete! Resources: 55 destroyed.",
        "aws_kms_key.this: Still destroying... [id=1234abcd-12ab-34cd-56ef-1234567890ab, 00m10s elapsed]",
        # Milliseconds, and a name that Terraform makes from the time.
        '"stateUpdateTimestamp": 1798677283835',
        "terraform-20261230221536123400000001",
        "=== 562 passed, 2 deselected in 7651.63s (2:07:31) ===",
    ],
)
def test_the_rest_stays(line: str) -> None:
    """
    The live tests' proofs must be readable in CI's log.

    :param line: A line without an identifier.
    """
    assert RedactedOutput.redact(line) == line


def test_both_streams_are_redacted_in_order() -> None:
    """Terraform's errors come on standard error, and bytes that aren't text must not end the run."""
    process = Redacted.start(f"""
        import sys
        print("out {KEY_ARN}")
        print("err {ACCOUNT}", file=sys.stderr)
        sys.stdout.buffer.write(b"\\xff {ACCOUNT} \\xc3\\xa9\\n")
        sys.stdout.buffer.flush()
        print("no newline {ACCOUNT}", end="")
        """)
    output, errors = process.communicate(timeout=60)
    assert output == (
        b"out <ARN>\nerr <account>\n\xff <account> \xc3\xa9\nno newline <account>"
    )
    assert errors == b""
    assert process.returncode == 0


@pytest.mark.parametrize("status", [0, 1, 2, 5])
def test_the_exit_status_is_the_commands(status: int) -> None:
    """
    A failed test must fail CI.

    :param status: The command's exit status.
    """
    process = Redacted.start(f"raise SystemExit({status})")
    process.communicate(timeout=60)
    assert process.returncode == status


def test_a_killed_command_fails() -> None:
    """A command that a signal ended has the status that a shell gives it."""
    process = Redacted.start("import os; os.kill(os.getpid(), 9)")
    process.communicate(timeout=60)
    assert process.returncode == 128 + signal.SIGKILL


def test_a_line_is_there_at_once() -> None:
    """A run takes hours: its log can't wait for the end."""
    process = Redacted.start("""
        import sys
        print("first")
        sys.stdin.read()
        print("last")
        """)
    is_there, _, _ = select.select([process.stdout], [], [], 30)
    # The command goes on until now.
    output, _ = process.communicate(timeout=60)
    assert is_there
    assert output == b"first\nlast\n"


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
def test_a_signal_leaves_the_command_its_clean_up(number: signal.Signals) -> None:
    """
    A stopped run still destroys what it made, and the log has it to the end.

    :param number: The signal that this process gets.
    """
    process = Redacted.start("""
        import signal, sys, time
        def stop(*_):
            print("destroying")
            time.sleep(0.5)
            print("destroyed 123456789012")
            sys.exit(3)
        signal.signal(signal.SIGTERM, stop)
        print("ready")
        time.sleep(3)
        stop()
        """)
    assert process.stdout.readline() == b"ready\n"
    process.send_signal(number)
    output, _ = process.communicate(timeout=60)
    assert output == b"destroying\ndestroyed <account>\n"
    assert process.returncode == 3


@pytest.mark.parametrize(
    "status, expected, message",
    [(0, 1, b"The command succeeded, but its output was lost"), (3, 3, b"")],
    ids=["succeeded", "failed"],
)
def test_a_lost_reader_leaves_the_command_its_clean_up(
    tmp_path: Path, status: int, expected: int, message: bytes
) -> None:
    """
    The command runs to its end when nobody reads the log any more: a ``terraform destroy`` that can't print stops half
    way. A run whose log is lost fails, and a failed one keeps its status.

    :param tmp_path: Pytest's temporary directory.
    :param status: The command's exit status.
    :param expected: The exit status of the whole.
    :param message: What standard error begins with.
    """
    marker = tmp_path / "destroyed"
    process = Redacted.start(f"""
        import pathlib, sys
        print("ready")
        sys.stdin.read()
        for number in range(10000):
            print("destroying", number)
        pathlib.Path({str(marker)!r}).touch()
        sys.exit({status})
        """)
    assert process.stdout.readline() == b"ready\n"
    process.stdout.close()
    process.stdin.close()
    errors = process.stderr.read()
    assert process.wait(timeout=60) == expected
    assert marker.exists()
    assert errors.startswith(message) and errors.count(b"\n") == bool(message)


class MakeTest:
    """
    ``make test`` as CI runs it, with a stand-in for pytest.

    :param directory: Where to put the stand-in.
    :param status: The stand-in's exit status.
    """

    def __init__(self, directory: Path, status: int) -> None:
        stand_in = directory / "pytest"
        stand_in.write_text(
            f'#!/bin/sh\necho "$@"\necho "Error: {KEY_ARN}" >&2\nexit {status}\n',
            encoding="utf-8",
        )
        stand_in.chmod(0o755)
        self._path = [str(directory), str(Path(sys.executable).parent)]

    def run(self) -> subprocess.CompletedProcess:
        """
        :return: The finished ``make``, with both of its streams in its output.
        """
        # Not a make of the make that runs this test.
        environment = {
            name: value
            for name, value in os.environ.items()
            if name not in ("MAKEFLAGS", "MAKELEVEL", "MFLAGS")
        }
        path: List[str] = [*self._path, environment["PATH"]]
        return subprocess.run(
            ["make", "test"],
            cwd=ROOT,
            env={
                **environment,
                "PATH": os.pathsep.join(path),
                "CI_TEST_TOKEN": "token",
            },
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=60,
            check=False,
        )


@pytest.mark.parametrize("status", [0, 1])
def test_make_test_prints_no_identifier(tmp_path: Path, status: int) -> None:
    """
    CI runs ``make test``: neither make's echo of the command, nor pytest's arguments, output or errors may have one,
    and a failed pytest fails it.

    :param tmp_path: Pytest's temporary directory.
    :param status: Pytest's exit status.
    """
    make = MakeTest(tmp_path, status).run()
    assert "--test-role-arn=<ARN>" in make.stdout
    assert "Error: <ARN>" in make.stdout
    assert make.stdout == RedactedOutput.redact(make.stdout)
    assert (make.returncode != 0) == (status != 0)

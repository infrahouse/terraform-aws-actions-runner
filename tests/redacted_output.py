"""
Run a command, and pass on what it prints without AWS account IDs and ARNs.

``make test`` runs pytest through it, because CI's log is public. Terraform's plans, AWS's errors and pytest's own
reports are full of both, and no single test can keep them out:

    python -m tests.redacted_output pytest tests/test_module.py

It has the standard library only, and prints nothing of its own.
"""

import re
import signal
import subprocess
import sys
from types import FrameType
from typing import List, Optional


class RedactedOutput:
    """
    The output of one command, with its standard error in it.

    :param command: The command and its arguments.
    """

    #: Up to the first character that ends an ARN in Terraform's output, JSON, a Python literal or a sentence. Also as
    #: a URL has it.
    ARN_RE = re.compile(
        r"arn(?::|%3A)aws[a-z-]*(?::|%3A)[^\s\"'`\\,;()\[\]{}<>|]+", re.IGNORECASE
    )
    #: Any number of 12 digits: the tests' account, and the others that an image or a policy names.
    ACCOUNT_RE = re.compile(r"(?<![0-9])[0-9]{12}(?![0-9])")

    def __init__(self, command: List[str]) -> None:
        self._command = command
        self._process: Optional[subprocess.Popen] = None

    # --- Public methods ---

    @classmethod
    def redact(cls, text: str) -> str:
        """
        :param text: Any text.
        :return: The same without the ARNs and the account IDs in it.
        """
        return cls.ACCOUNT_RE.sub("<account>", cls.ARN_RE.sub("<ARN>", text))

    def run(self) -> int:
        """
        Run the command to its end, and print each line of it as soon as it is whole.

        A signal doesn't end this process before the command: without a reader, the command would fail at its next
        line, in the middle of a ``terraform destroy``.

        :return: The command's exit status, as a shell gives it: 128 and the signal's number if a signal ended it.
        """
        with subprocess.Popen(
            self._command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
        ) as process:
            self._process = process
            for number in (signal.SIGINT, signal.SIGTERM):
                signal.signal(number, self._pass_on)
            for line in process.stdout:
                # Bytes that aren't UTF-8 go through as they are.
                text = line.decode("utf-8", errors="surrogateescape")
                sys.stdout.buffer.write(
                    self.redact(text).encode("utf-8", errors="surrogateescape")
                )
                sys.stdout.buffer.flush()
        status = process.returncode
        return status if status >= 0 else 128 - status

    # --- Private methods ---

    def _pass_on(self, number: int, _: Optional[FrameType]) -> None:
        """
        Handle a signal: the command gets it, and decides what to do. An interrupt from the keyboard has reached it
        already.

        :param number: The signal.
        """
        if number != signal.SIGINT:
            self._process.send_signal(number)


if __name__ == "__main__":
    sys.exit(RedactedOutput(sys.argv[1:]).run())

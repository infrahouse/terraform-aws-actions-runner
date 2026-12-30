"""
The checks that the runnerd test's job makes in its slot (SEC-95, slice 5), without a slot: which addresses they ask,
what they take for an answer, and that what they print has a name, a result and no address.
"""

import errno
import json
import socket
from http.client import BadStatusLine
from ipaddress import IPv4Address, IPv4Interface
from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired
from threading import Thread
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Set, Tuple
from unittest import mock

import pytest

from tests.runnerd_slot_checks import (
    Check,
    CheckFailed,
    Checks,
    Main,
    Requests,
    SlotContents,
    SlotNetwork,
    SlotReach,
)

#: A slot's routes: the default one, one through another gateway, Docker's network, a wider one with the gateway
#: in it that isn't on the gateway's interface, the slots' network, and one to the gateway alone.
ROUTES = """\
Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT
ens3\t00000000\t0100610A\t0003\t0\t0\t100\t00000000\t0\t0\t0
ens3\t0000630A\t0900610A\t0003\t0\t0\t100\t00FFFFFF\t0\t0\t0
docker0\t0000D50A\t00000000\t0001\t0\t0\t0\t00FFFFFF\t0\t0\t0
docker1\t0000610A\t00000000\t0001\t0\t0\t0\t80FFFFFF\t0\t0\t0
ens3\t0000610A\t00000000\t0001\t0\t0\t100\t00FFFFFF\t0\t0\t0
ens3\t0100610A\t00000000\t0005\t0\t0\t100\tFFFFFFFF\t0\t0\t0
"""
SLOT = SlotNetwork(IPv4Interface("10.97.0.12/24"), IPv4Address("10.97.0.1"))
HOST = SlotNetwork(IPv4Interface("10.97.0.1/24"), IPv4Address("10.97.0.1"))
METADATA, RESOLVER, PRIVATE_RESOLVER = "169.254.169.254", "169.254.169.253", "10.1.0.2"
OTHER_SLOTS = {"10.97.0.13", "10.97.0.14"}
FORBIDDEN = {
    "a metadata token": {METADATA},
    "SSH on the host": {"10.97.0.1"},
    "the VPC's resolver, link-local": {RESOLVER},
    "the VPC's resolver, private": {PRIVATE_RESOLVER},
    "SSH on another slot": OTHER_SLOTS,
}

#: The check of the pool's one apt repository.
REPOSITORY = "apt repository infrahouse-release"


class Network(Requests):
    """
    A network in which some addresses answer.

    :param answering: They, whatever is asked of them.
    :param works: Whether DNS, the internet and AWS's API answer.
    """

    def __init__(self, answering: Set[str], works: bool = True) -> None:
        self._answering = answering
        self._works = works
        self.asked: List[str] = []

    def aws_api(self, url: str) -> bool:
        """
        :param url: Ignored.
        :return: Whether AWS answers.
        """
        return self._works

    def dns(self, address: str) -> bool:
        """
        :param address: Who is asked.
        :return: Whether it answers.
        """
        return self._ask(address)

    def metadata_token(self, address: str) -> bool:
        """
        :param address: Who is asked.
        :return: Whether it answers.
        """
        return self._ask(address)

    def resolves(self, name: str) -> bool:
        """
        :param name: Ignored.
        :return: Whether DNS answers.
        """
        return self._works

    def tcp(self, address: str, port: int) -> bool:
        """
        :param address: Who is asked.
        :param port: Ignored.
        :return: Whether it answers.
        """
        return self._ask(address)

    def web(self, url: str) -> bool:
        """
        :param url: Ignored.
        :return: Whether the internet answers.
        """
        return self._works

    def _ask(self, address: str) -> bool:
        """
        :param address: Who is asked.
        :return: Whether it answers.
        """
        self.asked.append(address)
        return address in self._answering


@pytest.fixture()
def server() -> Iterator[socket.socket]:
    """
    :return: A socket that listens on this machine, and answers nothing by itself.
    """
    with socket.create_server(("127.0.0.1", 0)) as listening:
        yield listening


def test_a_slots_network_from_its_routes() -> None:
    """The gateway is the host, and the network is the one with the gateway in it, not Docker's."""
    asked = []

    def source(address: str) -> str:
        asked.append(address)
        return "10.97.0.12"

    assert SlotNetwork.of_slot(ROUTES, source) == SLOT
    assert asked == ["10.97.0.1"]
    assert len(SLOT.neighbors) == 252
    assert not {"10.97.0.1", "10.97.0.12"} & set(SLOT.neighbors)
    assert OTHER_SLOTS < set(SLOT.neighbors)


@pytest.mark.parametrize(
    "routes, error",
    [
        (ROUTES.replace("0003", "0001"), "0 default routes"),
        (ROUTES + ROUTES.splitlines()[1].replace("0100610A", "0200610A"), "2 default"),
        (ROUTES.replace("ens3\t0000610A", "ens3\t0000620A"), "no network has"),
    ],
    ids=["no-default-route", "two-default-routes", "a-gateway-alone"],
)
def test_routes_without_a_slots_network(routes: str, error: str) -> None:
    """A slot whose network can't be told fails its check, and isn't taken for one that reaches nothing."""
    with pytest.raises(ValueError, match=error):
        SlotNetwork.of_slot(routes, lambda address: "10.97.0.12")


def test_a_hosts_networks_are_multipasss_bridges() -> None:
    """The host's own interfaces don't count, and Multipass can have several bridges."""
    links = [
        ("lo", "127.0.0.1", 8),
        ("ens5", "10.1.0.55", 24),
        ("mpqemubrzone1", "10.97.0.1", 24),
        ("mpqemubrzone2", "10.98.0.1", 24),
    ]
    addresses = [
        {"ifname": name, "addr_info": [{"local": address, "prefixlen": length}]}
        for name, address, length in links
    ]
    networks = SlotNetwork.of_host(json.dumps(addresses))
    assert [str(network.host) for network in networks] == ["10.97.0.1", "10.98.0.1"]
    with pytest.raises(ValueError, match="no bridge"):
        SlotNetwork.of_host(json.dumps(addresses[:2]))


def test_a_network_too_large_to_ask() -> None:
    """A network of 65536 addresses would take the job's time, so it is an error."""
    large = SlotNetwork(IPv4Interface("172.17.0.2/16"), IPv4Address("172.17.0.1"))
    with pytest.raises(CheckFailed, match="65536 addresses"):
        _ = large.neighbors


def test_a_slot_that_reaches_what_it_may(capsys: pytest.CaptureFixture) -> None:
    """The slot as it should be. It asks each address that it mustn't reach, and prints none."""
    network = Network({"10.97.0.12"})
    SlotReach([SLOT], network).reach.run()
    assert set().union(*FORBIDDEN.values()) < set(network.asked)
    results = Checks.parse(capsys.readouterr().out)
    assert set(FORBIDDEN) < set(results)
    assert {result.partition(":")[0] for result in results.values()} == {"ok"}
    assert not [text for text in results.values() if "." in text], results


@pytest.mark.parametrize("name", FORBIDDEN)
def test_a_slot_that_reaches_what_it_mustnt(
    name: str, capsys: pytest.CaptureFixture
) -> None:
    """One answer, and that check alone is wrong. Its line has no address."""
    network = Network({"10.97.0.12"} | FORBIDDEN[name])
    with pytest.raises(CheckFailed, match=f"^1 of 9 went wrong: {name}$"):
        SlotReach([SLOT], network).reach.run()
    results = Checks.parse(capsys.readouterr().out)
    wrong = {what: text for what, text in results.items() if "WRONG" in text}
    assert wrong == {name: f"WRONG: {len(FORBIDDEN[name])} answered"}


def test_a_slot_that_reaches_nothing(capsys: pytest.CaptureFixture) -> None:
    """A slot without a network is silent about what it mustn't reach too: the other checks say so."""
    with pytest.raises(CheckFailed, match="^4 of 9 "):
        SlotReach([SLOT], Network(set(), works=False)).reach.run()
    results = Checks.parse(capsys.readouterr().out)
    assert {what for what, text in results.items() if "WRONG" in text} == {
        "DNS",
        "the internet",
        "AWS's API",
        "SSH on this slot itself",
    }


@pytest.mark.parametrize(
    "answers, result",
    [
        ([True], "ok: it answered"),
        ([OSError(errno.ENETUNREACH, "to 10.0.0.1"), False, True], "ok: it answered"),
        ([False] * 3, "WRONG: no answer, or another one than expected"),
        (
            [False, False, OSError(errno.ENETUNREACH, "to 10.0.0.1")],
            "WRONG: OSError (ENETUNREACH)",
        ),
    ],
    ids=["at-once", "on-the-last-try", "never", "an-error-at-last"],
)
def test_what_must_answer_is_asked_three_times(
    answers: List[Any], result: str, capsys: pytest.CaptureFixture
) -> None:
    """The internet can lose a request, so one answer is enough. Without any, what the last try met is told."""
    network = Network({"10.97.0.12"})
    with mock.patch.object(network, "web", side_effect=answers) as web:
        try:
            SlotReach([SLOT], network).reach.run()
        except CheckFailed as error:
            assert str(error) == "1 of 9 went wrong: the internet"
    assert Checks.parse(capsys.readouterr().out)["the internet"] == result
    assert web.call_count == len(answers)


def test_the_control_on_the_host() -> None:
    """From the host, everything that a slot mustn't reach answers."""
    everything = set().union(*FORBIDDEN.values())
    SlotReach([HOST], Network(everything)).control.run()
    # Multipass's other bridges have no slot.
    empty = SlotNetwork(IPv4Interface("10.98.0.1/24"), IPv4Address("10.98.0.1"))
    SlotReach([HOST, empty], Network(everything)).control.run()


@pytest.mark.parametrize("name", FORBIDDEN)
def test_a_control_without_an_answer(name: str, capsys: pytest.CaptureFixture) -> None:
    """Where nothing listens, a slot's silence proves nothing."""
    answering = set().union(
        *(those for what, those in FORBIDDEN.items() if what != name)
    )
    with pytest.raises(CheckFailed, match=f"^1 of 5 went wrong: {name}$"):
        SlotReach([HOST], Network(answering)).control.run()
    assert Checks.parse(capsys.readouterr().out)[name] == "WRONG: no answer"


def test_a_control_with_one_slot() -> None:
    """The only slot that answers can be the one that asked, which has no other slot to reach."""
    answering = set().union(*FORBIDDEN.values()) - {"10.97.0.14"}
    with pytest.raises(CheckFailed, match="^1 of 5 went wrong: SSH on another slot$"):
        SlotReach([HOST], Network(answering)).control.run()


@pytest.mark.parametrize(
    "error, said",
    [
        (OSError(errno.ENETUNREACH, "to 10.0.0.1"), "OSError (ENETUNREACH)"),
        (BadStatusLine("from 10.0.0.1"), "BadStatusLine"),
        (CheckFailed("no answer"), "no answer"),
    ],
    ids=["os", "http", "check"],
)
def test_a_failure_doesnt_end_the_run(
    error: Exception, said: str, capsys: pytest.CaptureFixture
) -> None:
    """A check that failed is wrong, the next ones run, and an error's text, which can have an address, stays."""
    checks = Checks(
        [
            Check("one", mock.Mock(side_effect=error)),
            Check("two", lambda: "fine"),
        ]
    )
    with pytest.raises(CheckFailed, match="^1 of 2 went wrong: one$"):
        checks.run()
    assert capsys.readouterr().out.splitlines() == [
        f"runnerd-slot: one: WRONG: {said}",
        "runnerd-slot: two: ok: fine",
    ]


def test_parse_a_jobs_log() -> None:
    """GitHub puts a time before each line, and an image's name has a colon."""
    log = (
        "2026-12-29T18:00:00.0000000Z ##[group]Run python3 tests/runnerd_slot_checks.py contents\n"
        "2026-12-29T18:00:01.0000000Z runnerd-slot: image postgres:18: ok: a container ran\n"
    )
    assert Checks.parse(log) == {"image postgres:18": "ok: a container ran"}


@pytest.mark.parametrize("first, second", [("WRONG: no", "ok: 1"), ("ok: 1", "ok: 1")])
def test_parse_a_log_with_a_check_twice(first: str, second: str) -> None:
    """The second line doesn't take the first one's place, and the error repeats neither."""
    log = f"runnerd-slot: one: {first}\nother\nrunnerd-slot: one: {second}\n"
    with pytest.raises(CheckFailed) as error:
        Checks.parse(log)
    assert str(error.value) == "line 3 has a check that was there before"


def test_a_packages_version_may_look_like_an_address() -> None:
    """No other result may."""
    log = "runnerd-slot: package one: ok: version 1.2.3.4\nrunnerd-slot: two: ok: fine"
    names = ["package one", "two"]
    assert Checks.read(log, names)["package one"] == "ok: version 1.2.3.4"
    with pytest.raises(CheckFailed, match=r"in the result of \['two'\]"):
        Checks.read(log.replace("fine", "1.2.3.4"), names)


@pytest.mark.parametrize("error, answered", [(None, True), (TimeoutError(), False)])
def test_a_metadata_token(error: Optional[Exception], answered: bool) -> None:
    """A token is asked for where something listens. Where nothing does, silence is the answer."""
    with mock.patch("tests.runnerd_slot_checks.HTTPConnection") as connection:
        connection.return_value.connect.side_effect = error
        assert Requests().metadata_token(METADATA) is answered
    connection.assert_called_once_with(METADATA, timeout=Requests.SECONDS)
    requests = connection.return_value.request.call_args_list
    assert [call.args for call in requests] == [("PUT", "/latest/api/token")] * answered
    connection.return_value.close.assert_called_once_with()


def test_a_refusal_is_an_answer(server: socket.socket) -> None:
    """Something at the address said no, so the address was reached."""
    port = server.getsockname()[1]
    assert Requests().tcp("127.0.0.1", port)
    server.close()
    assert Requests().tcp("127.0.0.1", port)


def test_silence_is_none() -> None:
    """No answer in time, or nobody at the address on the slots' own network."""
    for error in (TimeoutError(), OSError(errno.EHOSTUNREACH, "No route to host")):
        with mock.patch("socket.create_connection", side_effect=error):
            assert not Requests().tcp("10.97.0.13", 22)
    # It never asked: that is an error, not silence.
    error = OSError(errno.ENETUNREACH, "Network is unreachable")
    with mock.patch("socket.create_connection", side_effect=error):
        with pytest.raises(OSError):
            Requests().tcp("10.97.0.13", 22)


def test_a_dns_server_that_answers() -> None:
    """The query is one that a server understands: this one repeats it, and so answers."""
    received: List[bytes] = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        udp.bind(("127.0.0.1", 0))
        port = udp.getsockname()[1]

        def answer() -> None:
            query, client = udp.recvfrom(512)
            received.append(query)
            udp.sendto(query, client)

        thread = Thread(target=answer, daemon=True)
        thread.start()
        connect = socket.socket.connect
        with mock.patch.object(
            socket.socket,
            "connect",
            lambda self, address: connect(self, (address[0], port)),
        ):
            assert Requests().dns("127.0.0.1")
        thread.join(5)
    assert received[0].endswith(b"\x07example\x03com\x00\x00\x01\x00\x01")


class Slot:
    """
    A slot's commands, as ``SlotContents`` runs them. It takes the exact commands that prove something, and no other:
    one that pulls an image, or that asks every source of apt's, fails the test.

    :param installed: The state and the version of each package that dpkg knows. Left out: ``INSTALLED``.
    :param images: The images that Docker has. Left out: the pool's.
    :param offered: What ``apt-cache madison`` prints for the repository's source alone, by the package. Left out: the
        repository has its package.
    :param update: What ``apt-get update`` prints.
    :param exits: The exit code of each command that fails, by its name and its last argument. It fails once it has
        printed what it would have. ``results`` fails if the checks never ran one of these.
    :param has_source: Whether the slot has the repository's source.
    """

    INSTALLED = {
        "golang": "installed 2:1.22",
        "infrahouse-toolkit": "installed 2.77.0-1",
    }
    #: With a notice of apt's before the row.
    ROW = (
        "N: Ignoring file 'old' in directory '/etc/apt/sources.list.d/'\n"
        " infrahouse-toolkit | 2.77.0-1 | https://release-noble.infrahouse.com noble/main amd64 Packages\n"
    )
    SOURCE = "/etc/apt/sources.list.d/runnerd-infrahouse-release.sources"
    #: apt's options that leave it that source alone, and no cache of the others.
    SCOPE = [
        "-o",
        f"Dir::Etc::sourcelist={SOURCE}",
        "-o",
        "Dir::Etc::sourceparts=-",
        "-o",
        "Dir::Cache::pkgcache=",
        "-o",
        "Dir::Cache::srcpkgcache=",
    ]
    UPDATE = [
        "sudo",
        "apt-get",
        *SCOPE,
        "-o",
        "APT::Get::List-Cleanup=0",
        "-o",
        "DPkg::Lock::Timeout=120",
        "update",
    ]
    MADISON = ["apt-cache", *SCOPE, "madison"]
    DPKG = ["dpkg-query", "--show", "--showformat=${db:Status-Status} ${Version}"]
    DOCKER = ["docker", "run", "--rm", "--pull=never", "--entrypoint=true"]

    def __init__(
        self,
        installed: Optional[Dict[str, str]] = None,
        images: Iterable[str] = ("postgres:18",),
        offered: Optional[Dict[str, str]] = None,
        update: str = "Reading package lists...",
        exits: Optional[Dict[Tuple[str, str], int]] = None,
        has_source: bool = True,
    ) -> None:
        self._installed = self.INSTALLED if installed is None else installed
        self._images = set(images)
        self._offered = {"infrahouse-toolkit": self.ROW} if offered is None else offered
        self._update = update
        self._exits = exits or {}
        self._has_source = has_source
        self._failed: Set[Tuple[str, str]] = set()
        self._updated = False

    # --- Public properties ---

    @property
    def results(self) -> Dict[str, str]:
        """
        :return: What the checks of the slot's contents say, by their names.
        """
        lines: List[str] = []
        contents = json.loads(
            (Path(__file__).resolve().parent.parent / Main.CONTENTS).read_text(
                encoding="utf-8"
            )
        )
        with (
            mock.patch("subprocess.run", self._run),
            mock.patch("pathlib.Path.is_file", return_value=self._has_source),
            mock.patch("builtins.print", lambda line, flush: lines.append(line)),
        ):
            try:
                SlotContents(contents).checks.run()
            except CheckFailed:
                # The lines say which.
                assert any("WRONG" in line for line in lines), lines
            else:
                assert not any("WRONG" in line for line in lines), lines
        assert self._failed == set(self._exits), "A command that should fail never ran"
        return Checks.parse("\n".join(lines))

    # --- Private methods ---

    def _answer(self, command: List[str]) -> Tuple[int, str]:
        """
        :param command: A command.
        :return: Its exit code when nothing is wrong with it, and what it prints.
        :raises AssertionError: If the slot has no answer to it.
        """
        if command == self.UPDATE:
            self._updated = True
            return 0, self._update
        *asked, last = command
        if asked == self.MADISON:
            assert self._updated, "apt-cache was asked before the source was read"
            return 0, self._offered.get(last, "")
        if asked == self.DPKG:
            known = self._installed.get(last)
            return (0, known) if known else (1, "no packages found")
        if asked == self.DOCKER:
            return (0, "") if last in self._images else (125, "No such image")
        raise AssertionError(f"Not a command of the checks: {command}")

    def _run(self, command: Sequence[str], **options: Any) -> CompletedProcess:
        """
        Stands in for ``subprocess.run``.

        :param command: A command.
        :param options: ``subprocess.run``'s own.
        :return: Its exit code, and what it prints.
        """
        assert options["check"] is False and options["timeout"] > 0, options
        code, output = self._answer(list(command))
        asked = (command[0], command[-1])
        if asked in self._exits:
            self._failed.add(asked)
            code = self._exits[asked]
        return CompletedProcess(command, code, output)


@pytest.mark.parametrize(
    "slot, wrong",
    [
        pytest.param(Slot(), {}, id="as-it-should-be"),
        pytest.param(
            Slot(installed={"infrahouse-toolkit": "installed 2.77.0-1"}, images=()),
            {
                "package golang": "not installed",
                "image postgres:18": "docker exited 125",
            },
            id="no-package-and-no-image",
        ),
        pytest.param(
            # Removed, and its config files are still there: dpkg-query exits 0.
            Slot(installed={**Slot.INSTALLED, "golang": "config-files 2:1.22"}),
            {"package golang": "not installed"},
            id="a-package-that-was-removed",
        ),
        pytest.param(
            Slot(update="E: The repository isn't signed."),
            {REPOSITORY: "apt-get update has 1 errors"},
            id="apt-refuses-the-repository",
        ),
        pytest.param(
            Slot(exits={("sudo", "update"): 100}),
            {REPOSITORY: "apt-get exited 100"},
            id="apt-get-fails",
        ),
        pytest.param(
            # The row is the one of the installed version, which is right without the error.
            Slot(exits={("apt-cache", "infrahouse-toolkit"): 100}),
            {REPOSITORY: "apt-cache exited 100"},
            id="a-row-and-then-an-error",
        ),
        pytest.param(
            # golang has no row, and is asked first.
            Slot(exits={("apt-cache", "golang"): 100}),
            {REPOSITORY: "apt-cache exited 100"},
            id="an-error-and-then-a-row",
        ),
        pytest.param(
            Slot(offered={}),
            {REPOSITORY: "none of the pool's packages came from it"},
            id="only-another-source-has-the-package",
        ),
        pytest.param(
            Slot(
                offered={
                    "infrahouse-toolkit": Slot.ROW.replace("release-noble", "other")
                }
            ),
            {REPOSITORY: "none of the pool's packages came from it"},
            id="the-package-is-from-elsewhere",
        ),
        pytest.param(
            Slot(offered={"infrahouse-toolkit": Slot.ROW.replace("2.77", "2.78")}),
            {REPOSITORY: "none of the pool's packages came from it"},
            id="another-version",
        ),
        pytest.param(
            Slot(has_source=False), {REPOSITORY: "it has no source"}, id="no-source"
        ),
        pytest.param(
            Slot(
                exits={
                    ("dpkg-query", "golang"): 2,
                    ("dpkg-query", "infrahouse-toolkit"): 2,
                }
            ),
            {
                "package golang": "dpkg-query exited 2",
                "package infrahouse-toolkit": "dpkg-query exited 2",
                REPOSITORY: "dpkg-query exited 2",
            },
            id="dpkg-fails",
        ),
    ],
)
def test_a_slots_contents(slot: Slot, wrong: Dict[str, str]) -> None:
    """Each of the pool's contents is looked for, and what isn't there, or can't be told, is wrong."""
    results = slot.results
    assert set(results) == {
        "package golang",
        "package infrahouse-toolkit",
        REPOSITORY,
        "image postgres:18",
    }
    assert {
        name: text for name, text in results.items() if not text.startswith("ok: ")
    } == {name: f"WRONG: {text}" for name, text in wrong.items()}


def test_a_command_that_doesnt_end(capsys: pytest.CaptureFixture) -> None:
    """It is wrong, and the next checks run."""
    contents = {
        "packages": ["golang"],
        "apt_repositories": [],
        "prepull_images": ["one"],
    }
    with mock.patch(
        "subprocess.run", side_effect=TimeoutExpired(["10.0.0.1"], SlotContents.TIMEOUT)
    ):
        with pytest.raises(CheckFailed, match="^2 of 2 "):
            SlotContents(contents).checks.run()
    assert capsys.readouterr().out.splitlines() == [
        "runnerd-slot: package golang: WRONG: dpkg-query didn't end in 180 s",
        "runnerd-slot: image one: WRONG: docker didn't end in 180 s",
    ]


@pytest.mark.parametrize("error, code", [(None, 0), (CheckFailed("1 of 2"), 1)])
def test_the_commands_exit_code(error: Optional[Exception], code: int) -> None:
    """A check that went wrong fails the job's step."""
    checks = mock.Mock()
    checks.run.side_effect = error
    with mock.patch.object(Main, "checks", return_value=checks) as chosen:
        if code:
            with pytest.raises(SystemExit, match="Failed: 1 of 2"):
                Main.run(["reach"])
        else:
            Main.run(["reach"])
    chosen.assert_called_once_with("reach")


def test_what_there_is_to_check() -> None:
    """Each word of the command has its checks: a slot's contents, what it reaches, and the same from its host."""
    assert "package golang" in Main.checks("contents").names
    with (
        mock.patch("pathlib.Path.read_text", return_value=ROUTES),
        mock.patch.object(Requests, "source", return_value="10.97.0.12"),
    ):
        reach = Main.checks("reach").names
    bridge = [
        {
            "ifname": "mpqemubrzone1",
            "addr_info": [{"local": "10.97.0.1", "prefixlen": 24}],
        }
    ]
    with mock.patch(
        "subprocess.run", return_value=CompletedProcess([], 0, json.dumps(bridge))
    ):
        control = Main.checks("control").names
    assert reach[:4] == ["DNS", "the internet", "AWS's API", "SSH on this slot itself"]
    assert reach[4:] == control == list(FORBIDDEN)


def test_nothing_else_to_check() -> None:
    """A step of the workflow with a wrong word fails."""
    with pytest.raises(SystemExit, match="Nothing to check"):
        Main.checks("content")

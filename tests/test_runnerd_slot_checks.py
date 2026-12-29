"""
The checks that the runnerd test's job makes in its slot (SEC-95, slice 5), without a slot: which addresses they ask,
what they take for an answer, and that what they print has a name, a result and no address.
"""

import errno
import json
import socket
from ipaddress import IPv4Address, IPv4Interface
from pathlib import Path
from threading import Thread
from typing import Dict, Iterator, List, Set, Tuple
from unittest import mock

import pytest

from tests.runnerd_slot_checks import (
    Check,
    Checks,
    Main,
    Requests,
    SlotContents,
    SlotNetwork,
    SlotReach,
)

#: A slot's routes: the default one, Docker's network, the slots' network, and one to the gateway alone.
ROUTES = """\
Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT
ens3\t00000000\t0100610A\t0003\t0\t0\t100\t00000000\t0\t0\t0
docker0\t0000D50A\t00000000\t0001\t0\t0\t0\t00FFFFFF\t0\t0\t0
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
    with pytest.raises(ValueError, match="65536 addresses"):
        _ = large.neighbors


def test_a_slot_that_reaches_what_it_may(capsys: pytest.CaptureFixture) -> None:
    """The slot as it should be. It asks each address that it mustn't reach, and prints none."""
    network = Network({"10.97.0.12"})
    assert SlotReach([SLOT], network).reach.run()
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
    assert not SlotReach([SLOT], network).reach.run()
    results = Checks.parse(capsys.readouterr().out)
    wrong = {what: text for what, text in results.items() if "WRONG" in text}
    assert wrong == {name: f"WRONG: {len(FORBIDDEN[name])} answered"}


def test_a_slot_that_reaches_nothing(capsys: pytest.CaptureFixture) -> None:
    """A slot without a network is silent about what it mustn't reach too: the other checks say so."""
    assert not SlotReach([SLOT], Network(set(), works=False)).reach.run()
    results = Checks.parse(capsys.readouterr().out)
    assert {what for what, text in results.items() if "WRONG" in text} == {
        "DNS",
        "the internet",
        "AWS's API",
        "SSH on this slot itself",
    }


def test_the_control_on_the_host() -> None:
    """From the host, everything that a slot mustn't reach answers."""
    everything = set().union(*FORBIDDEN.values())
    assert SlotReach([HOST], Network(everything)).control.run()
    # Multipass's other bridges have no slot.
    empty = SlotNetwork(IPv4Interface("10.98.0.1/24"), IPv4Address("10.98.0.1"))
    assert SlotReach([HOST, empty], Network(everything)).control.run()


@pytest.mark.parametrize("name", FORBIDDEN)
def test_a_control_without_an_answer(name: str) -> None:
    """Where nothing listens, a slot's silence proves nothing."""
    answering = set().union(
        *(those for what, those in FORBIDDEN.items() if what != name)
    )
    assert not SlotReach([HOST], Network(answering)).control.run()


def test_a_control_with_one_slot() -> None:
    """The only slot that answers can be the one that asked, which has no other slot to reach."""
    answering = set().union(*FORBIDDEN.values()) - {"10.97.0.14"}
    assert not SlotReach([HOST], Network(answering)).control.run()


def test_an_error_without_its_text(capsys: pytest.CaptureFixture) -> None:
    """A check that couldn't ask is wrong, the next ones run, and an error's text, which can have an address, stays."""

    def fail() -> None:
        raise OSError(errno.ENETUNREACH, "to 10.0.0.1")

    checks = Checks([Check("one", fail), Check("two", lambda: ("fine", True))])
    assert not checks.run()
    assert capsys.readouterr().out.splitlines() == [
        "runnerd-slot: one: WRONG: OSError (ENETUNREACH)",
        "runnerd-slot: two: ok: fine",
    ]


def test_parse_a_jobs_log() -> None:
    """GitHub puts a time before each line, and an image's name has a colon."""
    log = (
        "2026-12-29T18:00:00.0000000Z ##[group]Run python3 tests/runnerd_slot_checks.py contents\n"
        "2026-12-29T18:00:01.0000000Z runnerd-slot: image postgres:18: ok: a container ran\n"
    )
    assert Checks.parse(log) == {"image postgres:18": "ok: a container ran"}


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
    A slot's commands, as ``SlotContents`` runs them.

    :param installed: The version of each installed package.
    :param images: The images that Docker has.
    :param madison: What ``apt-cache madison`` prints for a package, by its name.
    :param update: What ``apt-get update`` prints.
    """

    def __init__(
        self,
        installed: Dict[str, str],
        images: Set[str],
        madison: Dict[str, str],
        update: str = "Reading package lists...",
    ) -> None:
        self._installed = installed
        self._images = images
        self._madison = madison
        self._update = update

    def run(self, *command: str) -> Tuple[int, str]:
        """
        :param command: A command.
        :return: Its exit code, and what it prints.
        """
        package = command[-1]
        if command[0] == "dpkg-query":
            version = self._installed.get(package)
            return (0, f"installed {version}") if version else (1, "no packages found")
        if command[0] == "docker":
            return (0, "") if package in self._images else (125, "No such image")
        if command[0] == "apt-cache":
            return 0, self._madison.get(package, "")
        return 0, self._update


CONTENTS = json.loads(
    (Path(__file__).resolve().parent.parent / Main.CONTENTS).read_text(encoding="utf-8")
)
MADISON = " infrahouse-toolkit | 2.77.0-1 | https://release-noble.infrahouse.com noble/main amd64 Packages\n"


def contents_of(slot: Slot, has_source: bool = True) -> Dict[str, str]:
    """
    :param slot: A slot.
    :param has_source: Whether it has the repository's source.
    :return: What the checks of its contents say.
    """
    lines: List[str] = []
    with mock.patch.object(SlotContents, "_output", staticmethod(slot.run)):
        with mock.patch("pathlib.Path.is_file", return_value=has_source):
            with mock.patch("builtins.print", lambda line, flush: lines.append(line)):
                SlotContents(CONTENTS).checks.run()
    return Checks.parse("\n".join(lines))


@pytest.mark.parametrize(
    "slot, has_source, wrong",
    [
        pytest.param(
            Slot(
                {"golang": "2:1.22", "infrahouse-toolkit": "2.77.0-1"},
                {"postgres:18"},
                {"infrahouse-toolkit": MADISON},
            ),
            True,
            set(),
            id="as-it-should-be",
        ),
        pytest.param(
            Slot(
                {"infrahouse-toolkit": "2.77.0-1"},
                set(),
                {"infrahouse-toolkit": MADISON},
            ),
            True,
            {"package golang", "image postgres:18"},
            id="no-package-and-no-image",
        ),
        pytest.param(
            Slot(
                {"golang": "2:1.22", "infrahouse-toolkit": "2.77.0-1"},
                {"postgres:18"},
                {"infrahouse-toolkit": MADISON},
                update="E: The repository isn't signed.",
            ),
            True,
            {"apt repository infrahouse-release"},
            id="apt-refuses-the-repository",
        ),
        pytest.param(
            Slot(
                {"golang": "2:1.22", "infrahouse-toolkit": "2.77.0-1"},
                {"postgres:18"},
                {"infrahouse-toolkit": MADISON.replace("release-noble", "other")},
            ),
            True,
            {"apt repository infrahouse-release"},
            id="the-package-is-from-elsewhere",
        ),
        pytest.param(
            Slot(
                {"golang": "2:1.22", "infrahouse-toolkit": "2.77.0-1"},
                {"postgres:18"},
                {"infrahouse-toolkit": MADISON},
            ),
            False,
            {"apt repository infrahouse-release"},
            id="no-source",
        ),
    ],
)
def test_a_slots_contents(slot: Slot, has_source: bool, wrong: Set[str]) -> None:
    """Each of the pool's contents is looked for, and what isn't there is wrong."""
    results = contents_of(slot, has_source)
    assert set(results) == {
        "package golang",
        "package infrahouse-toolkit",
        "apt repository infrahouse-release",
        "image postgres:18",
    }
    assert {name for name, text in results.items() if "WRONG" in text} == wrong


def test_nothing_else_to_check() -> None:
    """A step of the workflow with a wrong word fails."""
    with pytest.raises(SystemExit, match="Nothing to check"):
        Main.checks("content")

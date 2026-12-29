"""
What a job finds in its slot, and what it reaches from there (SEC-95, slice 5), checked by the job itself.

``.github/workflows/runnerd-slot-job.yml`` runs this in a slot of test_runnerd_mode's pool, from the commit under test:

- ``contents``: the pool's packages, apt repositories and pulled images, as ``test_data/runnerd/runner_contents.json``
  has them, are in the slot.
- ``reach``: DNS, the internet and AWS's API answer. The instance metadata service, the host, the VPC's resolver and
  the other slots don't.

"Doesn't answer" would also be true of an address where nothing listens. So the test runs this on the host as well,
with ``control``: the same requests to the same addresses, and there each of them must answer.

It prints a line for each check, with its name and its result, and never an address: the repository is public, and so
is the job's log. The workflow doesn't name one either, since GitHub logs a step's commands.

It runs with the slot's and the host's own Python, so it imports the standard library only.
"""

import errno
import json
import socket
import struct
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from http.client import HTTPConnection
from ipaddress import IPv4Address, IPv4Interface, IPv4Network
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple
from urllib.error import HTTPError
from urllib.request import urlopen


@dataclass(frozen=True)
class Check:
    """
    One check.

    :param name: Its name, for the log.
    :param run: Runs it. It returns what was found, in words that name no address, and whether that is right.
    """

    name: str
    run: Callable[[], Tuple[str, bool]]


class Checks:
    """
    Runs checks, and prints a line for each.

    :param checks: The checks, in order.
    """

    #: What each line begins with, which tells it from the rest of a log.
    PREFIX = "runnerd-slot: "
    RIGHT = "ok"
    WRONG = "WRONG"

    def __init__(self, checks: Iterable[Check]) -> None:
        self._checks = list(checks)

    # --- Public properties ---

    @property
    def names(self) -> List[str]:
        """
        :return: The checks' names.
        """
        return [check.name for check in self._checks]

    # --- Public methods ---

    @classmethod
    def parse(cls, log: str) -> Dict[str, str]:
        """
        :param log: A log that has the lines of a run, each with anything before it, such as a time.
        :return: Each check's result, by its name: ``ok`` or ``WRONG``, and what was found.
        """
        results = {}
        for line in log.splitlines():
            _, prefix, text = line.partition(cls.PREFIX)
            if prefix:
                name, _, result = text.partition(": ")
                results[name] = result.strip()
        return results

    def run(self) -> bool:
        """
        Run every check, also after one that went wrong.

        :return: Whether all of them were right.
        """
        all_right = True
        for check in self._checks:
            try:
                found, is_right = check.run()
            except OSError as error:
                # The error's own text can have an address or a host's name.
                code = errno.errorcode.get(error.errno or 0, "no code")
                found, is_right = f"{type(error).__name__} ({code})", False
            all_right = all_right and is_right
            print(
                f"{self.PREFIX}{check.name}: {self.RIGHT if is_right else self.WRONG}: {found}",
                flush=True,
            )
        return all_right


class SlotContents:
    """
    Checks that the pool's contents are in the slot.

    :param contents: The contents, under runnerd's keys: ``packages``, ``apt_repositories`` and ``prepull_images``.
    """

    #: Where runnerd puts a repository's source.
    SOURCE = "/etc/apt/sources.list.d/runnerd-{name}.sources"

    def __init__(self, contents: Dict) -> None:
        self._contents = contents

    # --- Public properties ---

    @property
    def checks(self) -> Checks:
        """
        :return: A check for each package, each repository and each image.
        """
        return Checks(
            [
                Check(f"package {name}", lambda name=name: self._package(name))
                for name in self._contents["packages"]
            ]
            + [
                Check(
                    f"apt repository {repository['name']}",
                    lambda repository=repository: self._repository(repository),
                )
                for repository in self._contents["apt_repositories"]
            ]
            + [
                Check(f"image {name}", lambda name=name: self._image(name))
                for name in self._contents["prepull_images"]
            ]
        )

    # --- Private methods ---

    def _image(self, name: str) -> Tuple[str, bool]:
        """
        :param name: An image.
        :return: Whether docker runs a container from it without a pull.
        """
        code, _ = self._output(
            "docker", "run", "--rm", "--pull=never", "--entrypoint=true", name
        )
        if code:
            return f"docker run --pull=never exited {code}", False
        return "a container ran from it without a pull", True

    def _installed(self, package: str) -> Optional[str]:
        """
        :param package: A Debian package.
        :return: Its version, or None if it isn't installed.
        """
        code, output = self._output(
            "dpkg-query",
            "--show",
            "--showformat=${db:Status-Status} ${Version}",
            package,
        )
        status, _, version = output.partition(" ")
        return version if code == 0 and status == "installed" else None

    @staticmethod
    def _output(*command: str) -> Tuple[int, str]:
        """
        :param command: A command.
        :return: Its exit code, and what it printed.
        """
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=180,
            check=False,
        )
        return result.returncode, result.stdout

    def _package(self, name: str) -> Tuple[str, bool]:
        """
        :param name: A Debian package.
        :return: Whether it is installed.
        """
        version = self._installed(name)
        return (f"version {version}", True) if version else ("not installed", False)

    def _repository(self, repository: Dict) -> Tuple[str, bool]:
        """
        :param repository: An apt repository.
        :return: Whether apt reads it, with its key, and one of the pool's packages came from it.
        """
        # With this source alone, so that another one's failure isn't taken for its own.
        source = self.SOURCE.format(name=repository["name"])
        if not Path(source).is_file():
            return "it has no source", False
        code, output = self._output(
            "sudo",
            "apt-get",
            "update",
            "-o",
            f"Dir::Etc::sourcelist={source}",
            "-o",
            "Dir::Etc::sourceparts=-",
            "-o",
            "APT::Get::List-Cleanup=0",
            "-o",
            "DPkg::Lock::Timeout=120",
        )
        problems = [line for line in output.splitlines() if line[:2] in ("E:", "W:")]
        if code or problems:
            return f"apt-get update exited {code}, with {len(problems)} errors", False
        for package in self._contents["packages"]:
            version = self._installed(package)
            _, versions = self._output("apt-cache", "madison", package)
            for line in versions.splitlines():
                offered = [part.strip() for part in line.split("|")]
                if (
                    len(offered) == 3
                    and offered[1] == version
                    and offered[2].startswith(repository["url"].rstrip("/") + " ")
                ):
                    return f"apt reads it, and {package} came from it", True
        return "none of the pool's packages came from it", False


@dataclass(frozen=True)
class SlotNetwork:
    """
    The network that the host has its slots on.

    :param interface: The address there of whoever asks, a slot or the host, with the network's length.
    :param host: The host's address there, which is the slots' gateway.
    """

    interface: IPv4Interface
    host: IPv4Address

    #: The most addresses to ask one by one. Multipass's networks have 256.
    MOST_ADDRESSES = 1024
    #: The kernel's flags of a route that is up and goes through a gateway.
    _GATEWAY = 0x3

    # --- Public properties ---

    @property
    def neighbors(self) -> List[str]:
        """
        :return: Every other address of the network but the host's: wherever another slot can be.
        :raises ValueError: If the network is too large to ask each.
        """
        size = self.interface.network.num_addresses
        if size > self.MOST_ADDRESSES:
            raise ValueError(f"the slots' network has {size} addresses")
        return [
            str(address)
            for address in self.interface.network.hosts()
            if address not in (self.interface.ip, self.host)
        ]

    # --- Public methods ---

    @classmethod
    def of_host(cls, addresses: str) -> List["SlotNetwork"]:
        """
        :param addresses: What ``ip -json -4 address show`` prints on a host.
        :return: The network of each of Multipass's bridges. It can have three, and which one a slot is on is
            Multipass's to say.
        :raises ValueError: If there is no such bridge.
        """
        found = [
            IPv4Interface(f"{address['local']}/{address['prefixlen']}")
            for link in json.loads(addresses)
            if link.get("ifname", "").startswith("mpqemubr")
            for address in link["addr_info"]
        ]
        if not found:
            raise ValueError("Multipass has no bridge with an address")
        return [cls(interface, interface.ip) for interface in found]

    @classmethod
    def of_slot(cls, routes: str, source: Callable[[str], str]) -> "SlotNetwork":
        """
        :param routes: ``/proc/net/route`` in a slot.
        :param source: Gives the slot's own address, from which it sends to another one.
        :return: The network of the slot's default route.
        :raises ValueError: If the slot hasn't one default route, or no network that has its gateway.
        """
        table = [line.split() for line in routes.splitlines()[1:]]
        gateways = {
            (row[0], cls._address(row[2]))
            for row in table
            if row[1] == row[7] == "00000000"
            and int(row[3], 16) & cls._GATEWAY == cls._GATEWAY
        }
        if len(gateways) != 1:
            raise ValueError(f"{len(gateways)} default routes, not one")
        name, gateway = gateways.pop()
        lengths = [
            network.prefixlen
            for network in (
                IPv4Network(f"{cls._address(row[1])}/{cls._address(row[7])}")
                for row in table
                if row[0] == name and row[2] == "00000000"
            )
            # A host route to the gateway alone has no neighbors.
            if gateway in network and network.prefixlen < 31
        ]
        if not lengths:
            raise ValueError("no network has the default route's gateway")
        address = source(str(gateway))
        return cls(IPv4Interface(f"{address}/{max(lengths)}"), gateway)

    # --- Private methods ---

    @staticmethod
    def _address(field: str) -> IPv4Address:
        """
        :param field: An address as ``/proc/net/route`` has it: hex, in the machine's order, which is little-endian.
        :return: The address.
        """
        return IPv4Address(struct.pack("<L", int(field, 16)))


class Requests:
    """
    Asks over the network, and says whether anything answered. A refusal is an answer: it came from there.
    """

    #: How long to wait for an answer, in seconds. TCP sends its first packet again after one and after three.
    SECONDS = 5
    #: How many times to ask over UDP, which doesn't send a lost packet again.
    TRIES = 3
    #: AWS's error for a request without a signature.
    UNSIGNED = "MissingAuthenticationToken"

    # --- Public methods ---

    def aws_api(self, url: str) -> bool:
        """
        :param url: An unsigned call of an AWS API.
        :return: Whether AWS refused it for having no signature: nobody else would say that.
        """
        try:
            with urlopen(url, timeout=2 * self.SECONDS):
                return False
        except HTTPError as error:
            return self.UNSIGNED in error.read().decode("utf-8", errors="replace")

    def dns(self, address: str) -> bool:
        """
        :param address: Where a DNS server would be.
        :return: Whether it answered a query.
        """
        # One question, for the A record of example.com.
        query = struct.pack(">6H", 0x5EC9, 0x0100, 1, 0, 0, 0)
        query += b"\x07example\x03com\x00" + struct.pack(">2H", 1, 1)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            udp.settimeout(self.SECONDS / self.TRIES)
            for _ in range(self.TRIES):

                def ask() -> None:
                    """Send the query, and wait for something to come back."""
                    udp.connect((address, 53))
                    udp.send(query)
                    udp.recv(512)

                if self._is_answered(ask):
                    return True
        return False

    def metadata_token(self, address: str) -> bool:
        """
        :param address: Where the instance metadata service would be.
        :return: Whether anything there answered a request for a token. The answer is read, and goes nowhere.
        """
        connection = HTTPConnection(address, timeout=self.SECONDS)
        try:
            if not self._is_answered(connection.connect):
                return False
            connection.request(
                "PUT",
                "/latest/api/token",
                headers={"X-aws-ec2-metadata-token-ttl-seconds": "1"},
            )
            connection.getresponse().read()
            return True
        finally:
            connection.close()

    def resolves(self, name: str) -> bool:
        """
        :param name: A host's name.
        :return: Whether the machine's own resolver finds an address for it.
        """
        try:
            return bool(socket.getaddrinfo(name, 443, proto=socket.IPPROTO_TCP))
        except socket.gaierror:
            return False

    @staticmethod
    def source(address: str) -> str:
        """
        :param address: An address.
        :return: The machine's own address from which it would send there. Nothing is sent.
        """
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            udp.connect((address, 9))
            return udp.getsockname()[0]

    def tcp(self, address: str, port: int) -> bool:
        """
        :param address: An address.
        :param port: A port there.
        :return: Whether anything answered a connection.
        """

        def connect() -> None:
            """Connect, and hang up."""
            socket.create_connection((address, port), timeout=self.SECONDS).close()

        return self._is_answered(connect)

    def web(self, url: str) -> bool:
        """
        :param url: A page.
        :return: Whether it was there. TLS says that it is the site's.
        """
        with urlopen(url, timeout=2 * self.SECONDS) as response:
            return response.status == 200

    # --- Private methods ---

    @staticmethod
    def _is_answered(ask: Callable[[], None]) -> bool:
        """
        :param ask: Asks for something, and returns once there is an answer.
        :return: Whether there was one.
        :raises OSError: If it wasn't asked at all: without a route, say, silence proves nothing.
        """
        try:
            ask()
        except (ConnectionRefusedError, ConnectionResetError):
            return True
        except TimeoutError:
            return False
        except OSError as error:
            # Nobody has the address, as far as the network can tell: another slot is on the same bridge, and the rule
            # between slots drops the question for it too.
            if error.errno == errno.EHOSTUNREACH:
                return False
            raise
        return True


class SlotReach:
    """
    Checks what a slot reaches, and, on the host, that what a slot mustn't reach is there.

    :param networks: The slots' networks that whoever asks is on: one in a slot, on the host each of Multipass's.
    :param requests: Asks over the network.
    """

    METADATA_SERVICE = "169.254.169.254"
    #: The VPC's resolver, under the address that it has in every VPC.
    RESOLVER = "169.254.169.253"
    #: And under its own, the third of the VPC's range. The slot can't know that range, so these are the ones it would
    #: be under in every 10.x.0.0/16. The test's VPC is one of them, which the control shows.
    PRIVATE_RESOLVERS = tuple(f"10.{number}.0.2" for number in range(256))
    SSH = 22
    AWS_API = "https://sts.amazonaws.com/?Action=GetCallerIdentity&Version=2011-06-15"
    INTERNET = "https://github.com/"
    NAME = "github.com"
    #: How many addresses are asked at once.
    AT_ONCE = 128
    #: How often to ask what must answer. The internet can lose one request.
    TRIES = 3
    OTHER_SLOT = "SSH on another slot"

    def __init__(self, networks: List[SlotNetwork], requests: Requests) -> None:
        self._networks = networks
        self._requests = requests

    # --- Public properties ---

    @property
    def control(self) -> Checks:
        """
        :return: On the host: each request that a slot must get no answer to is answered.
        """
        return Checks(
            Check(
                name,
                # Of the slots that answer the host, one can be the slot that asked: another one takes two.
                lambda count=count, enough=2 if name == self.OTHER_SLOT else 1: (
                    self._answered(count(), enough)
                ),
            )
            for name, count in self._forbidden.items()
        )

    @property
    def reach(self) -> Checks:
        """
        :return: In a slot: what it may reach answers, and what it mustn't doesn't.
        """
        return Checks(
            [
                Check("DNS", lambda: self._works(self._resolves)),
                Check("the internet", lambda: self._works(self._browses)),
                Check("AWS's API", lambda: self._works(self._calls_aws)),
                # What is asked of the other slots does answer on a slot.
                Check(
                    "SSH on this slot itself",
                    lambda: self._answered(
                        self._count(
                            self._ssh,
                            [str(network.interface.ip) for network in self._networks],
                        )
                    ),
                ),
            ]
            + [
                Check(name, lambda count=count: self._silent(count()))
                for name, count in self._forbidden.items()
            ]
        )

    # --- Private properties ---

    @property
    def _forbidden(self) -> Dict[str, Callable[[], int]]:
        """
        :return: What a slot mustn't reach: how many answer, by the check's name.
        """
        # An address of the slots' own network is no VPC's.
        private_resolvers = [
            address
            for address in self.PRIVATE_RESOLVERS
            if not any(
                IPv4Address(address) in network.interface.network
                for network in self._networks
            )
        ]
        requests = self._requests
        return {
            "a metadata token": lambda: self._count(
                requests.metadata_token, [self.METADATA_SERVICE]
            ),
            "SSH on the host": lambda: self._count(
                self._ssh, [str(network.host) for network in self._networks]
            ),
            "the VPC's resolver, link-local": lambda: self._count(
                requests.dns, [self.RESOLVER]
            ),
            "the VPC's resolver, private": lambda: self._count(
                requests.dns, private_resolvers
            ),
            # The most on one network: slots on two of them aren't each other's neighbors.
            self.OTHER_SLOT: lambda: max(
                self._count(self._ssh, network.neighbors) for network in self._networks
            ),
        }

    # --- Private methods ---

    @staticmethod
    def _answered(count: int, enough: int = 1) -> Tuple[str, bool]:
        """
        :param count: How many answered.
        :param enough: How many must.
        :return: That it is right if so many did.
        """
        return (f"{count} answered" if count else "no answer"), count >= enough

    def _browses(self) -> bool:
        """
        :return: Whether a page of the internet is there.
        """
        return self._requests.web(self.INTERNET)

    def _calls_aws(self) -> bool:
        """
        :return: Whether AWS answered a call.
        """
        return self._requests.aws_api(self.AWS_API)

    def _count(self, is_answered: Callable[[str], bool], addresses: List[str]) -> int:
        """
        :param is_answered: Asks an address, and says whether anything answered.
        :param addresses: The addresses, which are asked at the same time.
        :return: How many answered.
        """
        with ThreadPoolExecutor(self.AT_ONCE) as pool:
            return sum(pool.map(is_answered, addresses))

    def _resolves(self) -> bool:
        """
        :return: Whether a name resolves.
        """
        return self._requests.resolves(self.NAME)

    @staticmethod
    def _silent(count: int) -> Tuple[str, bool]:
        """
        :param count: How many answered.
        :return: That it is right if none did.
        """
        return (f"{count} answered" if count else "no answer"), count == 0

    def _ssh(self, address: str) -> bool:
        """
        :param address: An address.
        :return: Whether anything answered on its SSH port.
        """
        return self._requests.tcp(address, self.SSH)

    def _works(self, ask: Callable[[], bool]) -> Tuple[str, bool]:
        """
        :param ask: Asks for something that must answer.
        :return: Whether it did, in one of a few tries.
        :raises OSError: What the last try failed with, if it did.
        """
        for left in reversed(range(self.TRIES)):
            try:
                if ask():
                    return "it answered", True
            except OSError:
                if not left:
                    raise
        return "no answer, or another one than expected", False


class Main:
    """
    The command: ``contents`` and ``reach`` in a slot, ``control`` on its host.
    """

    #: The pool's contents, from the repository's root. The test's fixture reads the same file.
    CONTENTS = Path("test_data") / "runnerd" / "runner_contents.json"

    # --- Public methods ---

    @classmethod
    def checks(cls, what: str) -> Checks:
        """
        :param what: What to check.
        :return: The checks.
        :raises SystemExit: If there is no such thing to check.
        """
        if what == "contents":
            path = Path(__file__).resolve().parent.parent / cls.CONTENTS
            return SlotContents(json.loads(path.read_text(encoding="utf-8"))).checks
        requests = Requests()
        if what == "reach":
            routes = Path("/proc/net/route").read_text(encoding="ascii")
            return SlotReach(
                [SlotNetwork.of_slot(routes, requests.source)], requests
            ).reach
        if what == "control":
            addresses = subprocess.run(
                ["ip", "-json", "-4", "address", "show"],
                check=True,
                stdout=subprocess.PIPE,
                text=True,
            ).stdout
            return SlotReach(SlotNetwork.of_host(addresses), requests).control
        raise SystemExit(f"Nothing to check: {what}. Say contents, reach or control.")


if __name__ == "__main__":
    sys.exit(0 if Main.checks("".join(sys.argv[1:])).run() else 1)

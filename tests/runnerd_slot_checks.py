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
import re
import socket
import struct
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException
from ipaddress import IPv4Address, IPv4Interface, IPv4Network
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Set
from urllib.error import HTTPError
from urllib.request import urlopen


class CheckFailed(Exception):
    """
    What a check found, and it isn't right. The text goes to a public log, so it names no address.
    """


class CommandFailed(CheckFailed):
    """
    A command that a check ran, and that failed. The text has the command's name and not its output.

    :param command: The command's name.
    :param code: Its exit code.
    """

    def __init__(self, command: str, code: int) -> None:
        super().__init__(f"{command} exited {code}")
        self.code = code


@dataclass(frozen=True)
class Check:
    """
    One check.

    :param name: Its name, for the log.
    :param run: Runs it. It returns what was found, in words that name no address, and raises ``CheckFailed`` if that
        isn't right.
    """

    name: str
    run: Callable[[], str]


class Checks:
    """
    Runs checks, and prints a line for each.

    :param checks: The checks, in order.
    """

    #: What each line begins with, which tells it from the rest of a log.
    PREFIX = "runnerd-slot: "
    RIGHT = "ok"
    WRONG = "WRONG"
    #: An address, which no result may have.
    ADDRESS_RE = re.compile(r"\b\d{1,3}(\.\d{1,3}){3}\b")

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
        :raises CheckFailed: If a check is there twice: either result could be the true one. The text doesn't repeat
            the line, which can have anything in it.
        """
        results: Dict[str, str] = {}
        for number, line in enumerate(log.splitlines(), start=1):
            _, prefix, text = line.partition(cls.PREFIX)
            if prefix:
                name, _, result = text.partition(": ")
                if name in results:
                    raise CheckFailed(
                        f"line {number} has a check that was there before"
                    )
                results[name] = result.strip()
        return results

    @classmethod
    def read(cls, log: str, names: List[str]) -> Dict[str, str]:
        """
        Read a log whose results are to be repeated in another one.

        :param log: A log that has the lines of a run.
        :param names: The names of the checks that it must have, in order.
        :return: Each check's result, by its name, right or wrong. None has an address.
        :raises CheckFailed: If a check is missing or there twice, there is another one, or a result has an address. The
            text has the names of the known checks only, and none of the log.
        """
        results = cls.parse(log)
        if list(results) != names:
            missing = [name for name in names if name not in results]
            others = len(set(results) - set(names))
            raise CheckFailed(
                f"the log has {len(results)} checks of {len(names)}, without {missing}, and {others} unknown"
            )
        addresses = [
            name
            for name, result in results.items()
            # A package's version may look like one.
            if not name.startswith("package ") and cls.ADDRESS_RE.search(result)
        ]
        if addresses:
            raise CheckFailed(f"an address is in the result of {addresses}")
        return results

    def run(self) -> None:
        """
        Run every check, also after one that went wrong, and print a line for each.

        :raises CheckFailed: If any went wrong.
        """
        wrong = []
        for check in self._checks:
            try:
                result = f"{self.RIGHT}: {check.run()}"
            except CheckFailed as error:
                result = f"{self.WRONG}: {error}"
            except OSError as error:
                # The error's own text can have an address or a host's name.
                code = errno.errorcode.get(error.errno or 0, "no code")
                result = f"{self.WRONG}: {type(error).__name__} ({code})"
            except HTTPException as error:
                result = f"{self.WRONG}: {type(error).__name__}"
            print(f"{self.PREFIX}{check.name}: {result}", flush=True)
            if not result.startswith(f"{self.RIGHT}: "):
                wrong.append(check.name)
        if wrong:
            raise CheckFailed(
                f"{len(wrong)} of {len(self._checks)} went wrong: {', '.join(wrong)}"
            )


class SlotContents:
    """
    Checks that the pool's contents are in the slot.

    :param contents: The contents, under runnerd's keys: ``packages``, ``apt_repositories`` and ``prepull_images``.
    """

    #: Where runnerd puts a repository's source.
    SOURCE = "/etc/apt/sources.list.d/runnerd-{name}.sources"
    #: How long a command may take, in seconds.
    TIMEOUT = 180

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

    def _image(self, name: str) -> str:
        """
        :param name: An image.
        :return: That docker ran a container from it without a pull.
        :raises CheckFailed: If it didn't.
        """
        self._output("docker", "run", "--rm", "--pull=never", "--entrypoint=true", name)
        return "a container ran from it without a pull"

    def _installed(self, package: str) -> str:
        """
        :param package: A Debian package.
        :return: The version that is installed.
        :raises CheckFailed: If none is.
        """
        try:
            output = self._output(
                "dpkg-query",
                "--show",
                "--showformat=${db:Status-Status} ${Version}",
                package,
            )
        except CommandFailed as error:
            # 1: dpkg knows no such package. 2 is an error of its own.
            if error.code != 1:
                raise
            raise CheckFailed("not installed") from error
        status, _, version = output.partition(" ")
        if status != "installed" or not version:
            raise CheckFailed("not installed")
        return version

    def _offered(self, package: str, repository: Dict, scope: List[str]) -> Set[str]:
        """
        :param package: A Debian package.
        :param repository: An apt repository.
        :param scope: apt's options that leave it the repository's source alone.
        :return: The versions that the repository has of the package.
        :raises CheckFailed: If apt can't say.
        """
        versions = set()
        for line in self._output("apt-cache", *scope, "madison", package).splitlines():
            offered = [part.strip() for part in line.split("|")]
            if len(offered) == 3 and offered[2].startswith(
                repository["url"].rstrip("/") + " "
            ):
                versions.add(offered[1])
        return versions

    @classmethod
    def _output(cls, *command: str) -> str:
        """
        :param command: A command.
        :return: What it printed.
        :raises CommandFailed: If it failed. What it printed until then proves nothing.
        :raises CheckFailed: If it didn't end in ``TIMEOUT`` seconds.
        """
        name = command[1] if command[0] == "sudo" else command[0]
        try:
            result = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=cls.TIMEOUT,
                check=False,
            )
        except subprocess.TimeoutExpired as error:
            raise CheckFailed(f"{name} didn't end in {cls.TIMEOUT} s") from error
        if result.returncode:
            raise CommandFailed(name, result.returncode)
        return result.stdout

    def _package(self, name: str) -> str:
        """
        :param name: A Debian package.
        :return: Its version.
        :raises CheckFailed: If it isn't installed.
        """
        return f"version {self._installed(name)}"

    def _repository(self, repository: Dict) -> str:
        """
        :param repository: An apt repository.
        :return: That apt reads it, with its key, and which of the pool's packages came from it.
        :raises CheckFailed: If apt doesn't read it, or none came from it.
        """
        source = self.SOURCE.format(name=repository["name"])
        if not Path(source).is_file():
            raise CheckFailed("it has no source")
        # This source alone, both to read it and to ask what it has: another one's failure isn't this one's, and
        # another one's packages aren't either. Without apt's cache, which is made from every source.
        scope = [
            "-o",
            f"Dir::Etc::sourcelist={source}",
            "-o",
            "Dir::Etc::sourceparts=-",
            "-o",
            "Dir::Cache::pkgcache=",
            "-o",
            "Dir::Cache::srcpkgcache=",
        ]
        output = self._output(
            "sudo",
            "apt-get",
            *scope,
            "-o",
            "APT::Get::List-Cleanup=0",
            "-o",
            "DPkg::Lock::Timeout=120",
            "update",
        )
        # apt-get exits 0 also when it couldn't fetch a source, and goes on with what it had of it.
        problems = [line for line in output.splitlines() if line[:2] in ("E:", "W:")]
        if problems:
            raise CheckFailed(f"apt-get update has {len(problems)} errors")
        for package in self._contents["packages"]:
            offered = self._offered(package, repository, scope)
            if offered and self._installed(package) in offered:
                return f"apt reads it, and {package} came from it"
        raise CheckFailed("none of the pool's packages came from it")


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
        :raises CheckFailed: If the network is too large to ask each.
        """
        size = self.interface.network.num_addresses
        if size > self.MOST_ADDRESSES:
            raise CheckFailed(f"the slots' network has {size} addresses")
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
    def _answered(count: int, enough: int = 1) -> str:
        """
        :param count: How many answered.
        :param enough: How many must.
        :return: How many answered.
        :raises CheckFailed: If fewer did than must.
        """
        found = f"{count} answered" if count else "no answer"
        if count < enough:
            raise CheckFailed(found)
        return found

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
    def _silent(count: int) -> str:
        """
        :param count: How many answered.
        :return: That none did.
        :raises CheckFailed: If any did.
        """
        if count:
            raise CheckFailed(f"{count} answered")
        return "no answer"

    def _ssh(self, address: str) -> bool:
        """
        :param address: An address.
        :return: Whether anything answered on its SSH port.
        """
        return self._requests.tcp(address, self.SSH)

    def _works(self, ask: Callable[[], bool]) -> str:
        """
        :param ask: Asks for something that must answer.
        :return: That it did, in one of a few tries.
        :raises CheckFailed: If it didn't.
        :raises OSError: What the last try failed with, if it did.
        """
        for left in reversed(range(self.TRIES)):
            try:
                if ask():
                    return "it answered"
            except OSError:
                if not left:
                    raise
        raise CheckFailed("no answer, or another one than expected")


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

    @classmethod
    def run(cls, arguments: List[str]) -> None:
        """
        :param arguments: The command's arguments: what to check.
        :raises SystemExit: If a check went wrong, or there is nothing to check.
        """
        try:
            cls.checks("".join(arguments)).run()
        except CheckFailed as error:
            raise SystemExit(f"Failed: {error}") from error


if __name__ == "__main__":
    Main.run(sys.argv[1:])

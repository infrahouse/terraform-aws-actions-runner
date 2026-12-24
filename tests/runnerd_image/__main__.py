"""
``make runnerd-test-image``: makes the image test_runnerd_mode's hosts boot, by hand. Neither the tests nor CI run it.

It launches an On-Demand instance with nested virtualization in a network of its own, whose user data, ``builder.sh``,
installs Multipass and runnerd and builds three slots. It stops the instance, makes an image of it, and removes
everything else it made. If a step fails, or it is stopped with Ctrl-C, it makes no image, and removes everything.

With ``--copy-from`` it copies another region's image instead, which is quicker than a second build.

See ``tests/runnerd_image/__init__.py`` for why it exists, when to run it again, and when it goes.
"""

import argparse
import logging
import re
import signal
import sys
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic, sleep
from types import FrameType
from typing import Callable, Dict, List, Optional, Tuple

from boto3 import Session
from botocore.client import BaseClient
from botocore.exceptions import ClientError
from infrahouse_core.aws import get_session

from tests.conftest import NestedVirtualizationTypes
from tests.runnerd_checks import RunnerdInputs
from tests.runnerd_image import RunnerdTestImage

LOG = logging.getLogger("runnerd_image")


class RunnerdTestImageBuilder:
    """
    Makes the runnerd test's image in one region.

    Everything it creates carries the tag ``BUILD_TAG`` with this build's name, given in the call that creates it. The
    cleanup goes by the tag, so it also finds what a call created whose answer never came: a Ctrl-C can fall anywhere.

    :param role_arn: The role to work with, in the test account.
    :param region: The region to make the image in.
    """

    BUILD_TAG = "runnerd_test_image_build"
    #: 4 vCPUs and 16 GiB, SEC-91's builder first.
    INSTANCE_TYPES = (
        "m7i-flex.xlarge",
        "m7i.xlarge",
        "m8i-flex.xlarge",
        "m8i.xlarge",
    )
    ROOT_VOLUME_GB = 60
    VPC_CIDR = "10.95.0.0/24"
    USER_DATA = Path(__file__).with_name("builder.sh")
    COMMIT_PLACEHOLDER = "@RUNNERD_COMMIT@"
    #: What builder.sh prints on the serial console.
    RESULT_RE = re.compile(r"RUNNERD-TEST-IMAGE\|(\w+)\|([^\r\n]*)")
    BUILT_RE = re.compile(
        r"runner=(?P<runner>[0-9.]+) multipass=(?P<multipass>\S+) runnerd=(?P<runnerd>[0-9a-f]{40})\b"
    )
    BUILD_TIMEOUT = 4200
    IMAGE_TIMEOUT = 3600
    CLEANUP_TIMEOUT = 900
    POLL_SECONDS = 15
    #: The role's session is a chained one, of an hour at most. A new one well before that.
    SESSION_SECONDS = 1800

    def __init__(self, role_arn: Optional[str], region: str):
        self._role_arn = role_arn
        self._region = region
        self._name = f"runnerd-test-image-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}"
        self._session: Optional[Session] = None
        self._session_expires = 0.0

    # --- Public methods ---

    def build(self) -> str:
        """
        Make the image from Canonical's Ubuntu 24.04.

        :return: The image's ID.
        :raises RuntimeError: If a step fails, or something couldn't be removed.
        """
        image_id = None
        try:
            instance_id = self._launch(*self._instance_type_and_zone())
            versions = self._wait_for_build(instance_id)
            LOG.info("Stopping %s", instance_id)
            self._ec2.stop_instances(InstanceIds=[instance_id])
            self._ec2.get_waiter("instance_stopped").wait(InstanceIds=[instance_id])
            tags = self._image_tags(versions["runner"], versions["multipass"])
            created_id = self._ec2.create_image(
                InstanceId=instance_id,
                Name=self._image_name(versions["runner"]),
                Description=self._description(versions["runner"]),
                TagSpecifications=self._tag_specifications("image", tags)
                + self._tag_specifications("snapshot", tags),
            )["ImageId"]
            self._wait_for_image(created_id)
            image_id = created_id
        finally:
            self._clean_up(image_id)
        return image_id

    def copy(self, source_region: str) -> str:
        """
        Copy another region's image.

        :param source_region: The region that has it.
        :return: The copy's ID.
        :raises RuntimeError: If the copy fails, or something couldn't be removed.
        """
        source = RunnerdTestImage(
            self._get_session().client("ec2", region_name=source_region)
        ).latest
        tags = {tag["Key"]: tag["Value"] for tag in source["Tags"]}
        tags[self.BUILD_TAG] = self._name
        image_id = None
        try:
            created_id = self._ec2.copy_image(
                Name=source["Name"],
                Description=source["Description"],
                SourceImageId=source["ImageId"],
                SourceRegion=source_region,
                TagSpecifications=self._tag_specifications("image", tags)
                + self._tag_specifications("snapshot", tags),
            )["ImageId"]
            self._wait_for_image(created_id)
            image_id = created_id
        finally:
            self._clean_up(image_id)
        return image_id

    @staticmethod
    def end_on_signal(number: int, _: Optional[FrameType]) -> None:
        """
        End the tool on a signal the way Ctrl-C does, so that it cleans up.

        :param number: The signal.
        :raises SystemExit: Always.
        """
        sys.exit(128 + number)

    # --- Private properties ---

    @property
    def _ec2(self) -> BaseClient:
        """
        :return: An EC2 client in the build's region, with credentials that last for at least another half an hour.
        """
        return self._get_session().client("ec2", region_name=self._region)

    # --- Private methods ---

    def _clean_up(self, image_id: Optional[str]) -> None:
        """
        Remove everything the build made but the image. A Ctrl-C is ignored from here on.

        :param image_id: The image to keep, with its snapshot. ``None``: the build failed, and none is kept.
        :raises RuntimeError: If something is left. The message names it.
        """
        for number in (signal.SIGINT, signal.SIGTERM):
            signal.signal(number, signal.SIG_IGN)
        LOG.info(
            "Removing what the build made; this takes a few minutes, let it finish"
        )
        steps: List[Tuple[str, Callable[[], List[str]], Callable[[str], None]]] = [
            ("instance", self._instances, self._terminate),
        ]
        if image_id is None:
            steps += [
                ("image", self._images, self._deregister),
                ("snapshot", self._snapshots, self._delete_snapshot),
            ]
        steps += [
            ("security group", self._security_groups, self._delete_security_group),
            ("subnet", self._subnets, self._delete_subnet),
            ("internet gateway", self._gateways, self._delete_gateway),
            ("VPC", self._vpcs, self._delete_vpc),
        ]
        left = []
        for what, find, remove in steps:
            left += [f"{what} {resource}" for resource in self._remove(find, remove)]
        if left:
            raise RuntimeError(
                f"Couldn't remove {', '.join(left)} in {self._region}: remove it by hand. Its tag {self.BUILD_TAG} "
                f"is {self._name}."
            )
        LOG.info("Everything the build made is removed, but the image: %s", image_id)

    def _create_network(self, zone: str) -> Tuple[str, str]:
        """
        Make a VPC with one public subnet, and a security group with no inbound rule: the account has no default VPC.

        :param zone: The subnet's availability zone.
        :return: The IDs of the subnet and the security group.
        """
        vpc_id = self._ec2.create_vpc(
            CidrBlock=self.VPC_CIDR, TagSpecifications=self._build_tags("vpc")
        )["Vpc"]["VpcId"]
        self._ec2.get_waiter("vpc_available").wait(VpcIds=[vpc_id])
        subnet_id = self._ec2.create_subnet(
            VpcId=vpc_id,
            CidrBlock=self.VPC_CIDR,
            AvailabilityZone=zone,
            TagSpecifications=self._build_tags("subnet"),
        )["Subnet"]["SubnetId"]
        gateway_id = self._ec2.create_internet_gateway(
            TagSpecifications=self._build_tags("internet-gateway")
        )["InternetGateway"]["InternetGatewayId"]
        self._ec2.attach_internet_gateway(InternetGatewayId=gateway_id, VpcId=vpc_id)
        route_table_id = self._ec2.describe_route_tables(
            Filters=[{"Name": "vpc-id", "Values": [vpc_id]}]
        )["RouteTables"][0]["RouteTableId"]
        self._ec2.create_route(
            RouteTableId=route_table_id,
            DestinationCidrBlock="0.0.0.0/0",
            GatewayId=gateway_id,
        )
        group_id = self._ec2.create_security_group(
            GroupName=self._name,
            Description="The builder of the runnerd test image: no inbound rule",
            VpcId=vpc_id,
            TagSpecifications=self._build_tags("security-group"),
        )["GroupId"]
        return subnet_id, group_id

    def _build_filter(self) -> List[Dict]:
        """
        :return: The filter that finds what this build made.
        """
        return [{"Name": f"tag:{self.BUILD_TAG}", "Values": [self._name]}]

    def _build_tags(self, resource_type: str) -> List[Dict]:
        """
        :param resource_type: The type of the resource being created.
        :return: ``TagSpecifications`` with the tags of everything but the image.
        """
        return self._tag_specifications(
            resource_type,
            {
                "Name": self._name,
                self.BUILD_TAG: self._name,
                "created_by": "infrahouse/terraform-aws-actions-runner",
            },
        )

    @staticmethod
    def _description(runner_version: str) -> str:
        """
        :param runner_version: The GitHub Actions runner's version in the slots.
        :return: The image's description.
        """
        return (
            f"For test_runnerd_mode of terraform-aws-actions-runner only (SEC-95), until SEC-93 publishes an image: "
            f"runnerd {RunnerdTestImage.COMMIT[:7]}, runner {runner_version}, 3 slots"
        )

    def _delete_gateway(self, gateway_id: str) -> None:
        """
        :param gateway_id: The internet gateway to detach and delete.
        """
        for gateway in self._ec2.describe_internet_gateways(
            InternetGatewayIds=[gateway_id]
        )["InternetGateways"]:
            for attachment in gateway["Attachments"]:
                self._ec2.detach_internet_gateway(
                    InternetGatewayId=gateway_id, VpcId=attachment["VpcId"]
                )
        self._ec2.delete_internet_gateway(InternetGatewayId=gateway_id)

    def _delete_security_group(self, group_id: str) -> None:
        """
        :param group_id: The security group to delete.
        """
        self._ec2.delete_security_group(GroupId=group_id)

    def _delete_snapshot(self, snapshot_id: str) -> None:
        """
        :param snapshot_id: The snapshot to delete.
        """
        self._ec2.delete_snapshot(SnapshotId=snapshot_id)

    def _delete_subnet(self, subnet_id: str) -> None:
        """
        :param subnet_id: The subnet to delete.
        """
        self._ec2.delete_subnet(SubnetId=subnet_id)

    def _delete_vpc(self, vpc_id: str) -> None:
        """
        :param vpc_id: The VPC to delete.
        """
        self._ec2.delete_vpc(VpcId=vpc_id)

    def _deregister(self, image_id: str) -> None:
        """
        :param image_id: The image to deregister. Its snapshot is deleted after it.
        """
        self._ec2.deregister_image(ImageId=image_id)

    def _gateways(self) -> List[str]:
        """
        :return: The build's internet gateways.
        """
        return [
            gateway["InternetGatewayId"]
            for gateway in self._ec2.describe_internet_gateways(
                Filters=self._build_filter()
            )["InternetGateways"]
        ]

    def _get_session(self) -> Session:
        """
        :return: A session with the role's credentials, a new one every ``SESSION_SECONDS``.
        """
        if self._session is None or monotonic() >= self._session_expires:
            self._session = get_session(
                role_arn=self._role_arn,
                region=self._region,
                session_name="runnerd-test-image",
            )
            self._session_expires = monotonic() + self.SESSION_SECONDS
        return self._session

    @staticmethod
    def _image_name(runner_version: str) -> str:
        """
        :param runner_version: The GitHub Actions runner's version in the slots.
        :return: The image's name: what it is for, the runnerd commit, the runner's version, and when it was made.
        """
        return (
            f"runnerd-test-{RunnerdTestImage.COMMIT[:7]}-runner-{runner_version}-"
            f"{datetime.now(timezone.utc):%Y%m%d%H%M%S}"
        )

    def _image_tags(self, runner_version: str, multipass_version: str) -> Dict:
        """
        :param runner_version: The GitHub Actions runner's version in the slots.
        :param multipass_version: The host's Multipass version.
        :return: The tags of the image and its snapshot.
        """
        return {
            "Name": self._image_name(runner_version),
            self.BUILD_TAG: self._name,
            "created_by": "infrahouse/terraform-aws-actions-runner",
            "purpose": "test_runnerd_mode, until SEC-93 publishes the runnerd host's image",
            RunnerdTestImage.COMMIT_TAG: RunnerdTestImage.COMMIT,
            "runner_version": runner_version,
            "multipass_version": multipass_version,
        }

    def _images(self) -> List[str]:
        """
        :return: The build's images.
        """
        return [
            image["ImageId"]
            for image in self._ec2.describe_images(
                Owners=["self"], Filters=self._build_filter()
            )["Images"]
        ]

    def _instance_type_and_zone(self) -> Tuple[str, str]:
        """
        :return: The first of ``INSTANCE_TYPES`` the region has, with nested virtualization, and a zone that has it.
        :raises RuntimeError: If the region has none.
        """
        types = NestedVirtualizationTypes(self._ec2)
        zones: Dict[str, List[str]] = {}
        for offering in self._ec2.describe_instance_type_offerings(
            LocationType="availability-zone",
            Filters=[{"Name": "instance-type", "Values": list(self.INSTANCE_TYPES)}],
        )["InstanceTypeOfferings"]:
            zones.setdefault(offering["InstanceType"], []).append(offering["Location"])
        for instance_type in self.INSTANCE_TYPES:
            if instance_type in zones and types.has_feature(instance_type):
                return instance_type, sorted(zones[instance_type])[0]
        raise RuntimeError(
            f"{self._region} has none of {', '.join(self.INSTANCE_TYPES)} with nested virtualization"
        )

    def _instances(self) -> List[str]:
        """
        :return: The build's instances that aren't terminated.
        """
        return [
            instance["InstanceId"]
            for reservation in self._ec2.describe_instances(
                Filters=self._build_filter()
            )["Reservations"]
            for instance in reservation["Instances"]
            if instance["State"]["Name"] != "terminated"
        ]

    def _launch(self, instance_type: str, zone: str) -> str:
        """
        Launch the builder: On-Demand, with nested virtualization and no role.

        :param instance_type: Its instance type.
        :param zone: Its availability zone.
        :return: The instance's ID.
        """
        image_id = RunnerdInputs(
            self._get_session(), self._region
        ).ubuntu_noble_image_id
        subnet_id, group_id = self._create_network(zone)
        user_data = self.USER_DATA.read_text(encoding="utf-8").replace(
            self.COMMIT_PLACEHOLDER, RunnerdTestImage.COMMIT
        )
        instance_id = self._ec2.run_instances(
            ImageId=image_id,
            InstanceType=instance_type,
            MinCount=1,
            MaxCount=1,
            CpuOptions={"NestedVirtualization": "enabled"},
            # If the tool dies, the instance's own shutdown timer ends it.
            InstanceInitiatedShutdownBehavior="terminate",
            MetadataOptions={"HttpTokens": "required", "HttpPutResponseHopLimit": 1},
            NetworkInterfaces=[
                {
                    "DeviceIndex": 0,
                    "SubnetId": subnet_id,
                    "Groups": [group_id],
                    "AssociatePublicIpAddress": True,
                }
            ],
            BlockDeviceMappings=[
                {
                    "DeviceName": "/dev/sda1",
                    "Ebs": {
                        "VolumeSize": self.ROOT_VOLUME_GB,
                        "VolumeType": "gp3",
                        "DeleteOnTermination": True,
                    },
                }
            ],
            UserData=user_data,
            TagSpecifications=self._build_tags("instance") + self._build_tags("volume"),
        )["Instances"][0]["InstanceId"]
        LOG.info(
            "Builder %s: %s in %s, from %s", instance_id, instance_type, zone, image_id
        )
        return instance_id

    def _remove(
        self, find: Callable[[], List[str]], remove: Callable[[str], None]
    ) -> List[str]:
        """
        Remove one kind of the build's resources, and wait until they are gone. AWS refuses to delete what another
        resource still uses, for a while after that one is deleted too, so a refusal is tried again.

        :param find: Lists the resources that are left.
        :param remove: Removes one.
        :return: What is still there after ``CLEANUP_TIMEOUT`` seconds: nothing, if all went well.
        """
        deadline = monotonic() + self.CLEANUP_TIMEOUT
        while True:
            left = find()
            if not left or monotonic() >= deadline:
                return left
            for resource in left:
                try:
                    remove(resource)
                except ClientError as error:
                    LOG.info("%s isn't removed yet: %s", resource, error)
            sleep(self.POLL_SECONDS)

    def _security_groups(self) -> List[str]:
        """
        :return: The build's security groups.
        """
        return [
            group["GroupId"]
            for group in self._ec2.describe_security_groups(
                Filters=self._build_filter()
            )["SecurityGroups"]
        ]

    def _snapshots(self) -> List[str]:
        """
        :return: The build's snapshots.
        """
        return [
            snapshot["SnapshotId"]
            for snapshot in self._ec2.describe_snapshots(
                OwnerIds=["self"], Filters=self._build_filter()
            )["Snapshots"]
        ]

    def _subnets(self) -> List[str]:
        """
        :return: The build's subnets.
        """
        return [
            subnet["SubnetId"]
            for subnet in self._ec2.describe_subnets(Filters=self._build_filter())[
                "Subnets"
            ]
        ]

    @staticmethod
    def _tag_specifications(resource_type: str, tags: Dict[str, str]) -> List[Dict]:
        """
        :param resource_type: The type of the resource being created.
        :param tags: Its tags.
        :return: ``TagSpecifications`` for that type.
        """
        return [
            {
                "ResourceType": resource_type,
                "Tags": [{"Key": key, "Value": value} for key, value in tags.items()],
            }
        ]

    def _terminate(self, instance_id: str) -> None:
        """
        :param instance_id: The instance to terminate.
        """
        self._ec2.terminate_instances(InstanceIds=[instance_id])

    def _vpcs(self) -> List[str]:
        """
        :return: The build's VPCs.
        """
        return [
            vpc["VpcId"]
            for vpc in self._ec2.describe_vpcs(Filters=self._build_filter())["Vpcs"]
        ]

    def _wait_for_build(self, instance_id: str) -> Dict[str, str]:
        """
        Follow builder.sh on the instance's serial console until it says that the slots are built.

        :param instance_id: The builder.
        :return: The versions it reports: ``runner``, ``multipass`` and ``runnerd``.
        :raises RuntimeError: If it reports a failure, ends, or isn't done after ``BUILD_TIMEOUT`` seconds.
        """
        deadline = monotonic() + self.BUILD_TIMEOUT
        seen: List[Tuple[str, str]] = []
        output = ""
        while monotonic() < deadline:
            sleep(self.POLL_SECONDS)
            output = (
                self._ec2.get_console_output(InstanceId=instance_id, Latest=True).get(
                    "Output"
                )
                or output
            )
            # Each line is on the console twice: the script writes it there, and so does cloud-init.
            for result in self.RESULT_RE.findall(output):
                if result not in seen:
                    seen.append(result)
                    LOG.info("Builder: %s: %s", *result)
            built = next(
                (
                    match
                    for status, what in seen
                    if status == "BUILT" and (match := self.BUILT_RE.match(what))
                ),
                None,
            )
            if built:
                assert built["runnerd"] == RunnerdTestImage.COMMIT, built.group(0)
                return built.groupdict()
            failed = [what for status, what in seen if status == "FAILED"]
            if failed or instance_id not in self._instances():
                break
        raise RuntimeError(
            f"Builder {instance_id} built no slots: "
            f"{next((what for status, what in seen if status == 'FAILED'), 'it ended, or ran out of time')}. "
            f"The end of its console:\n" + "\n".join(output.splitlines()[-60:])
        )

    def _wait_for_image(self, image_id: str) -> None:
        """
        :param image_id: The image to wait for, until it is available.
        :raises RuntimeError: If it fails, or isn't available after ``IMAGE_TIMEOUT`` seconds.
        """
        started = monotonic()
        state = "pending"
        while monotonic() - started < self.IMAGE_TIMEOUT:
            # An image just made may not be listed yet.
            images = self._ec2.describe_images(
                Owners=["self"],
                Filters=[{"Name": "image-id", "Values": [image_id]}],
            )["Images"]
            state = images[0]["State"] if images else "pending"
            LOG.info("Image %s: %s after %d s", image_id, state, monotonic() - started)
            if state == "available":
                assert not images[0]["Public"], images[0]
                return
            if state != "pending":
                break
            sleep(2 * self.POLL_SECONDS)
        raise RuntimeError(f"Image {image_id} isn't available: {state}")


def main() -> None:
    """Make the image, or copy it, and print its ID."""
    parser = argparse.ArgumentParser(
        prog="make runnerd-test-image", description=__doc__.split("\n\n", maxsplit=1)[0]
    )
    parser.add_argument("--region", required=True, help="where the image goes")
    parser.add_argument(
        "--role-arn", help="the test account's role; default: your own credentials"
    )
    parser.add_argument(
        "--copy-from", help="copy this region's image instead of building one"
    )
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s"
    )
    signal.signal(signal.SIGTERM, RunnerdTestImageBuilder.end_on_signal)
    builder = RunnerdTestImageBuilder(args.role_arn, args.region)
    image_id = builder.copy(args.copy_from) if args.copy_from else builder.build()
    print(f"{args.region}: {image_id}")


if __name__ == "__main__":
    main()

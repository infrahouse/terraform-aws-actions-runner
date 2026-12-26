"""
The image test_runnerd_mode's hosts boot (SEC-95, slice 2): Canonical's Ubuntu 24.04 with Multipass, runnerd and three
built slots.

It is temporary. A runnerd host is to boot an ordinary Ubuntu image and make its own slots, which waits for
puppet-code (SEC-94, part 3d). Until then the Puppet role takes the slots as the image has them, so
``make runnerd-test-image`` makes such an image by hand, in the test account. Once a host makes its slots, the test
boots Canonical's image, and this package goes, with its make target (SEC-95, slice 5).

Until then, make a new image, in both of the tests' regions, when runnerd's ``base.yaml`` moves to a new runner
version: GitHub wants every runner release installed within 30 days. Set ``RunnerdTestImage.COMMIT`` to the runnerd
commit with that version, run the target, and delete the old images with their snapshots.
"""

import logging
from typing import Dict

from botocore.client import BaseClient

LOG = logging.getLogger(__name__)


class RunnerdTestImage:
    """
    Finds the runnerd test's image in one region of the test account.

    :param ec2_client: Boto3 EC2 client, in the test's region.
    """

    #: The infrahouse/runnerd commit the image has, and its slots were built with.
    COMMIT = "fc2ca1f7502582847c373848f38952b5480262a1"
    #: The image's tag with that commit. Only an image ``make runnerd-test-image`` made has it: the second image ID
    #: that test_runnerd_mode registers doesn't, so no other run takes that one.
    COMMIT_TAG = "runnerd_commit"

    def __init__(self, ec2_client: BaseClient):
        self._ec2_client = ec2_client

    @property
    def latest(self) -> Dict:
        """
        :return: The newest image of the account, in the region, built from ``COMMIT``, as ``DescribeImages`` has it.
        :raises AssertionError: If there is none. The message names the make target that makes it.
        """
        region = self._ec2_client.meta.region_name
        images = self._ec2_client.describe_images(
            Owners=["self"],
            Filters=[
                {"Name": f"tag:{self.COMMIT_TAG}", "Values": [self.COMMIT]},
                {"Name": "state", "Values": ["available"]},
            ],
        )["Images"]
        assert images, (
            f"The test account has no image in {region} built from runnerd {self.COMMIT}. Make it, by hand: "
            f"make runnerd-test-image REGION={region} (about 35 minutes), or copy another region's: "
            f"make runnerd-test-image REGION={region} COPY_FROM=<region>."
        )
        image = max(images, key=lambda candidate: candidate["CreationDate"])
        LOG.info("The runnerd test's image: %s (%s)", image["ImageId"], image["Name"])
        return image

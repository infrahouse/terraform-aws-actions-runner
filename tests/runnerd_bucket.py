"""
Integration checks of a runnerd pool's slot image bucket (SEC-95, slices 4 and 5), on S3 itself.

The pool's hosts share the image of their slots through the bucket: one host builds it and writes it under ``images/``,
under a lock that is an object under ``locks/``, and the others download it. The bucket's policy binds everybody, so
the test tries it with its own role, an administrator's: what the policy refuses that role, it refuses a host.
"""

import logging
import re
from typing import Callable, Dict, List, Tuple
from uuid import uuid4

from botocore.client import BaseClient
from botocore.exceptions import BotoCoreError, ClientError

LOG = logging.getLogger(__name__)


class SlotImageBucket:
    """
    Checks of the bucket through which a runnerd pool's hosts share their slot image. The test's log is public, so
    nothing here says the bucket's name.

    :param s3_client: Boto3 S3 client in the bucket's region, with the test's own role.
    :param bucket: The bucket's name: the host's fact ``slot_image_bucket``.
    """

    IMAGES_PREFIX = "images/"
    LOCKS_PREFIX = "locks/"
    #: The module's name prefix of the bucket.
    NAME_PREFIX = "runnerd-slot-images-"
    #: The bucket's lifecycle rules, by ID: what each applies to, and after how many days it deletes it. An image is
    #: made again after a week, with newer packages; a lock a day old has no holder; an upload a day old has no host.
    LIFECYCLE = {
        "slot-images": ("images/", {"Expiration": {"Days": 7}}),
        "locks": ("locks/", {"Expiration": {"Days": 1}}),
        "unfinished-uploads": (
            "",
            {"AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 1}},
        ),
    }
    #: What S3 answers a request that the bucket's policy refuses, and one whose condition doesn't hold.
    REFUSED = "AccessDenied"
    CONDITION_FAILED = "PreconditionFailed"
    OK = "ok"
    #: A multipart upload's one part. S3 takes a last part of any size.
    PART = b"slot image, part 1\n" * 64
    #: The keys that this class writes. A host's have the image's ID there.
    _TESTS_OWN_RE = re.compile(r"^(images|locks)/(test|left-by-the-test)-")

    def __init__(self, s3_client: BaseClient, bucket: str) -> None:
        self._s3 = s3_client
        self._bucket = bucket
        # Keys no other run of the test wrote: a kept pool's bucket has the earlier runs' objects.
        self._run = uuid4().hex[:12]
        self._first_etags: Dict[str, str] = {}

    # --- Public properties ---

    @property
    def exists(self) -> bool:
        """
        :return: Whether S3 has the bucket.
        """
        try:
            self._s3.head_bucket(Bucket=self._bucket)
        except ClientError as error:
            if error.response["Error"]["Code"] in ("404", "NoSuchBucket"):
                return False
            raise
        return True

    # --- Public methods ---

    def assert_host_image(self, image_id: str, size: int, sha256: str) -> None:
        """
        Fail unless the bucket has what a host that built the slot image leaves in it: the image, whose checksum is
        with it, and no lock. What the test itself wrote doesn't count: a kept pool's bucket has that.

        :param image_id: The image's ID.
        :param size: The size of the host's own copy, in bytes.
        :param sha256: The SHA-256 of that copy.
        :raises AssertionError: If something differs.
        """
        listed = [key for key in self._keys if not self._TESTS_OWN_RE.match(key)]
        key = f"{self.IMAGES_PREFIX}{image_id}.qcow2"
        assert listed == [key], f"The bucket holds {listed}, not only {key}"
        head = self._s3.head_object(Bucket=self._bucket, Key=key)
        stored = (head["ContentLength"], head["Metadata"].get("sha256"))
        assert stored == (
            size,
            sha256,
        ), f"{key}: {stored}, and the host's copy: {(size, sha256)}"
        LOG.info(
            "The bucket holds %s, %d bytes with SHA-256 %s, and no lock",
            key,
            size,
            sha256,
        )

    def assert_lifecycle(self) -> None:
        """
        Fail unless the bucket's lifecycle rules are ``LIFECYCLE``'s, all enabled, and no other.

        :raises AssertionError: If a rule is missing, differs or is disabled, or there is another.
        """
        rules = self._s3.get_bucket_lifecycle_configuration(Bucket=self._bucket)[
            "Rules"
        ]
        LOG.info("The bucket's lifecycle rules: %s", rules)
        actual = {}
        for rule in rules:
            assert rule["Status"] == "Enabled", rule
            actions = {
                key: value
                for key, value in rule.items()
                if key not in ("ID", "Status", "Filter", "Prefix")
            }
            actual[rule["ID"]] = (rule.get("Filter", {}).get("Prefix", ""), actions)
        assert actual == self.LIFECYCLE, actual

    def assert_policy(self) -> None:
        """
        Fail unless the bucket's policy lets through what a host does and refuses everything else, for the test's
        own administrator role too.

        - An image is written once: only with ``If-None-Match``, by a plain upload or a multipart one, and never
          again. A copy and a write with ``If-Match`` are refused: neither is a first write.
        - A lock is written and deleted only on a condition: ``If-None-Match`` to take it, ``If-Match`` to renew and
          to delete it. ``DeleteObjects``, by which Terraform empties a bucket, is refused too. Who holds the lock is
          not the policy's to know: a request with the lock's current ETag passes, whoever sends it.

        The objects it writes are deleted again, but for the images, which the policy lets nobody replace: the
        lifecycle rule expires them, or the destroy takes them.

        :raises AssertionError: If S3 answers a try otherwise. The message has every such try.
        """
        image = f"{self.IMAGES_PREFIX}test-{self._run}"
        upload = f"{self.IMAGES_PREFIX}test-{self._run}-multipart"
        lock = f"{self.LOCKS_PREFIX}test-{self._run}"
        # Each try runs when its turn comes: it may need what an earlier one wrote.
        tries: List[Tuple[str, str, Callable[[], str]]] = [
            (
                "a plain write of an image",
                self.REFUSED,
                lambda: self._put(image),
            ),
            (
                "a first conditional write of an image",
                self.OK,
                lambda: self._put(image, IfNoneMatch="*"),
            ),
            (
                "a second conditional write of the same image",
                self.CONDITION_FAILED,
                lambda: self._put(image, IfNoneMatch="*"),
            ),
            (
                "a write of an image with If-Match",
                self.REFUSED,
                lambda: self._put(image, IfMatch=self._first_etag(image)),
            ),
            (
                "a copy to a new image",
                self.REFUSED,
                lambda: self._code(
                    self._s3.copy_object,
                    Bucket=self._bucket,
                    Key=f"{image}-copy",
                    CopySource={"Bucket": self._bucket, "Key": image},
                ),
            ),
            (
                "a multipart upload of an image, completed without a condition",
                self.REFUSED,
                lambda: self._multipart(upload),
            ),
            (
                "a multipart upload of an image, completed with If-None-Match",
                self.OK,
                lambda: self._multipart(upload, IfNoneMatch="*"),
            ),
            (
                "a second multipart upload of the same image",
                self.CONDITION_FAILED,
                lambda: self._multipart(upload, IfNoneMatch="*"),
            ),
            ("a plain write of a lock", self.REFUSED, lambda: self._put(lock)),
            (
                "taking a lock, with If-None-Match",
                self.OK,
                lambda: self._put(lock, IfNoneMatch="*"),
            ),
            (
                "taking a lock that is held",
                self.CONDITION_FAILED,
                lambda: self._put(lock, IfNoneMatch="*"),
            ),
            ("a plain overwrite of a lock", self.REFUSED, lambda: self._put(lock)),
            (
                "a plain delete of a lock",
                self.REFUSED,
                lambda: self._code(
                    self._s3.delete_object, Bucket=self._bucket, Key=lock
                ),
            ),
            (
                "a delete of a lock by DeleteObjects",
                self.REFUSED,
                lambda: self._delete_objects(lock),
            ),
            (
                "renewing a lock, with If-Match",
                self.OK,
                lambda: self._put(
                    lock, body=b"renewed", IfMatch=self._first_etag(lock)
                ),
            ),
            (
                "a delete of a lock with the ETag from before its renewal",
                self.CONDITION_FAILED,
                lambda: self._code(
                    self._s3.delete_object,
                    Bucket=self._bucket,
                    Key=lock,
                    IfMatch=self._first_etag(lock),
                ),
            ),
            (
                "releasing a lock, with If-Match",
                self.OK,
                lambda: self._code(
                    self._s3.delete_object,
                    Bucket=self._bucket,
                    Key=lock,
                    IfMatch=self._etag(lock),
                ),
            ),
        ]
        wrong = []
        for what, expected, attempt in tries:
            try:
                answer = attempt()
            except ClientError as error:
                # A try that reads what an earlier one should have left, and finds it gone.
                answer = f"{error.response['Error']['Code']} on the way to it"
            LOG.info("The bucket's policy: %s: %s", what, answer)
            if answer != expected:
                wrong.append(f"{what}: {answer}, expected {expected}")
        assert not wrong, f"The bucket's policy isn't the module's: {wrong}"

    def assert_private(self) -> None:
        """
        Fail unless the bucket blocks all public access, has S3's own encryption, and has neither versioning nor a
        replica.

        :raises AssertionError: If a setting differs.
        """
        access = self._s3.get_public_access_block(Bucket=self._bucket)[
            "PublicAccessBlockConfiguration"
        ]
        assert access == {
            "BlockPublicAcls": True,
            "IgnorePublicAcls": True,
            "BlockPublicPolicy": True,
            "RestrictPublicBuckets": True,
        }, access
        status = self._s3.get_bucket_policy_status(Bucket=self._bucket)["PolicyStatus"]
        assert status["IsPublic"] is False, status
        rules = self._s3.get_bucket_encryption(Bucket=self._bucket)[
            "ServerSideEncryptionConfiguration"
        ]["Rules"]
        algorithms = [
            rule["ApplyServerSideEncryptionByDefault"]["SSEAlgorithm"] for rule in rules
        ]
        assert algorithms == ["AES256"], rules
        versioning = self._s3.get_bucket_versioning(Bucket=self._bucket)
        assert "Status" not in versioning, versioning
        replication = self._code(self._s3.get_bucket_replication, Bucket=self._bucket)
        assert replication == "ReplicationConfigurationNotFoundError", replication
        LOG.info("The bucket has no public access, SSE-S3, no versioning, no replica")

    def leave_an_image_and_a_lock(self) -> List[str]:
        """
        Write an image and a lock that stay, as a host that was ended would leave them: a destroy must take the bucket
        with both in it.

        :return: The two keys.
        :raises AssertionError: If S3 refuses one.
        """
        keys = [
            f"{self.IMAGES_PREFIX}left-by-the-test-{self._run}",
            f"{self.LOCKS_PREFIX}left-by-the-test-{self._run}",
        ]
        for key in keys:
            answer = self._put(key, IfNoneMatch="*")
            assert answer == self.OK, f"Writing {key}: {answer}"
        listed = self._keys
        assert set(keys) <= set(listed), listed
        LOG.info("The bucket holds %s", listed)
        return keys

    # --- Private properties ---

    @property
    def _keys(self) -> List[str]:
        """
        :return: The keys of all the bucket's objects. S3 lists them in pages.
        """
        pages = self._s3.get_paginator("list_objects_v2").paginate(Bucket=self._bucket)
        return [item["Key"] for page in pages for item in page.get("Contents", [])]

    # --- Private methods ---

    def _abort(self, key: str, upload_id: str) -> str:
        """
        Abort a multipart upload that wasn't completed. A failure to is returned, not raised: the caller has an
        earlier error to report, which this one must not replace.

        :param key: The upload's object.
        :param upload_id: The upload.
        :return: Nothing, or that the upload is still open and why, to add to the caller's error.
        """
        try:
            self._s3.abort_multipart_upload(
                Bucket=self._bucket, Key=key, UploadId=upload_id
            )
        except ClientError as error:
            # S3 completed the upload although its answer to that got lost: none is open.
            if error.response["Error"]["Code"] != "NoSuchUpload":
                return f", and its upload is still open: {error}"
        except BotoCoreError as error:
            return f", and its upload is still open: {error}"
        return ""

    @staticmethod
    def _code(call: Callable, **arguments: object) -> str:
        """
        :param call: A method of the S3 client.
        :param arguments: Its arguments.
        :return: ``OK``, or the code of S3's error.
        """
        try:
            call(**arguments)
        except ClientError as error:
            return error.response["Error"]["Code"]
        return SlotImageBucket.OK

    def _delete_objects(self, key: str) -> str:
        """
        :param key: An object to delete with ``DeleteObjects``, which answers 200 and names each key it didn't delete.
        :return: ``OK``, or the code of S3's error for the key.
        """
        errors = self._s3.delete_objects(
            Bucket=self._bucket, Delete={"Objects": [{"Key": key}]}
        ).get("Errors", [])
        return errors[0]["Code"] if errors else self.OK

    def _etag(self, key: str) -> str:
        """
        :param key: An object.
        :return: Its ETag, as a conditional request takes it.
        """
        return self._s3.head_object(Bucket=self._bucket, Key=key)["ETag"]

    def _first_etag(self, key: str) -> str:
        """
        :param key: An object.
        :return: The ETag it had when this was first asked for it: a stale one, once the object is written again.
        """
        if key not in self._first_etags:
            self._first_etags[key] = self._etag(key)
        return self._first_etags[key]

    def _multipart(self, key: str, **condition: str) -> str:
        """
        Upload an object in one part, as a host uploads an image: the parts carry no condition, the completion may.
        An upload that has started and isn't completed is aborted, whatever went wrong.

        :param key: The object.
        :param condition: The completion's condition, e.g. ``IfNoneMatch="*"``.
        :return: ``OK``, or the code of S3's error for a step: the parts must pass, whatever the condition. It also
            says so when the upload could not be aborted.
        :raises ClientError: If S3 refuses to start the upload.
        """
        upload_id = self._s3.create_multipart_upload(Bucket=self._bucket, Key=key)[
            "UploadId"
        ]
        where = " before the completion"
        try:
            part = self._s3.upload_part(
                Bucket=self._bucket,
                Key=key,
                UploadId=upload_id,
                PartNumber=1,
                Body=self.PART,
            )
            where = ""
            self._s3.complete_multipart_upload(
                Bucket=self._bucket,
                Key=key,
                UploadId=upload_id,
                MultipartUpload={"Parts": [{"PartNumber": 1, "ETag": part["ETag"]}]},
                **condition,
            )
        except ClientError as error:
            code = error.response["Error"]["Code"]
            return f"{code}{where}{self._abort(key, upload_id)}"
        except BaseException as error:
            # No answer from S3, or the test was stopped.
            still_open = self._abort(key, upload_id)
            if still_open:
                error.add_note(f"{key}{still_open}")
            raise
        return self.OK

    def _put(
        self, key: str, body: bytes = b"written by the test", **condition: str
    ) -> str:
        """
        :param key: The object to write.
        :param body: Its content.
        :param condition: The request's condition, e.g. ``IfNoneMatch="*"`` or ``IfMatch=<ETag>``.
        :return: ``OK``, or the code of S3's error.
        """
        return self._code(
            self._s3.put_object, Bucket=self._bucket, Key=key, Body=body, **condition
        )

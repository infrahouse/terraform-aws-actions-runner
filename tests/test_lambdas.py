"""
Unit tests of how the module's three Lambdas get a GitHub token, of what registration does
without one, and of how the registration Lambda delivers the registration token over SSM (SEC-46).

They need no AWS account and no GitHub: infrahouse-core's token source and signers are
replaced with mocks before a Lambda's ``main.py`` is imported, because the Lambda builds the
``kms`` source at import time. The registration tests run infrahouse-core's real
``RegistrationTokenSender`` against a fake instance whose identity document a test signer signs.
"""

import base64
import importlib.util
import json
import logging
import re
import shlex
import threading
from datetime import datetime, timedelta, timezone
from os import path as osp
from types import ModuleType, SimpleNamespace
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple
from unittest import mock

import boto3
import pytest
import requests
from botocore.awsrequest import AWSPreparedRequest, AWSResponse
from botocore.exceptions import ClientError, EndpointConnectionError
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.serialization import pkcs7
from cryptography.x509.oid import NameOID
from github import GithubException
from infrahouse_core.aws.ec2_instance import EC2Instance
from infrahouse_core.aws.exceptions import IHASGInstanceNotFound, IHSecretNotFound
from infrahouse_core.aws.instance_identity import InstanceIdentityCertificates
from infrahouse_core.registration_token_delivery import (
    IHAlreadyRegistered,
    IHTokenDeliveryFailed,
    IHTokenDeliveryRejected,
)

REPO_ROOT = osp.abspath(osp.join(osp.dirname(__file__), ".."))

GH_APP_ID = "5969194"
GITHUB_ORG_NAME = "infrahouse"
TOKEN_SECRET_ARN = (
    "arn:aws:secretsmanager:us-west-2:123456789012:secret:GITHUB_TOKEN-AbCdEf"
)
PEM_SECRET_ARN = (
    "arn:aws:secretsmanager:us-west-2:123456789012:secret:github-app-pem-AbCdEf"
)
KMS_KEY_ARN = (
    "arn:aws:kms:us-west-2:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab"
)
GITHUB_TOKEN = "ghs_not-a-real-installation-token"

# The permissions each Lambda's installation token gets: GitHub's "Self-hosted runners"
# organization permission. Listing and getting runners need read; a registration token and
# deleting a runner need write.
EXPECTED_PERMISSIONS = {
    # Lists runners and requests registration tokens.
    "runner_registration": {"organization_self_hosted_runners": "write"},
    # Lists runners and deletes them.
    "runner_deregistration": {"organization_self_hosted_runners": "write"},
    # Lists runners only.
    "record_metric": {"organization_self_hosted_runners": "read"},
}
LAMBDAS = sorted(EXPECTED_PERMISSIONS)

# The environment Terraform gives each Lambda, by GITHUB_SECRET_TYPE.
ENVIRONMENTS = {
    "token": {"GITHUB_SECRET_TYPE": "token", "GITHUB_SECRET": TOKEN_SECRET_ARN},
    "pem": {
        "GITHUB_SECRET_TYPE": "pem",
        "GITHUB_SECRET": PEM_SECRET_ARN,
        "GH_APP_ID": GH_APP_ID,
    },
    "kms": {
        "GITHUB_SECRET_TYPE": "kms",
        "GITHUB_APP_KMS_KEY_ARN": KMS_KEY_ARN,
        "GH_APP_ID": GH_APP_ID,
    },
}
CREDENTIAL_VARIABLES = {
    name for environment in ENVIRONMENTS.values() for name in environment
}


@pytest.fixture
def core_mocks() -> Iterator[SimpleNamespace]:
    """
    Replace infrahouse-core's token source, signers and ``get_secret`` with mocks.

    :return: The mocks: ``source``, ``kms_signer``, ``pem_signer`` and ``get_secret``.
    """
    with mock.patch(
        "infrahouse_core.github.GitHubAppTokenSource"
    ) as source, mock.patch(
        "infrahouse_core.github.KMSSigner"
    ) as kms_signer, mock.patch(
        "infrahouse_core.github.PEMSecretSigner"
    ) as pem_signer, mock.patch(
        "infrahouse_core.aws.get_secret", return_value=GITHUB_TOKEN
    ) as get_secret:
        source.return_value.installation_token.return_value = GITHUB_TOKEN
        yield SimpleNamespace(
            source=source,
            kms_signer=kms_signer,
            pem_signer=pem_signer,
            get_secret=get_secret,
        )


def _load_lambda(
    lambda_name: str, environment: Dict[str, str], monkeypatch
) -> ModuleType:
    """
    Import a Lambda's ``main.py`` as a new module, with the given environment.

    Each call imports the file again, so module-scope state doesn't leak between tests.

    :param lambda_name: The sub-module the Lambda belongs to, e.g. ``record_metric``.
    :param environment: The GitHub credential variables Terraform would set.
    :param monkeypatch: pytest's monkeypatch fixture, to set the environment.
    :return: The imported module.
    """
    for name in CREDENTIAL_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    # boto3 clients need a region but no credentials or network to be created.
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")
    for name, value in environment.items():
        monkeypatch.setenv(name, value)

    path = osp.join(REPO_ROOT, "modules", lambda_name, "lambda", "main.py")
    spec = importlib.util.spec_from_file_location(f"{lambda_name}_lambda_main", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("lambda_name", LAMBDAS)
@pytest.mark.parametrize(
    "secret_type, signer_name, credential_arn",
    [("kms", "kms_signer", KMS_KEY_ARN), ("pem", "pem_signer", PEM_SECRET_ARN)],
    ids=["kms", "pem"],
)
def test_app_token_is_down_scoped(
    lambda_name, secret_type, signer_name, credential_arn, core_mocks, monkeypatch
):
    """A GitHub App Lambda signs with its mode's signer and asks for only the permissions it needs."""
    module = _load_lambda(lambda_name, ENVIRONMENTS[secret_type], monkeypatch)

    assert module._get_github_token(GITHUB_ORG_NAME) == GITHUB_TOKEN

    signer = getattr(core_mocks, signer_name)
    other_signer = (
        core_mocks.pem_signer if secret_type == "kms" else core_mocks.kms_signer
    )
    signer.assert_called_once_with(credential_arn, session=module._session)
    other_signer.assert_not_called()
    core_mocks.source.assert_called_once_with(int(GH_APP_ID), signer.return_value)
    core_mocks.source.return_value.installation_token.assert_called_once_with(
        GITHUB_ORG_NAME, permissions=EXPECTED_PERMISSIONS[lambda_name]
    )
    core_mocks.get_secret.assert_not_called()


@pytest.mark.parametrize("lambda_name", LAMBDAS)
def test_kms_token_source_is_built_once(lambda_name, core_mocks, monkeypatch):
    """A warm kms Lambda reuses the token source and signer it built at import, and so the KMS client."""
    module = _load_lambda(lambda_name, ENVIRONMENTS["kms"], monkeypatch)
    assert core_mocks.kms_signer.call_count == 1

    module._get_github_token(GITHUB_ORG_NAME)
    module._get_github_token(GITHUB_ORG_NAME)

    assert core_mocks.source.call_count == 1
    assert core_mocks.kms_signer.call_count == 1
    assert core_mocks.source.return_value.installation_token.call_count == 2


@pytest.mark.parametrize("lambda_name", LAMBDAS)
def test_pem_signer_is_built_per_token(lambda_name, core_mocks, monkeypatch):
    """
    A pem Lambda builds a signer for each token, so an updated PEM secret takes effect on the
    next token: a signer keeps the PEM it read.
    """
    module = _load_lambda(lambda_name, ENVIRONMENTS["pem"], monkeypatch)
    core_mocks.pem_signer.assert_not_called()

    module._get_github_token(GITHUB_ORG_NAME)
    module._get_github_token(GITHUB_ORG_NAME)

    assert (
        core_mocks.pem_signer.call_args_list
        == [mock.call(PEM_SECRET_ARN, session=module._session)] * 2
    )
    assert core_mocks.source.call_count == 2
    assert core_mocks.source.return_value.installation_token.call_count == 2
    core_mocks.kms_signer.assert_not_called()


@pytest.mark.parametrize("lambda_name", LAMBDAS)
def test_token_mode_reads_the_secret(lambda_name, core_mocks, monkeypatch):
    """With a classic token, the Lambda reads the secret as before and builds no App source."""
    module = _load_lambda(lambda_name, ENVIRONMENTS["token"], monkeypatch)

    assert module._get_github_token(GITHUB_ORG_NAME) == GITHUB_TOKEN
    core_mocks.get_secret.assert_called_once_with(
        module._secretsmanager, TOKEN_SECRET_ARN
    )
    core_mocks.source.assert_not_called()
    core_mocks.kms_signer.assert_not_called()
    core_mocks.pem_signer.assert_not_called()


@pytest.mark.parametrize("lambda_name", LAMBDAS)
def test_unknown_secret_type_fails_at_import(lambda_name, core_mocks, monkeypatch):
    """A credential type the Lambda doesn't know stops it at start instead of being taken for a PEM."""
    with pytest.raises(ValueError, match="GITHUB_SECRET_TYPE"):
        _load_lambda(lambda_name, {"GITHUB_SECRET_TYPE": "jwt"}, monkeypatch)
    core_mocks.source.assert_not_called()


@pytest.mark.parametrize("lambda_name", LAMBDAS)
@pytest.mark.parametrize("secret_type", ["token", "pem", "kms"])
def test_token_is_not_logged(lambda_name, secret_type, core_mocks, monkeypatch, caplog):
    """Getting a token logs nothing that contains it, at any level."""
    module = _load_lambda(lambda_name, ENVIRONMENTS[secret_type], monkeypatch)

    with caplog.at_level(logging.DEBUG):
        module._get_github_token(GITHUB_ORG_NAME)

    assert GITHUB_TOKEN not in caplog.text


@pytest.mark.parametrize(
    "delivery_outcome",
    [None, (1, "", "flock: timeout"), TimeoutError("timed out after 60 seconds")],
    ids=["delivered", "delivery-fails", "delivery-times-out"],
)
def test_registration_token_is_not_logged(registration, delivery_outcome, caplog):
    """
    A delivery, whether it succeeds or fails, logs neither the GitHub token, nor the registration token, nor the
    ciphertext, at any level, and no exception message carries them.
    """
    registration.instance.delivery_outcome = delivery_outcome

    with caplog.at_level(logging.DEBUG):
        try:
            registration.run()
            raised = ""
        except (IHTokenDeliveryFailed, TimeoutError) as err:
            raised = repr(err) + str(err.__context__)

    ciphertext = registration.instance.ciphertext_b64
    assert ciphertext, "The Lambda sent no ciphertext to check the logs for."
    for secret in (GITHUB_TOKEN, REGISTRATION_TOKEN, ciphertext):
        assert secret not in caplog.text
        assert secret not in raised
    # Nor any line of the ciphertext as a base64 tool would wrap it.
    for line in re.findall(".{1,64}", ciphertext):
        assert line not in caplog.text


INSTANCE_ID = "i-0123456789abcdef0"
ASG_NAME = "actions-runner-asg"
# The lifecycle action's token, as its event carries it, and the token of a newer action of the same instance on the
# same hook: what a warm-pool instance gets when it leaves the pool.
LIFECYCLE_ACTION_TOKEN = "3f1c2b4a-5d6e-4f70-8a9b-0c1d2e3f4a5b"
NEWER_LIFECYCLE_ACTION_TOKEN = "9e8d7c6b-5a4f-4e3d-2c1b-0a9f8e7d6c5b"
# When the hook fired: the lifecycle event's time.
EVENT_TIME = datetime(2026, 12, 3, 21, 0, 0, tzinfo=timezone.utc)


def _lifecycle_event(hook_name: str) -> dict:
    """
    Return the EventBridge event of a launch lifecycle action, as the registration Lambda gets it.

    :param hook_name: The lifecycle hook's name: ``registration`` or ``bootstrap``.
    :return: The event.
    """
    return {
        "time": EVENT_TIME.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "detail": {
            "LifecycleActionToken": LIFECYCLE_ACTION_TOKEN,
            "AutoScalingGroupName": ASG_NAME,
            "LifecycleHookName": hook_name,
            "EC2InstanceId": INSTANCE_ID,
        },
    }


def _mock_asg(module: ModuleType, monkeypatch) -> mock.MagicMock:
    """
    Replace the registration Lambda's ``ASGInstance``, ``ASG`` and hook handlers with mocks.

    The registration hook takes the group's name from the event: the instance's ``asg_name``, an EC2 call
    that can fail, fails the test if it's read.

    :param module: The imported registration Lambda.
    :param monkeypatch: pytest's monkeypatch fixture.
    :return: The ``ASG`` class mock; its ``return_value`` is the ASG.
    """
    asg_instance = mock.MagicMock(instance_id=INSTANCE_ID)
    type(asg_instance).asg_name = mock.PropertyMock(
        side_effect=AssertionError(
            "The registration hook read the group's name from EC2."
        )
    )
    monkeypatch.setattr(
        module, "ASGInstance", mock.MagicMock(return_value=asg_instance)
    )
    asg_class = mock.MagicMock()
    monkeypatch.setattr(module, "ASG", asg_class)
    monkeypatch.setattr(module, "RegistrationHook", mock.MagicMock())
    monkeypatch.setattr(module, "_handle_bootstrap_hook", mock.MagicMock())
    return asg_class


# What a pool's first token can fail with, by credential type.
TOKEN_FAILURES = [
    (
        "kms",
        ClientError(
            {
                "Error": {
                    "Code": "AccessDeniedException",
                    "Message": "The key policy doesn't allow kms:Sign.",
                }
            },
            "Sign",
        ),
    ),
    (
        "kms",
        EndpointConnectionError(endpoint_url="https://kms.us-west-2.amazonaws.com/"),
    ),
    ("kms", GithubException(401, {"message": "A JSON web token could not be decoded"})),
    ("kms", requests.HTTPError("401 Client Error: Unauthorized for url")),
    ("kms", RuntimeError("The GitHub App has no installation in infrahouse")),
    ("pem", IHSecretNotFound(f"Secret not found: {PEM_SECRET_ARN}")),
    (
        "pem",
        GithubException(
            422,
            {
                "message": "The permissions requested are not granted to this installation."
            },
        ),
    ),
    (
        "token",
        ClientError(
            {
                "Error": {
                    "Code": "ResourceNotFoundException",
                    "Message": "No such secret.",
                }
            },
            "GetSecretValue",
        ),
    ),
]
TOKEN_FAILURE_IDS = [
    "kms-sign-denied",
    "kms-unreachable",
    "github-401",
    "installation-lookup-http-error",
    "no-installation",
    "pem-secret-missing",
    "github-422",
    "token-secret-missing",
]


@pytest.mark.parametrize("secret_type, error", TOKEN_FAILURES, ids=TOKEN_FAILURE_IDS)
def test_registration_abandons_without_token(
    secret_type, error, core_mocks, monkeypatch
):
    """
    When the registration hook can't get a token, its lifecycle action is completed with
    ABANDON at once, and the error propagates, so the invocation fails and the alarm fires.
    """
    module = _load_lambda("runner_registration", ENVIRONMENTS[secret_type], monkeypatch)
    monkeypatch.setenv("GITHUB_ORG_NAME", GITHUB_ORG_NAME)
    asg_class = _mock_asg(module, monkeypatch)
    core_mocks.source.return_value.installation_token.side_effect = error
    core_mocks.get_secret.side_effect = error

    with pytest.raises(type(error)) as raised:
        module.lambda_handler(_lifecycle_event("registration"), FakeContext())

    assert raised.value is error
    asg_class.assert_called_once_with(
        asg_name=ASG_NAME,
        session=module._session,
        client_config=module.LIFECYCLE_CLIENT_CONFIG,
    )
    asg_class.return_value.complete_lifecycle_action.assert_called_once_with(
        hook_name="registration",
        result="ABANDON",
        instance_id=INSTANCE_ID,
        lifecycle_action_token=LIFECYCLE_ACTION_TOKEN,
    )
    module.RegistrationHook.assert_not_called()


def test_bootstrap_leaves_its_action_without_token(core_mocks, monkeypatch):
    """
    The bootstrap hook's action is Puppet's to complete: when the Lambda can't get a token,
    the error propagates, and the Lambda completes no action.
    """
    module = _load_lambda("runner_registration", ENVIRONMENTS["kms"], monkeypatch)
    monkeypatch.setenv("GITHUB_ORG_NAME", GITHUB_ORG_NAME)
    asg_class = _mock_asg(module, monkeypatch)
    error = ClientError(
        {"Error": {"Code": "AccessDeniedException", "Message": "Denied."}}, "Sign"
    )
    core_mocks.source.return_value.installation_token.side_effect = error

    with pytest.raises(ClientError):
        module.lambda_handler(_lifecycle_event("bootstrap"), None)

    asg_class.assert_not_called()
    module._handle_bootstrap_hook.assert_not_called()


# --- The registration token delivery (SEC-46, slice 3) ---------------------------------------

ACCOUNT_ID = "123456789012"
REGION = "us-west-2"
FUNCTION_ARN = f"arn:aws:lambda:{REGION}:{ACCOUNT_ID}:function:{ASG_NAME}_registration"
REGISTRATION_TOKEN_SECRET_PREFIX = "GH-reg-token-AbCdEf"
# What GitHub's registration-token endpoint returns, as the Lambda mints it.
REGISTRATION_TOKEN = "AABBCCDDEEFFGGHHIIJJKKLLMMNNO"
# The protocol's two commands, told apart by what only each of them runs.
KEY_REQUEST_MARK = "openssl genpkey"
DELIVERY_MARK = "base64 -d"
CIPHERTEXT_IN_COMMAND = re.compile(r"printf '%s' '?(?P<b64>[A-Za-z0-9+/]+={0,2})'?")
# The exit code of either command when the instance has the marker (infrahouse-core's protocol).
EXIT_REGISTERED = 3
# How a command may hand its script to bash, as sh words. The SSM agent runs every command with sh, which is dash on
# Ubuntu, and the protocol's scripts are bash (set -o pipefail, [[ ]]): infrahouse-core 1.5.0 sent them as they are,
# and dash failed on the first line (infrahouse/infrahouse-core#164).
BASH_HANDOFFS = (["exec", "/bin/bash", "-c"], ["/bin/bash", "-c"])


def bash_script(command: str) -> str:
    """
    The script a command hands to bash, with the command read as dash reads it.

    :param command: The command the Lambda sends over SSM.
    :return: The script.
    :raise AssertionError: if the command isn't a single sh command that hands its script to bash.
    """
    words = shlex.split(command)
    if words[:-1] not in BASH_HANDOFFS:
        raise AssertionError(
            f"The SSM agent's sh (dash on Ubuntu) can't run this command, which doesn't hand its script to bash: "
            f"{command[:40]!r}"
        )
    return words[-1]


class IdentitySigner:
    """
    A key and its self-signed certificate, standing in for AWS's instance identity key for a region.

    :param common_name: The certificate's subject.
    """

    def __init__(self, common_name: str = "Test instance identity signer"):
        self._key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
        start = datetime.now(timezone.utc) - timedelta(days=1)
        self._certificate = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(self._key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(start)
            .not_valid_after(start + timedelta(days=30))
            .sign(self._key, hashes.SHA256())
        )

    @property
    def certificates(self) -> InstanceIdentityCertificates:
        """
        :return: A certificate bundle with this signer's certificate for ``REGION`` only.
        """
        pem = self._certificate.public_bytes(serialization.Encoding.PEM).decode()
        return InstanceIdentityCertificates({REGION: pem})

    def sign(self, document: bytes) -> bytes:
        """
        Sign a document as AWS signs an identity document: a PKCS#7 SignedData with the document in it.

        :param document: The document.
        :return: The signature's DER.
        """
        return (
            pkcs7.PKCS7SignatureBuilder()
            .set_data(document)
            .add_signer(self._certificate, self._key, hashes.SHA256())
            .sign(serialization.Encoding.DER, [pkcs7.PKCS7Options.Binary])
        )

    @staticmethod
    def document(
        instance_id: str = INSTANCE_ID,
        account_id: str = ACCOUNT_ID,
        region: str = REGION,
    ) -> bytes:
        """
        :return: An instance identity document laid out as IMDS returns it.
        """
        return json.dumps(
            {
                "accountId": account_id,
                "availabilityZone": f"{region}a",
                "imageId": "ami-0123456789abcdef0",
                "instanceId": instance_id,
                "instanceType": "t3a.small",
                "pendingTime": "2026-11-29T00:00:00Z",
                "privateIp": "10.1.2.3",
                "region": region,
                "version": "2017-09-30",
            },
            indent=2,
        ).encode()


class Hang:
    """
    Make one call of the registration Lambda's never return, until the test releases it or ends.

    The fakes call ``check()`` at the start of each call they take, and a completion also after Auto Scaling has
    completed the action, before it answers. The ``number``-th call of the kind ``set()`` names blocks until
    ``release`` is set, which the ``registration`` fixture does when the test ends.
    """

    def __init__(self):
        self.release = threading.Event()
        self._call: Optional[str] = None
        self._number = 0
        self._counts: Dict[str, int] = {}

    def set(self, call: str, number: int = 1) -> None:
        """
        :param call: The kind of call: ``github_token``, ``find_runner``, ``mint``, ``heartbeat``,
            ``lifecycle_state`` or ``complete``; or ``complete_answer``, the answer to a completion that Auto
            Scaling has made.
        :param number: Which call of that kind hangs, from 1.
        """
        self._call = call
        self._number = number

    def check(self, call: str) -> None:
        """
        Count a call, and block if it's the one that hangs.

        :param call: The kind of call.
        """
        self._counts[call] = self._counts.get(call, 0) + 1
        if call == self._call and self._counts[call] == self._number:
            self.release.wait()


class FakeRunnerInstance:
    """
    A new runner instance as the registration Lambda sees it: its Auto Scaling state, and the instance's side of the
    protocol's two SSM commands.

    A command must be one the SSM agent's ``sh`` can run: a single command that hands its script to bash. The key
    request answers with a key the instance makes and an identity document the signer signs. The delivery takes the
    ciphertext out of the script and decrypts it with that key, as the instance's receiver would. Every step goes to
    ``events``, in order.

    :param events: Where to record what happens.
    :param signer: Who signs the identity document.
    :param lifecycle_state: The Auto Scaling lifecycle state, or an exception reading it raises.
    """

    def __init__(
        self,
        events: List[tuple],
        signer: IdentitySigner,
        lifecycle_state: str = "Pending:Wait",
        hang: Optional[Hang] = None,
    ):
        self.instance_id = INSTANCE_ID
        self.state = lifecycle_state
        self.document = signer.document()
        # What the key request and the delivery return instead of doing their work: an exception to raise, or
        # (exit code, stdout, stderr).
        self.key_request_outcome = None
        self.delivery_outcome = None
        # When set, every command takes as long as its timeouts allow: the SSM agent answers at the last moment.
        # Reading the lifecycle state takes call_seconds on it, and a command overrun seconds more.
        self.clock: Optional[FakeContext] = None
        self.call_seconds = 0
        self.overrun = 0
        # When the delivery ended, on the clock.
        self.delivered_at: Optional[int] = None
        self.ciphertext_b64: Optional[str] = None
        self.decrypted_token: Optional[str] = None
        self._events = events
        self._signer = signer
        self._hang = hang or Hang()
        self._key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    @property
    def asg_name(self) -> str:
        """
        :raise AssertionError: always. ``ASGInstance.asg_name`` reads the instance's tags from EC2, a call that can
            fail before the action is abandoned: the Lambda takes the group's name from the event.
        """
        raise AssertionError("The registration hook read the group's name from EC2.")

    @property
    def lifecycle_state(self) -> str:
        """
        :return: The Auto Scaling lifecycle state, as ``ASGInstance.lifecycle_state`` reads it.
        """
        self._hang.check("lifecycle_state")
        self._events.append(("lifecycle_state", self.state))
        if self.clock:
            self.clock.spend(self.call_seconds)
        return self._outcome(self.state)

    def execute_command(
        self, command: str, send_timeout: int = 600, execution_timeout: int = 60
    ) -> Tuple[int, str, str]:
        """
        Run one of the protocol's commands, as ``EC2Instance.execute_command()`` does over SSM.

        :param command: The command.
        :param send_timeout: How long to try to send it.
        :param execution_timeout: How long to wait for it.
        :return: The exit code, the standard output and the standard error.
        """
        script = bash_script(command)
        if self.clock:
            self.clock.spend(send_timeout + execution_timeout + self.overrun)
        if KEY_REQUEST_MARK in script:
            self._events.append(("key_request", send_timeout))
            return self._outcome(self.key_request_outcome) or self._key_reply()
        if DELIVERY_MARK in script:
            self._events.append(("deliver", send_timeout))
            if self.clock:
                self.delivered_at = self.clock.elapsed
            self.ciphertext_b64 = CIPHERTEXT_IN_COMMAND.search(script).group("b64")
            outcome = self._outcome(self.delivery_outcome)
            if outcome:
                return outcome
            self.decrypted_token = self._key.decrypt(
                base64.b64decode(self.ciphertext_b64),
                padding.OAEP(
                    mgf=padding.MGF1(algorithm=hashes.SHA256()),
                    algorithm=hashes.SHA256(),
                    label=None,
                ),
            ).decode()
            return 0, "", ""
        raise AssertionError("The Lambda sent a command that isn't the protocol's.")

    def _key_reply(self) -> Tuple[int, str, str]:
        """
        :return: The key request's reply: the public key, the document and its signature, base64.
        """
        public_key = self._key.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        fields = {
            "key": public_key,
            "document": self.document,
            "rsa2048": self._signer.sign(self.document),
        }
        reply = "".join(
            f"{name}={base64.b64encode(value).decode()}\n"
            for name, value in fields.items()
        )
        return 0, reply, ""

    @staticmethod
    def _outcome(outcome):
        """
        :return: The planned outcome, or ``None`` to run the command; raises it if it's an exception.
        """
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class FakeGitHubActions:
    """
    The organization's runners as the registration Lambda sees them, recording every call to ``events``.

    :param events: Where to record what happens.
    :param listed: What each ``find_runner_by_label()`` call answers, in order: True when GitHub lists the runner,
        or an exception to raise. The last answer repeats.
    :param hang: Which call never returns, if any.
    """

    def __init__(
        self, events: List[tuple], listed: List = None, hang: Optional[Hang] = None
    ):
        self.mint_error: Optional[BaseException] = None
        # What the mint returns: the token, or a malformed "token" from a malformed response.
        self.minted: Any = REGISTRATION_TOKEN
        # When set, every call takes call_seconds on it.
        self.clock: Optional[FakeContext] = None
        self.call_seconds = 10
        self._events = events
        self._listed = list(listed or [False])
        self._hang = hang or Hang()

    @property
    def registration_token(self) -> str:
        """
        :return: A new registration token, as ``GitHubActions.registration_token`` mints it.
        """
        self._hang.check("mint")
        self._events.append(("mint",))
        if self.clock:
            self.clock.spend(self.call_seconds)
        if self.mint_error:
            raise self.mint_error
        return self.minted

    def ensure_registration_token(
        self, registration_token_secret: str, present: bool = True
    ) -> None:
        """
        Record a call of ``GitHubActions.ensure_registration_token()``.
        """
        self._events.append(("ensure_secret", registration_token_secret, present))

    def find_runner_by_label(self, label: str) -> Optional[SimpleNamespace]:
        """
        :return: A runner when GitHub lists it, else ``None``.
        """
        self._hang.check("find_runner")
        self._events.append(("find_runner", label))
        if self.clock:
            self.clock.spend(self.call_seconds)
        answer = self._listed.pop(0) if len(self._listed) > 1 else self._listed[0]
        if isinstance(answer, BaseException):
            raise answer
        return SimpleNamespace(name=f"runner-{INSTANCE_ID}") if answer else None


class FakeLifecycleAction:
    """
    The instance's pending action on the registration hook, as Auto Scaling keeps it, behind the ``ASG`` mock.

    A heartbeat or a completion with the action's token is for that action; one with any other token, or none, is
    refused. Once a completion is accepted, the action is over, and every later call is refused: Auto Scaling completes
    an action once. A refusal is the ``ValidationError`` Auto Scaling answers with (infrahouse-core#185's live check).
    Every attempt goes to ``events`` before it is accepted or refused.

    :param events: Where to record what happens.
    :param hang: Which call never returns, if any.
    """

    def __init__(self, events: List[tuple], hang: Hang):
        # The token of the action the instance has pending: the event's, unless a test makes it a newer one's.
        self.token = LIFECYCLE_ACTION_TOKEN
        # The result the action was completed with, once it is over.
        self.result: Optional[str] = None
        # The calls Auto Scaling refused, in order: ("heartbeat",) or ("complete", result); and the errors it refused
        # them with.
        self.refused: List[tuple] = []
        self.refusals: List[ClientError] = []
        # Results Auto Scaling rejects without completing the action, by result: an error code, e.g. throttling.
        self.rejections: Dict[str, str] = {}
        self._events = events
        self._hang = hang

    def record_heartbeat(self, **kwargs) -> None:
        """
        ``ASG.record_lifecycle_action_heartbeat()``.
        """
        self._hang.check("heartbeat")
        self._events.append(("heartbeat", kwargs["hook_name"], kwargs["instance_id"]))
        self._ensure_pending(
            ("heartbeat",),
            kwargs.get("lifecycle_action_token"),
            "RecordLifecycleActionHeartbeat",
        )

    def complete(self, **kwargs) -> None:
        """
        ``ASG.complete_lifecycle_action()``. With ``complete_answer`` hung, the action is complete before the call hangs:
        the caller doesn't know.
        """
        result = kwargs["result"]
        self._hang.check("complete")
        self._events.append(
            ("complete", result, kwargs["hook_name"], kwargs["instance_id"])
        )
        if result in self.rejections:
            raise ClientError(
                {"Error": {"Code": self.rejections[result], "Message": "No."}},
                "CompleteLifecycleAction",
            )
        self._ensure_pending(
            ("complete", result),
            kwargs.get("lifecycle_action_token"),
            "CompleteLifecycleAction",
        )
        self.result = result
        self._hang.check("complete_answer")

    def _ensure_pending(
        self, call: tuple, token: Optional[str], operation: str
    ) -> None:
        """
        :raise ClientError: When the call's token isn't the pending action's, or the action is over.
        """
        if token == self.token and self.result is None:
            return
        self.refused.append(call)
        self.refusals.append(
            ClientError(
                {
                    "Error": {
                        "Code": "ValidationError",
                        "Message": f"No active Lifecycle Action found with token {token}",
                    }
                },
                operation,
            )
        )
        raise self.refusals[-1]


class FakeContext:
    """
    The Lambda context: the function's ARN and the time left, on a clock that only ``spend()`` moves.

    :param remaining_seconds: The time left in the invocation at its start.
    :param function_arn: The function's ARN.
    """

    def __init__(self, remaining_seconds: int = 880, function_arn: str = FUNCTION_ARN):
        self.invoked_function_arn = function_arn
        self.elapsed = 0
        # The Lambda's own work before each call, which no call's limit counts.
        self.work_seconds = 0
        self._remaining_seconds = remaining_seconds

    @property
    def remaining_seconds(self) -> int:
        """
        :return: The time left, in seconds.
        """
        return self._remaining_seconds - self.elapsed

    def get_remaining_time_in_millis(self) -> int:
        """
        :return: The time left, in milliseconds.
        """
        return self.remaining_seconds * 1000

    def spend(self, seconds: float) -> None:
        """
        Move the clock on, by a call and the Lambda's own work before it.

        :param seconds: How long the call took.
        """
        self.elapsed += self.work_seconds + seconds


class SSMStub:
    """
    The SSM service at botocore's ``before-send`` event: after botocore serialized the request, logged it and signed
    it, and before any network I/O. It answers ``SendCommand`` and ``GetCommandInvocation`` with what a
    ``FakeRunnerInstance`` makes of each command, and keeps the request bodies.

    :param instance: The instance that runs the commands.
    """

    def __init__(self, instance: "FakeRunnerInstance"):
        self.request_bodies: List[bytes] = []
        self._instance = instance
        self._result: Optional[Tuple[int, str, str]] = None

    def __call__(self, request: AWSPreparedRequest, **kwargs) -> AWSResponse:
        """
        :param request: The serialized, signed request.
        :return: SSM's response, which botocore then parses and logs.
        """
        target = request.headers["X-Amz-Target"]
        operation = (target.decode() if isinstance(target, bytes) else target).split(
            "."
        )[-1]
        self.request_bodies.append(request.body)
        body = json.loads(request.body)
        if operation == "SendCommand":
            self._result = self._instance.execute_command(
                body["Parameters"]["commands"][0]
            )
            reply = {
                "Command": {
                    "CommandId": "0b8c6e4e-1d2a-4f5e-9c3b-7a6d5e4f3c2b",
                    "DocumentName": body["DocumentName"],
                    "InstanceIds": body["InstanceIds"],
                    "Parameters": body["Parameters"],
                    "Status": "Pending",
                }
            }
        elif operation == "GetCommandInvocation":
            exit_code, stdout, stderr = self._result
            reply = {
                "CommandId": body["CommandId"],
                "InstanceId": body["InstanceId"],
                "Status": "Success" if exit_code == 0 else "Failed",
                "ResponseCode": exit_code,
                "StandardOutputContent": stdout,
                "StandardErrorContent": stderr,
            }
        else:
            raise AssertionError(f"The Lambda called SSM's {operation}.")
        return AWSResponse(
            request.url,
            200,
            {"Content-Type": "application/x-amz-json-1.1"},
            SimpleNamespace(stream=lambda **_: iter([json.dumps(reply).encode()])),
        )


class SDKRunnerInstance(EC2Instance):
    """
    A runner instance whose SSM commands go through infrahouse-core's real ``EC2Instance.execute_command()`` and
    botocore, to an ``SSMStub``. Its lifecycle state is the fake instance's.

    :param fake: The fake instance behind the stub.
    :param session: A session whose SSM calls the stub answers.
    """

    def __init__(self, fake: "FakeRunnerInstance", session: boto3.Session):
        super().__init__(instance_id=INSTANCE_ID, session=session)
        self._fake = fake

    @property
    def lifecycle_state(self) -> str:
        """
        :return: The fake instance's lifecycle state.
        """
        return self._fake.lifecycle_state


@pytest.fixture(scope="module")
def identity_signer() -> IdentitySigner:
    """
    :return: The test's stand-in for AWS's identity key in ``REGION``.
    """
    return IdentitySigner()


@pytest.fixture
def registration(core_mocks, identity_signer, monkeypatch) -> Iterator[SimpleNamespace]:
    """
    The registration Lambda, with a fake instance, a fake GitHub and a mock ASG in front of a fake lifecycle action,
    all recording to one list of events.

    :return: ``module``, ``events``, ``instance``, ``gha``, ``asg`` (the ASG mock), ``lifecycle`` (the action),
        ``hang`` (which call never returns), ``workers`` (the threads the Lambda ran calls in), ``core_mocks`` and
        ``run(context=None, event=None, event_age=0)``, which invokes the handler ``event_age`` seconds after the
        lifecycle event's time. The function's clock moves with the context's. When the test ends, a hung call
        returns.
    """
    module = _load_lambda("runner_registration", ENVIRONMENTS["kms"], monkeypatch)
    monkeypatch.setenv("GITHUB_ORG_NAME", GITHUB_ORG_NAME)
    monkeypatch.setenv(
        "REGISTRATION_TOKEN_SECRET_PREFIX", REGISTRATION_TOKEN_SECRET_PREFIX
    )
    events: List[tuple] = []
    hang = Hang()
    instance = FakeRunnerInstance(events, identity_signer, hang=hang)
    gha = FakeGitHubActions(events, hang=hang)
    lifecycle = FakeLifecycleAction(events, hang)
    workers: List[threading.Thread] = []

    class Worker(threading.Thread):
        """A thread of TimeLimitedCall's, kept so that a test can wait for it to end."""

        def start(self) -> None:
            workers.append(self)
            super().start()

    def new_asg_instance(**kwargs) -> FakeRunnerInstance:
        events.append(("ASGInstance", kwargs["instance_id"]))
        return instance

    def github_token(*args, **kwargs) -> str:
        hang.check("github_token")
        return GITHUB_TOKEN

    asg = mock.MagicMock()
    asg.record_lifecycle_action_heartbeat.side_effect = lifecycle.record_heartbeat
    asg.complete_lifecycle_action.side_effect = lifecycle.complete
    core_mocks.source.return_value.installation_token.side_effect = github_token
    monkeypatch.setattr(module, "ASGInstance", new_asg_instance)
    monkeypatch.setattr(module, "ASG", mock.MagicMock(return_value=asg))
    monkeypatch.setattr(module, "GitHubActions", mock.MagicMock(return_value=gha))
    monkeypatch.setattr(module, "_certificates", identity_signer.certificates)
    monkeypatch.setattr(module, "Thread", Worker)

    def run(
        context: Optional[FakeContext] = None,
        event: Optional[dict] = None,
        event_age: int = 0,
    ):
        context = context or FakeContext()
        monkeypatch.setattr(
            module,
            "_utcnow",
            lambda: EVENT_TIME + timedelta(seconds=event_age + context.elapsed),
        )
        return module.lambda_handler(event or _lifecycle_event("registration"), context)

    yield SimpleNamespace(
        module=module,
        events=events,
        instance=instance,
        gha=gha,
        asg=asg,
        lifecycle=lifecycle,
        hang=hang,
        workers=workers,
        core_mocks=core_mocks,
        run=run,
    )
    hang.release.set()


def _finish_late_calls(registration) -> None:
    """
    Let the hung call return, and wait until every call the Lambda stopped waiting for has ended: then what it did
    to the lifecycle action is done too.
    """
    registration.hang.release.set()
    for worker in registration.workers:
        worker.join(timeout=5)
        assert not worker.is_alive(), f"{worker.name} didn't end."


def _names(events: List[tuple]) -> List[str]:
    """
    :return: The events' names, in order.
    """
    return [event[0] for event in events]


def _completions(events: List[tuple]) -> List[str]:
    """
    :return: The results the lifecycle action was completed with, in order.
    """
    return [event[1] for event in events if event[0] == "complete"]


def test_registration_delivers_in_order(registration):
    """
    An instance GitHub doesn't list gets its token over SSM: a heartbeat, the key request, another heartbeat, the
    lifecycle state read again, GitHub checked again, the token minted, delivered and the action completed with
    CONTINUE, in that order.
    """
    registration.run()

    label = f"instance_id:{INSTANCE_ID}"
    assert registration.events == [
        ("ASGInstance", INSTANCE_ID),
        ("find_runner", label),
        ("heartbeat", "registration", INSTANCE_ID),
        ("key_request", 180),
        ("heartbeat", "registration", INSTANCE_ID),
        # A new ASGInstance, so the state isn't the cached one from before the key request.
        ("ASGInstance", INSTANCE_ID),
        ("lifecycle_state", "Pending:Wait"),
        ("find_runner", label),
        ("mint",),
        ("deliver", 60),
        ("complete", "CONTINUE", "registration", INSTANCE_ID),
    ]
    # The instance decrypts what it got to the token GitHub minted.
    assert registration.instance.decrypted_token == REGISTRATION_TOKEN


def test_registration_delivers_into_the_warm_pool(registration):
    """An instance launching into the warm pool registers before it hibernates, so it gets its token too."""
    registration.instance.state = "Warmed:Pending:Wait"

    registration.run()

    assert ("lifecycle_state", "Warmed:Pending:Wait") in registration.events
    assert registration.instance.decrypted_token == REGISTRATION_TOKEN
    assert _completions(registration.events) == ["CONTINUE"]


def test_registration_creates_no_secret(registration):
    """The token is delivered over SSM only: nothing creates a secret or touches Secrets Manager."""
    with mock.patch(
        "infrahouse_core.aws.secretsmanager.Secret"
    ) as secret, mock.patch.object(registration.module._session, "client") as client:
        registration.run()

    secret.assert_not_called()
    client.assert_not_called()
    assert "ensure_secret" not in _names(registration.events)


def test_listed_runner_gets_no_delivery(registration):
    """
    An instance GitHub lists, back from the warm pool, gets no SSM command: the action is completed with CONTINUE,
    then a secret an older module version left for it is removed.
    """
    registration.gha._listed = [True]

    registration.run()

    assert registration.events == [
        ("ASGInstance", INSTANCE_ID),
        ("find_runner", f"instance_id:{INSTANCE_ID}"),
        ("complete", "CONTINUE", "registration", INSTANCE_ID),
        (
            "ensure_secret",
            f"{REGISTRATION_TOKEN_SECRET_PREFIX}-{INSTANCE_ID}",
            False,
        ),
    ]
    assert registration.instance.ciphertext_b64 is None


def test_leftover_secret_failure_doesnt_hold_the_instance(registration):
    """
    A failed delete of a leftover secret raises, so the alarm fires, but only after the instance's action is
    completed with CONTINUE: the cleanup can't abandon a runner that is registered.
    """
    registration.gha._listed = [True]
    error = ClientError(
        {"Error": {"Code": "AccessDeniedException", "Message": "Denied."}},
        "DeleteSecret",
    )
    with mock.patch.object(
        registration.gha, "ensure_registration_token", side_effect=error
    ):
        with pytest.raises(ClientError):
            registration.run()

    assert _completions(registration.events) == ["CONTINUE"]


@pytest.mark.parametrize(
    "remaining_seconds, send_timeout",
    [(880, 180), (435, 180), (430, 175), (420, 165), (310, 55), (285, 30)],
    ids=[
        "default-timeout",
        "longest-wait",
        "documented-minimum",
        "below-it",
        "less",
        "the-least",
    ],
)
def test_key_request_send_timeout_comes_from_remaining_time(
    registration, remaining_seconds, send_timeout
):
    """The key request waits for the SSM agent min(180, remaining - 255) seconds."""
    registration.run(FakeContext(remaining_seconds=remaining_seconds))

    assert ("key_request", send_timeout) in registration.events
    assert _completions(registration.events) == ["CONTINUE"]


def test_too_little_time_left_abandons_at_once(registration):
    """
    With less than 30 seconds to wait for the SSM agent, the Lambda sends nothing, mints nothing, abandons the
    instance and raises.
    """
    with pytest.raises(TimeoutError, match="allowed_drain_time.* to 430 or more"):
        registration.run(FakeContext(remaining_seconds=284))

    names = _names(registration.events)
    assert "key_request" not in names
    assert "mint" not in names
    assert _completions(registration.events) == ["ABANDON"]


@pytest.mark.parametrize(
    "event_age, send_timeout",
    [(195, 180), (300, 75), (345, 30)],
    ids=["late", "later", "the-latest"],
)
def test_key_request_wait_leaves_the_instance_its_time(
    registration, event_age, send_timeout
):
    """
    The key request's wait for the SSM agent leaves 225 seconds of the instance's wait for the token, counted from the
    lifecycle event's time: min(180, remaining - 255, 600 - event age - 225).
    """
    registration.run(event_age=event_age)

    assert ("key_request", send_timeout) in registration.events
    assert _completions(registration.events) == ["CONTINUE"]


def test_too_late_event_abandons_at_once(registration):
    """
    An event too late for the delivery to land within the instance's wait, after a wait of 30 seconds for the SSM
    agent, abandons the action before the heartbeat: nothing is sent or minted.
    """
    with pytest.raises(TimeoutError, match="The event came too late"):
        registration.run(event_age=346)

    names = _names(registration.events)
    assert "heartbeat" not in names
    assert "key_request" not in names
    assert "mint" not in names
    assert _completions(registration.events) == ["ABANDON"]


@pytest.mark.parametrize(
    "event_time", ["2026-12-03T21:00:00", "Thu, 03 Dec 2026 21:00:00 GMT"]
)
def test_event_time_without_a_zone_abandons(registration, event_time):
    """A lifecycle event whose time isn't ISO 8601 with its zone abandons the action, as any other failure."""
    event = _lifecycle_event("registration")
    event["time"] = event_time

    with pytest.raises(ValueError):
        registration.run(event=event)

    assert "key_request" not in _names(registration.events)
    assert _completions(registration.events) == ["ABANDON"]


def _registration_hook_heartbeat_timeout() -> int:
    """
    :return: The registration hook's heartbeat timeout, as ``main.tf`` sets it.
    """
    with open(osp.join(REPO_ROOT, "main.tf"), encoding="utf-8") as main_tf:
        match = re.search(
            r"name\s*=\s*local\.registration_hookname\s*\n\s*heartbeat_timeout\s*=\s*(\d+)",
            main_tf.read(),
        )
    assert match, "main.tf sets no heartbeat_timeout on the registration hook."
    return int(match.group(1))


# The Lambda's own work before each call in the slow-call model: 250 ms, far more than the Lambda takes. Over the
# most calls after the key request's send, it comes to less than the budget's WORK_SECONDS, and to less than half of
# it on each side of the check before the mint.
LAMBDA_WORK_SECONDS = 0.25


def _time_every_call(
    registration, context: FakeContext, event_age: int
) -> SimpleNamespace:
    """
    Make every call of the registration Lambda as slow as it may be, on the context's clock: each SSM command takes
    as long as its timeouts allow (the SSM agent answers at the last moment), each call to Auto Scaling or GitHub
    takes CALL_SECONDS, the most the Lambda waits for one, and the Lambda works LAMBDA_WORK_SECONDS before each.

    :param event_age: How long before the invocation the hook fired.
    :return: ``resets``, when the hook's heartbeat timeout restarted: the hook firing, then each heartbeat's start;
        and ``completed``, when each completion of the action ended.
    """
    module = registration.module
    call_seconds = module.CALL_SECONDS
    context.work_seconds = LAMBDA_WORK_SECONDS
    registration.instance.clock = context
    registration.instance.call_seconds = call_seconds
    registration.gha.clock = context
    registration.gha.call_seconds = call_seconds
    marks = SimpleNamespace(resets=[-event_age], completed=[])
    token_source = registration.core_mocks.source.return_value.installation_token
    github_token = token_source.side_effect

    def slow_github_token(*args, **kwargs) -> str:
        context.spend(call_seconds)
        return github_token(*args, **kwargs)

    token_source.side_effect = slow_github_token
    heartbeat = registration.asg.record_lifecycle_action_heartbeat
    complete = registration.asg.complete_lifecycle_action

    def slow_heartbeat(original=heartbeat.side_effect, **kwargs) -> None:
        marks.resets.append(context.elapsed)
        context.spend(call_seconds)
        original(**kwargs)

    def slow_complete(original=complete.side_effect, **kwargs) -> None:
        context.spend(call_seconds)
        original(**kwargs)
        marks.completed.append(context.elapsed)

    heartbeat.side_effect = slow_heartbeat
    complete.side_effect = slow_complete
    return marks


@pytest.mark.parametrize(
    "remaining_seconds",
    # The least: the GitHub token, the first look and the heartbeat with the Lambda's work before each, a 30-second
    # wait for the SSM agent, and the reserve.
    [900, 430, 316],
    ids=["default-timeout", "documented-minimum", "the-least"],
)
@pytest.mark.parametrize(
    "outcome",
    # result-lost: the delivery times out, and GitHub lists the runner after it; CONTINUE fails at the limit, then
    # ABANDON. The most calls after a delivery.
    ["delivered", "delivery-times-out", "result-lost"],
)
@pytest.mark.parametrize(
    "event_age",
    # Late, but the action is still pending: the first heartbeat, 20.5 seconds into the invocation, comes 260.5 seconds
    # after the hook fired, within its 300.
    [0, 240],
    ids=["prompt-event", "event-240-s-late"],
)
def test_slow_calls_fit_the_deadlines(
    registration, remaining_seconds, outcome, event_age
):
    """
    With every SSM command as slow as its timeouts allow, every call to Auto Scaling and GitHub taking CALL_SECONDS,
    and the Lambda's own work before each call, the Lambda delivers (or the delivery times out) and completes the
    action, CONTINUE or ABANDON, before its deadline, also when GitHub lists the runner after a failed delivery and
    CONTINUE fails. No stretch between the hook firing, a heartbeat and the completion lasts as long as the
    registration hook's heartbeat timeout in main.tf, and the delivery lands before the instance stops waiting for the
    token, counted from the hook firing: the lifecycle event's time, however late the event came.
    """
    module = registration.module
    context = FakeContext(remaining_seconds=remaining_seconds)
    marks = _time_every_call(registration, context, event_age)
    if outcome != "delivered":
        registration.instance.delivery_outcome = TimeoutError(
            "Executing timed out after 60 seconds"
        )
    if outcome == "result-lost":
        registration.gha._listed = [False, False, True]
        registration.lifecycle.rejections = {"CONTINUE": "ThrottlingException"}

    if outcome == "delivered":
        registration.run(context, event_age=event_age)
        assert _completions(registration.events) == ["CONTINUE"]
        assert registration.instance.decrypted_token == REGISTRATION_TOKEN
    elif outcome == "delivery-times-out":
        with pytest.raises(TimeoutError):
            registration.run(context, event_age=event_age)
        assert _completions(registration.events) == ["ABANDON"]
    else:
        with pytest.raises(ClientError):
            registration.run(context, event_age=event_age)
        assert _completions(registration.events) == ["CONTINUE", "ABANDON"]
        assert registration.lifecycle.result == "ABANDON"

    assert context.remaining_seconds > 0
    windows = marks.resets + marks.completed[:1]
    assert (
        max(later - earlier for earlier, later in zip(windows, windows[1:]))
        < _registration_hook_heartbeat_timeout()
    )
    assert registration.instance.delivered_at + event_age < module.RECEIVER_WAIT_SECONDS


HANGS = [
    # (which call, the how-many-th of its kind): every call before the delivery.
    ("github_token", 1),
    ("find_runner", 1),
    ("heartbeat", 1),
    ("heartbeat", 2),
    ("lifecycle_state", 1),
    ("find_runner", 2),
    ("mint", 1),
]


@pytest.mark.parametrize(
    "call, number",
    HANGS,
    ids=[
        "github-token",
        "first-look",
        "first-heartbeat",
        "second-heartbeat",
        "lifecycle-state",
        "second-look",
        "mint",
    ],
)
def test_hung_call_abandons(registration, monkeypatch, call, number):
    """
    A call to Auto Scaling or GitHub that never returns raises TimeoutError after CALL_SECONDS: the Lambda abandons
    the action and raises, instead of waiting for it until the invocation's deadline. When the hung call returns after
    all, the action stays abandoned: a late heartbeat is refused, and a late token is never delivered.
    """
    # Short enough for a test; the Lambda's budget, computed at import, still counts CALL_SECONDS at its real value.
    monkeypatch.setattr(registration.module, "CALL_SECONDS", 0.2)
    registration.hang.set(call, number)

    with pytest.raises(TimeoutError, match="took more than 0.2 seconds"):
        registration.run()
    _finish_late_calls(registration)

    assert _completions(registration.events) == ["ABANDON"]
    assert registration.lifecycle.result == "ABANDON"
    assert registration.instance.ciphertext_b64 is None


@pytest.mark.parametrize(
    "hung, outcome, refused",
    [
        # CONTINUE reaches Auto Scaling only after the Lambda's ABANDON: Auto Scaling refuses it.
        ("complete", "ABANDON", [("complete", "CONTINUE")]),
        # Auto Scaling completes the action with CONTINUE, and its answer never comes: it refuses ABANDON.
        ("complete_answer", "CONTINUE", [("complete", "ABANDON")]),
    ],
    ids=["continue-lands-after-abandon", "continue-landed-before-abandon"],
)
def test_continue_without_an_answer(
    registration, monkeypatch, caplog, hung, outcome, refused
):
    """
    After the delivery, CONTINUE gets no answer within CALL_SECONDS, so the Lambda doesn't know whether it reached Auto
    Scaling. It sends ABANDON with the action's token and raises CONTINUE's TimeoutError. Auto Scaling completes the
    action once: whichever of the two arrives first is the action's outcome, and the other is refused. The outcome is
    checked after the hung CONTINUE has ended, and the log says which it is.
    """
    monkeypatch.setattr(registration.module, "CALL_SECONDS", 0.2)
    registration.hang.set(hung)

    with pytest.raises(TimeoutError, match="with CONTINUE took more than 0.2 seconds"):
        registration.run()
    _finish_late_calls(registration)

    assert registration.instance.decrypted_token == REGISTRATION_TOKEN
    assert registration.lifecycle.result == outcome
    assert registration.lifecycle.refused == refused
    if outcome == "ABANDON":
        assert "is complete with ABANDON" in caplog.text
    else:
        assert "refused ABANDON" in caplog.text
        assert (
            "CONTINUE took, unless another invocation completed the action or lifecycle hook registration "
            "timed out" in caplog.text
        )


@pytest.mark.parametrize("deadline", ["invocation", "hook", "receiver"])
def test_too_little_time_to_deliver_abandons(registration, monkeypatch, deadline):
    """
    When the mint, the delivery and completing the action can't end before the invocation's deadline or the hook's
    heartbeat timeout, or the delivery can't land within the instance's wait for the token, the Lambda mints
    nothing, abandons the action in the time left and raises.
    """
    module = registration.module
    context = FakeContext(remaining_seconds=430)
    registration.instance.clock = context
    event_age = 0
    # Each deadline has time left for the calls after the check, but not for those and half of WORK_SECONDS, the
    # Lambda's own work after the check.
    if deadline == "invocation":
        # The key request overruns its timeouts: 161 seconds are left, not the reserve's 195. The mint, the delivery,
        # and a look at GitHub, CONTINUE and ABANDON after a failed delivery take 160.
        registration.instance.overrun = 34
    elif deadline == "hook":
        # 151 seconds of the hook's heartbeat timeout are left at the check: the mint, the delivery, and a look at
        # GitHub and CONTINUE after a failed delivery take 150.
        monkeypatch.setattr(module, "HOOK_HEARTBEAT_TIMEOUT", 151)
    else:
        # The event came 200 seconds late, and the key request overruns its timeouts: the instance's wait has 131
        # seconds left at the check, and the mint and the delivery take 130.
        context = FakeContext(remaining_seconds=880)
        registration.instance.clock = context
        registration.instance.overrun = 34
        event_age = 200

    with pytest.raises(TimeoutError, match="Too little time is left"):
        registration.run(context, event_age=event_age)

    names = _names(registration.events)
    assert "mint" not in names
    assert "deliver" not in names
    assert _completions(registration.events) == ["ABANDON"]
    assert context.remaining_seconds > 0


def test_budget_is_the_decided_one(registration):
    """
    The registration hook's heartbeat timeout is main.tf's, and the budget is the one decided on SEC-46: 180 seconds
    for the SSM agent, and a 255-second reserve after it with 70 seconds for the most calls after the key request
    (four before the delivery, then, after a failed delivery, a look at GitHub, CONTINUE and ABANDON) and 5 for the
    Lambda's own work. Of the instance's wait for the token, the key request leaves 225 seconds for its run, four
    calls, the delivery and the Lambda's own work.
    """
    module = registration.module
    assert module.HOOK_HEARTBEAT_TIMEOUT == _registration_hook_heartbeat_timeout()
    assert module.KEY_REQUEST_SEND_TIMEOUT == 180
    assert module.CHECKS_SECONDS == 7 * module.CALL_SECONDS == 70
    assert module.WORK_SECONDS == 5
    assert module.DELIVERY_RESERVE_SECONDS == 255
    assert module.RECEIVER_RESERVE_SECONDS == 225


def test_documented_minimum_is_the_lambdas(registration):
    """``allowed_drain_time``'s description and the docs give the minimum the Lambda's budget needs."""
    minimum = registration.module.MIN_LAMBDA_TIMEOUT
    assert minimum == 430
    for doc in ("variables.tf", "docs/configuration.md", "docs/upgrading.md"):
        with open(osp.join(REPO_ROOT, doc), encoding="utf-8") as text:
            assert f"{minimum} or more" in " ".join(text.read().split()), doc


def test_receiver_wait_is_documented(registration):
    """
    The Upgrading note tells pools with their own Puppet code to wait as long for the token as the Lambda's budget
    counts on, from the hook firing: puppet-code's --registration-token-wait.
    """
    wait = registration.module.RECEIVER_WAIT_SECONDS
    assert wait == 600
    with open(osp.join(REPO_ROOT, "docs/upgrading.md"), encoding="utf-8") as text:
        upgrading = " ".join(text.read().split())
    assert f"for at least {wait} seconds" in upgrading
    assert f"--registration-token-wait {wait}" in upgrading
    assert f"wait_seconds={wait}" in upgrading


def _client_error(operation: str) -> ClientError:
    """
    :return: An AWS error of an operation.
    """
    return ClientError(
        {"Error": {"Code": "ThrottlingException", "Message": "Rate exceeded."}},
        operation,
    )


class _Failure:
    """
    One way the registration can fail: how to set it up, what it raises, and the last step that ran.

    :param name: The test id.
    :param setup: Sets the failure up on the ``registration`` fixture.
    :param raises: The exception type the handler raises.
    :param last_step: The last event before the failure.
    """

    def __init__(self, name: str, setup, raises: type, last_step: str):
        self.name = name
        self.setup = setup
        self.raises = raises
        self.last_step = last_step


def _set_instance(attribute: str, value):
    return lambda registration: setattr(registration.instance, attribute, value)


def _forged_document(registration) -> None:
    """A reply whose signed document names another instance: what a job on another runner could forge."""
    registration.instance.document = IdentitySigner.document(
        instance_id="i-0fedcba9876543210"
    )


def _unsigned_document(registration) -> None:
    """A reply signed by someone other than AWS."""
    registration.instance._signer = IdentitySigner("Not AWS")


def _in_service_on_reread(registration) -> None:
    """The instance is InService by the time the state is read again."""
    original = registration.asg.record_lifecycle_action_heartbeat.side_effect

    def heartbeat(**kwargs):
        original(**kwargs)
        registration.instance.state = "InService"

    registration.asg.record_lifecycle_action_heartbeat.side_effect = heartbeat


def _heartbeat_fails(number: int):
    """
    :param number: Which heartbeat fails: 1, before the key request, or 2, after it.
    """

    def setup(registration) -> None:
        def heartbeat(**kwargs):
            registration.events.append(("heartbeat", kwargs["hook_name"]))
            if _names(registration.events).count("heartbeat") == number:
                raise _client_error("RecordLifecycleActionHeartbeat")

        registration.asg.record_lifecycle_action_heartbeat.side_effect = heartbeat

    return setup


def _mint_fails(registration) -> None:
    registration.gha.mint_error = requests.HTTPError(
        "422 Client Error: Unprocessable Entity"
    )


def _mint_response_without_token(registration) -> None:
    """GitHub answers 201 with no ``token``: infrahouse-core 1.5.1 raises KeyError."""
    registration.gha.mint_error = KeyError("token")


def _mint_returns(value):
    """
    :return: A setup in which GitHub answers the mint with ``value`` as its ``token``: not a non-empty string.
    """

    def setup(registration) -> None:
        registration.gha.minted = value

    return setup


def _gone_on_reread(registration) -> None:
    """Auto Scaling lists no such instance when the state is read again: infrahouse-core 1.10 raises IHASGInstanceNotFound."""
    registration.instance.state = IHASGInstanceNotFound(INSTANCE_ID)


REGISTRATION_FAILURES = [
    _Failure(
        "ssm-agent-never-online",
        _set_instance(
            "key_request_outcome", TimeoutError("Executing timed out after 240 seconds")
        ),
        TimeoutError,
        "key_request",
    ),
    _Failure(
        "instance-terminated",
        _set_instance(
            "key_request_outcome",
            RuntimeError(f"Instance {INSTANCE_ID} is terminated"),
        ),
        RuntimeError,
        "key_request",
    ),
    _Failure(
        "send-command-error",
        _set_instance("key_request_outcome", _client_error("SendCommand")),
        ClientError,
        "key_request",
    ),
    _Failure(
        "key-request-exit-1",
        _set_instance("key_request_outcome", (1, "", "openssl: error")),
        IHTokenDeliveryFailed,
        "key_request",
    ),
    _Failure(
        "key-request-not-ramfs",
        _set_instance(
            "key_request_outcome", (4, "", "/run/gha-registration is tmpfs.")
        ),
        IHTokenDeliveryFailed,
        "key_request",
    ),
    _Failure(
        "marker-on-unlisted-runner",
        _set_instance("key_request_outcome", (EXIT_REGISTERED, "", "registered")),
        IHAlreadyRegistered,
        "key_request",
    ),
    _Failure(
        "malformed-reply",
        _set_instance("key_request_outcome", (0, "key=not base64!\n", "")),
        IHTokenDeliveryRejected,
        "key_request",
    ),
    _Failure(
        "forged-instance-id", _forged_document, IHTokenDeliveryRejected, "key_request"
    ),
    _Failure(
        "not-signed-by-aws", _unsigned_document, IHTokenDeliveryRejected, "key_request"
    ),
    _Failure("first-heartbeat-fails", _heartbeat_fails(1), ClientError, "heartbeat"),
    _Failure("second-heartbeat-fails", _heartbeat_fails(2), ClientError, "heartbeat"),
    _Failure(
        "in-service-on-reread",
        _in_service_on_reread,
        IHTokenDeliveryRejected,
        "lifecycle_state",
    ),
    _Failure(
        "gone-on-reread", _gone_on_reread, IHASGInstanceNotFound, "lifecycle_state"
    ),
    _Failure("mint-fails", _mint_fails, requests.HTTPError, "mint"),
    _Failure(
        "mint-response-without-token", _mint_response_without_token, ValueError, "mint"
    ),
    # The sender would raise AttributeError at token.encode(), which no handler expects.
    _Failure("mint-returns-a-number", _mint_returns(12345), ValueError, "mint"),
    _Failure("mint-returns-empty", _mint_returns(""), ValueError, "mint"),
    _Failure("mint-returns-none", _mint_returns(None), ValueError, "mint"),
    _Failure(
        "delivery-exit-1",
        _set_instance("delivery_outcome", (1, "", "flock: timeout")),
        IHTokenDeliveryFailed,
        "deliver",
    ),
    _Failure(
        "delivery-times-out",
        _set_instance(
            "delivery_outcome", TimeoutError("Executing timed out after 60 seconds")
        ),
        TimeoutError,
        "deliver",
    ),
]


@pytest.mark.parametrize(
    "failure",
    REGISTRATION_FAILURES,
    ids=[failure.name for failure in REGISTRATION_FAILURES],
)
def test_registration_failure_abandons_and_raises(registration, failure):
    """
    Any failure of the delivery completes the action with ABANDON, after GitHub is checked again and doesn't list
    the runner, and then raises, so the invocation fails and the error alarm fires. A failure before the token is
    minted mints none.
    """
    failure.setup(registration)

    with pytest.raises(failure.raises):
        registration.run()

    names = _names(registration.events)
    failed_at = len(names) - 1 - names[::-1].index(failure.last_step)
    # After the failure: GitHub checked again, then ABANDON, and nothing else.
    assert names[failed_at + 1 :] == ["find_runner", "complete"]
    assert _completions(registration.events) == ["ABANDON"]
    if failure.last_step not in ("mint", "deliver"):
        assert "mint" not in names
        assert registration.instance.ciphertext_b64 is None
    assert registration.instance.decrypted_token is None


def test_group_name_comes_from_the_event(registration):
    """
    The action is completed in the group the event names: the Lambda reads no group name from the instance's tags,
    an EC2 call that could fail before the action is abandoned (``FakeRunnerInstance.asg_name`` raises).
    """
    registration.run()

    registration.module.ASG.assert_called_once_with(
        asg_name=ASG_NAME,
        session=registration.module._session,
        client_config=registration.module.LIFECYCLE_CLIENT_CONFIG,
    )
    assert _completions(registration.events) == ["CONTINUE"]


def test_lifecycle_calls_are_scoped_and_bounded(registration):
    """
    Every heartbeat and completion carries the event's LifecycleActionToken, and goes to Auto Scaling once, on a
    client whose socket timeouts end within CALL_SECONDS.
    """
    module = registration.module

    registration.run()

    asg = registration.asg
    calls = (
        asg.record_lifecycle_action_heartbeat.call_args_list
        + asg.complete_lifecycle_action.call_args_list
    )
    assert len(calls) == 3
    for call in calls:
        assert call.kwargs["lifecycle_action_token"] == LIFECYCLE_ACTION_TOKEN
        assert call.kwargs["instance_id"] == INSTANCE_ID
    config = module.LIFECYCLE_CLIENT_CONFIG
    assert config.retries == {"total_max_attempts": 1}
    assert config.connect_timeout + config.read_timeout < module.CALL_SECONDS
    assert registration.lifecycle.result == "CONTINUE"


@pytest.mark.parametrize(
    "listed, refused",
    [
        ([False], [("heartbeat",), ("complete", "ABANDON")]),
        ([True], [("complete", "CONTINUE"), ("complete", "ABANDON")]),
        (
            [False, True],
            [("heartbeat",), ("complete", "CONTINUE"), ("complete", "ABANDON")],
        ),
    ],
    ids=["unlisted", "listed", "listed-after-failure"],
)
def test_old_token_changes_nothing(registration, listed, refused):
    """
    An invocation for an action that is over, late or repeated, can't act on the instance's newer action on the same
    hook, e.g. when a warm-pool instance leaves the pool: Auto Scaling refuses its token. Unlisted, its first heartbeat
    is refused, and it sends no SSM command; listed, its CONTINUE is. Listed after its refused heartbeat, its CONTINUE
    is refused too. Its ABANDON is refused, and it raises its first refused completion, chained to the refused
    heartbeat.
    """
    registration.lifecycle.token = NEWER_LIFECYCLE_ACTION_TOKEN
    registration.gha._listed = list(listed)

    with pytest.raises(ClientError) as raised:
        registration.run()

    refusals = registration.lifecycle.refusals
    assert raised.value is refusals[len(refused) - 2]
    if len(refused) == 3:
        assert raised.value.__context__ is refusals[0]
    assert registration.lifecycle.result is None
    assert registration.lifecycle.refused == refused
    names = _names(registration.events)
    assert "key_request" not in names
    assert "ensure_secret" not in names


def test_malformed_token_is_not_in_the_error(registration):
    """A malformed token from GitHub abandons the instance with an error that doesn't carry it."""
    registration.gha.minted = 987654321

    with pytest.raises(ValueError) as raised:
        registration.run()

    assert "987654321" not in str(raised.value)
    assert _completions(registration.events) == ["ABANDON"]
    assert registration.instance.ciphertext_b64 is None


def test_bad_function_arn_abandons(registration):
    """An ARN the account and region can't be read from fails like any other step: ABANDON, then raise."""
    with pytest.raises(ValueError, match="Not a Lambda function ARN"):
        registration.run(
            FakeContext(function_arn=f"arn:aws:iam::{ACCOUNT_ID}:role/registration")
        )

    assert "key_request" not in _names(registration.events)
    assert _completions(registration.events) == ["ABANDON"]


def _reject_completion(registration, rejections: Dict[str, str]) -> List[ClientError]:
    """
    Make Auto Scaling reject completing the action with the given results, after the attempt is recorded. A rejected
    completion doesn't complete the action.

    :param rejections: The AWS error code each rejected result gets, by result.
    :return: The errors the rejected completions raised, in order; filled as they happen.
    """
    raised: List[ClientError] = []
    original = registration.asg.complete_lifecycle_action.side_effect
    registration.lifecycle.rejections = rejections

    def complete(**kwargs):
        try:
            original(**kwargs)
        except ClientError as err:
            raised.append(err)
            raise

    registration.asg.complete_lifecycle_action.side_effect = complete
    return raised


@pytest.mark.parametrize(
    "listed, delivered",
    [([True], False), ([False, False, True], True)],
    ids=["listed-at-start", "listed-after-delivery"],
)
def test_rejected_continue_abandons(registration, listed, delivered):
    """
    Once GitHub listed the runner at the start, or this invocation delivered its token, the action is this
    invocation's: when CONTINUE fails, it completes the action with ABANDON and raises. GitHub listing the runner
    doesn't make it another invocation's, so GitHub isn't asked again.
    """
    registration.gha._listed = listed
    rejected = _reject_completion(registration, {"CONTINUE": "ThrottlingException"})

    with pytest.raises(ClientError) as raised:
        registration.run()

    assert raised.value is rejected[0]
    names = _names(registration.events)
    # Nothing after the rejected CONTINUE but ABANDON: no second look at GitHub.
    assert names[names.index("complete") :] == ["complete", "complete"]
    assert _completions(registration.events) == ["CONTINUE", "ABANDON"]
    assert "ensure_secret" not in names
    assert (registration.instance.decrypted_token == REGISTRATION_TOKEN) is delivered


def test_continue_and_abandon_both_rejected(registration):
    """
    When Auto Scaling rejects ABANDON as it rejected CONTINUE, for a reason other than the action being over, that
    error propagates, chained to the first, so the alarm fires.
    """
    rejected = _reject_completion(
        registration,
        {"CONTINUE": "ThrottlingException", "ABANDON": "ThrottlingException"},
    )

    with pytest.raises(ClientError) as raised:
        registration.run()

    assert raised.value is rejected[1]
    assert raised.value.__context__ is rejected[0]
    assert _completions(registration.events) == ["CONTINUE", "ABANDON"]
    assert registration.lifecycle.result is None


def test_abandon_of_an_action_that_is_over(registration, caplog):
    """
    A failure after which Auto Scaling refuses ABANDON because the action is over already (timed out, or completed by
    another invocation) raises the failure itself, and the log says the action was over.
    """
    error = TimeoutError("Executing timed out after 240 seconds")

    def key_request_times_out(*args, **kwargs):
        # The hook times out with its default result while the key request waits for an SSM agent that never answers.
        registration.lifecycle.result = "ABANDON"
        raise error

    with mock.patch.object(
        registration.instance, "execute_command", side_effect=key_request_times_out
    ):
        with pytest.raises(TimeoutError) as raised:
            registration.run()

    assert raised.value is error
    assert registration.lifecycle.refused == [("complete", "ABANDON")]
    assert "refused ABANDON of lifecycle hook registration" in caplog.text


def test_wrong_account_from_context_gets_no_token(registration):
    """
    The account and region the document must name come from the Lambda's own ARN: a document from another account
    gets no token.
    """
    other_account_arn = FUNCTION_ARN.replace(ACCOUNT_ID, "210987654321")

    with pytest.raises(IHTokenDeliveryRejected):
        registration.run(FakeContext(function_arn=other_account_arn))

    assert "mint" not in _names(registration.events)
    assert _completions(registration.events) == ["ABANDON"]


@pytest.mark.parametrize(
    "key_request_outcome, delivery_outcome, listed, raises, last_step",
    [
        # The other invocation's runner registered before this one's key request.
        (
            (EXIT_REGISTERED, "", "registered"),
            None,
            [False, True],
            IHAlreadyRegistered,
            "key_request",
        ),
        # ... between this one's key request and its second GitHub check.
        (None, None, [False, True], IHTokenDeliveryRejected, "find_runner"),
        # ... between the second GitHub check and this one's delivery.
        (
            None,
            (EXIT_REGISTERED, "", "registered"),
            [False, False, True],
            IHAlreadyRegistered,
            "deliver",
        ),
    ],
    ids=["marker-on-key-request", "listed-on-second-check", "marker-on-delivery"],
)
@pytest.mark.parametrize(
    "completes", ["first", "second"], ids=["completes-first", "completes-second"]
)
def test_duplicate_invocation_continues(
    registration,
    monkeypatch,
    key_request_outcome,
    delivery_outcome,
    listed,
    raises,
    last_step,
    completes,
):
    """
    EventBridge delivers at least once. A duplicate invocation that fails because another one delivered and the
    runner registered finds the runner on GitHub when it checks again: it completes the action with CONTINUE, with
    the event's token, and raises its error. If the invocation that delivered completed the action first, Auto Scaling
    refuses this one's CONTINUE and its ABANDON: it raises the refused CONTINUE, chained to its error, and the action
    stays continued.
    """
    registration.instance.key_request_outcome = key_request_outcome
    registration.instance.delivery_outcome = delivery_outcome
    # A copy: the fake pops its answers, and each case's list serves two tests.
    registration.gha._listed = list(listed)
    if completes == "second":
        find_runner_by_label = registration.gha.find_runner_by_label

        def delivering_invocation_completes(label: str):
            # The runner registered, and the invocation that delivered its token completed the action.
            runner = find_runner_by_label(label)
            if runner:
                registration.lifecycle.result = "CONTINUE"
            return runner

        monkeypatch.setattr(
            registration.gha, "find_runner_by_label", delivering_invocation_completes
        )

    with pytest.raises((raises, ClientError)) as raised:
        registration.run()

    names = _names(registration.events)
    assert last_step in names
    assert registration.lifecycle.result == "CONTINUE"
    assert registration.instance.decrypted_token is None
    if completes == "first":
        assert isinstance(raised.value, raises)
        assert names[-2:] == ["find_runner", "complete"]
        assert _completions(registration.events) == ["CONTINUE"]
        assert registration.lifecycle.refused == []
    else:
        assert raised.value is registration.lifecycle.refusals[0]
        assert isinstance(raised.value.__context__, raises)
        assert names[-3:] == ["find_runner", "complete", "complete"]
        assert _completions(registration.events) == ["CONTINUE", "ABANDON"]
        assert registration.lifecycle.refused == [
            ("complete", "CONTINUE"),
            ("complete", "ABANDON"),
        ]


def test_delivering_invocation_completes_second(registration, monkeypatch):
    """
    The invocation that delivered the token completes the action after a duplicate did: Auto Scaling refuses its
    CONTINUE and its ABANDON. It raises the refusal, so the error alarm fires, though the runner registered and the
    action is continued (decided on SEC-46).
    """
    execute_command = registration.instance.execute_command

    def duplicate_completes_after_the_delivery(command: str, *args, **kwargs):
        result = execute_command(command, *args, **kwargs)
        if DELIVERY_MARK in bash_script(command):
            registration.lifecycle.result = "CONTINUE"
        return result

    monkeypatch.setattr(
        registration.instance,
        "execute_command",
        duplicate_completes_after_the_delivery,
    )

    with pytest.raises(ClientError) as raised:
        registration.run()

    assert raised.value is registration.lifecycle.refusals[0]
    assert registration.instance.decrypted_token == REGISTRATION_TOKEN
    assert registration.lifecycle.result == "CONTINUE"
    assert registration.lifecycle.refused == [
        ("complete", "CONTINUE"),
        ("complete", "ABANDON"),
    ]


def test_lost_delivery_result_continues(registration, monkeypatch):
    """
    The delivery ran and the runner registered, but polling the SSM command raised before it returned the command's
    status. GitHub lists the runner when the Lambda checks again: it completes the action with CONTINUE and raises
    the polling error.
    """
    error = TimeoutError("Executing timed out after 60 seconds")
    execute_command = registration.instance.execute_command

    def delivery_result_lost(command: str, *args, **kwargs):
        result = execute_command(command, *args, **kwargs)
        if DELIVERY_MARK in bash_script(command):
            raise error
        return result

    monkeypatch.setattr(registration.instance, "execute_command", delivery_result_lost)
    registration.gha._listed = [False, False, True]

    with pytest.raises(TimeoutError) as raised:
        registration.run()

    assert raised.value is error
    assert registration.instance.decrypted_token == REGISTRATION_TOKEN
    names = _names(registration.events)
    assert names[names.index("deliver") + 1 :] == ["find_runner", "complete"]
    assert _completions(registration.events) == ["CONTINUE"]
    assert registration.lifecycle.result == "CONTINUE"


def test_registered_runner_after_a_failed_first_look_continues(
    registration, monkeypatch
):
    """
    A warm-pool runner registered before it hibernated. The first look at GitHub gets no answer within CALL_SECONDS,
    and the next finds the runner: the Lambda completes the action with CONTINUE, sends no SSM command, and raises the
    first look's TimeoutError.
    """
    monkeypatch.setattr(registration.module, "CALL_SECONDS", 0.2)
    registration.hang.set("find_runner", 1)
    registration.gha._listed = [True]

    with pytest.raises(TimeoutError, match="took more than 0.2 seconds"):
        registration.run()
    _finish_late_calls(registration)

    names = _names(registration.events)
    assert "heartbeat" not in names
    assert "key_request" not in names
    assert _completions(registration.events) == ["CONTINUE"]
    assert registration.lifecycle.result == "CONTINUE"


def test_rejected_continue_after_a_failure_abandons(registration):
    """
    After a failure, GitHub lists the runner, and Auto Scaling rejects CONTINUE for a reason other than the action
    being over: the Lambda completes the action with ABANDON, and raises the rejection, chained to the failure.
    """
    registration.instance.key_request_outcome = (EXIT_REGISTERED, "", "registered")
    registration.gha._listed = [False, True]
    rejected = _reject_completion(registration, {"CONTINUE": "ThrottlingException"})

    with pytest.raises(ClientError) as raised:
        registration.run()

    assert raised.value is rejected[0]
    assert isinstance(raised.value.__context__, IHAlreadyRegistered)
    assert _completions(registration.events) == ["CONTINUE", "ABANDON"]
    assert registration.lifecycle.result == "ABANDON"


def test_github_recheck_failure_still_abandons(registration):
    """When GitHub can't be checked again after a failure, the instance is abandoned and the Lambda raises."""
    registration.instance.key_request_outcome = (1, "", "openssl: error")
    registration.gha._listed = [False, requests.ConnectionError("GitHub is down")]

    with pytest.raises(requests.ConnectionError):
        registration.run()

    assert _completions(registration.events) == ["ABANDON"]


def test_first_github_check_failure_abandons(registration):
    """A GitHub error before anything is sent abandons the instance and raises; no SSM command is sent."""
    registration.gha._listed = [requests.HTTPError("502 Server Error: Bad Gateway")]

    with pytest.raises(requests.HTTPError):
        registration.run()

    assert "key_request" not in _names(registration.events)
    assert _completions(registration.events) == ["ABANDON"]


def test_handler_returns_nothing(registration):
    """The handler's return value can't carry the token or the ciphertext."""
    assert registration.run() is None


@pytest.fixture
def sdk_loggers_unset() -> Iterator[None]:
    """
    Leave botocore's and boto3's loggers with no level, as the Lambda runtime does, until the test ends.

    tests/conftest.py's ``setup_logging()`` turns botocore down to WARNING for the whole session, which would hide
    what the Lambda must turn down itself. Request this before ``registration``, which imports the Lambda.
    """
    loggers = [logging.getLogger(name) for name in ("boto3", "botocore")]
    levels = [logger.level for logger in loggers]
    for logger in loggers:
        logger.setLevel(logging.NOTSET)
    yield
    for logger, level in zip(loggers, levels):
        logger.setLevel(level)


def test_sdk_logs_no_ciphertext(sdk_loggers_unset, registration, monkeypatch, caplog):
    """
    With the root logger at DEBUG, the delivery's SendCommand goes through infrahouse-core's real
    ``EC2Instance.execute_command()`` and botocore's serialization and parsing, which log requests and responses at
    DEBUG. The command carries the ciphertext, and no log record does.
    """
    session = boto3.Session(
        aws_access_key_id="AKIAIOSFODNN7EXAMPLE",
        aws_secret_access_key="not-a-real-secret-key",
        region_name=REGION,
    )
    stub = SSMStub(registration.instance)
    session.events.register("before-send.ssm", stub)
    instance = SDKRunnerInstance(registration.instance, session)
    monkeypatch.setattr(registration.module, "ASGInstance", lambda **kwargs: instance)

    with caplog.at_level(logging.DEBUG):
        registration.run()

    ciphertext = registration.instance.ciphertext_b64
    assert registration.instance.decrypted_token == REGISTRATION_TOKEN
    assert any(ciphertext.encode() in body for body in stub.request_bodies)
    for secret in (GITHUB_TOKEN, REGISTRATION_TOKEN, ciphertext):
        assert secret not in caplog.text
    for line in re.findall(".{1,64}", ciphertext):
        assert line not in caplog.text

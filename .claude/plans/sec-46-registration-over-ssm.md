# SEC-46 slice 3, PR 4: the registration token over SSM

Linear: [SEC-46](https://linear.app/infrahouse/issue/SEC-46/runner-pools-sign-the-github-app-jwt-in-kms-and-keep-jobs-off-the),
slice 3, PR 4 of 5. The protocol is approved on SEC-46 (design note `605098df`, answers `38a76899`, approval
`6d71907a`) and is in infrahouse-core 1.5.0 (`infrahouse_core.registration_token_delivery`). The instance side is
infrahouse-toolkit 2.70.0 (`ih-github runner register --registration-token-delivery ssm`) and puppet-code#307
(`0.1.0-1build338`), which picks the path by the fact `registration_token_delivery`.

Update, after the first integration run: infrahouse-core 1.5.0's two SSM commands were bash scripts, and the SSM
agent runs commands with `sh` (dash on Ubuntu), so every key request failed on its first line and every new instance
was abandoned. 1.5.1 hands each script to bash (infrahouse/infrahouse-core#164). The registration Lambda requires
`>= 1.5.1`, and the unit tests' fake instance accepts only a command dash can run. The receiver didn't change, so the
instance side (toolkit 2.70.x, on 1.5.0) needs nothing.

## Goal

The runner's instance role can't read or delete any registration-token secret. The registration Lambda hands the
token to the new instance over SSM, encrypted to a key the instance makes for that delivery.

## The registration Lambda

`RegistrationHook` (new code, so a class) handles the registration lifecycle action of one instance:

- GitHub lists `instance_id:<id>` (back from the warm pool): no SSM command, complete `CONTINUE`. Then delete the
  instance's leftover secret from a module version before this one, if any, after the action is complete, so a
  failed delete can't hold the instance.
- GitHub doesn't list it, in this order: `request_key(send_timeout=min(240, remaining - 120))`, with the remaining
  time from the Lambda context (under 30 s fails at once); `RecordLifecycleActionHeartbeat`; `ensure_pending_wait()`
  with the lifecycle state read again; GitHub still doesn't list the runner; mint the token in memory; `deliver()`;
  complete `CONTINUE`.
- Any failure: check GitHub again. If it lists the runner, another invocation delivered and Puppet registered
  (EventBridge delivers at least once), so complete nothing and leave the action to that invocation (design answer
  6). Otherwise complete `ABANDON`. Either way, re-raise, so the error alarm fires.
- Account and region from the function's ARN in the context. The certificate bundle is loaded once per execution
  environment. No crypto of its own.

## IAM

- Instance role: the statement with `secretsmanager:GetSecretValue` and `DeleteSecret` on `${prefix}-*` goes. It keeps
  `ec2:DescribeInstances`, `autoscaling:DescribeAutoScalingInstances` and `SetInstanceProtection` on its ASG, which
  `gha_prerun.sh` and `gha_postrun.sh` use.
- Registration Lambda: loses `CreateSecret` and `PutSecretValue`; keeps `DescribeSecret` and `DeleteSecret` on
  `${prefix}-*` for the leftover cleanup above (design note, section 6). Gains
  `autoscaling:DescribeAutoScalingInstances` (resource `*`, as every Describe action), for the fresh lifecycle state
  before the delivery: the second integration run found it missing.
- Deregistration Lambda: unchanged; its safety-net delete stays until 7.0.0.

## Facts, inputs, outputs

- `custom_facts`: `registration_token_delivery = "ssm"`; `registration_token_secret_prefix` is no longer set (design
  note, section 6): without it no new instance can take the secret path.
- No input or output removed. `registration_token_secret_prefix` (output and the sub-modules' inputs) is deprecated in
  its description. `allowed_drain_time` says it is the registration Lambda's timeout and must cover the SSM wait.

## Docs

`docs/upgrading.md` gets the Upgrading note (pools with their own Puppet code must implement the `ssm` path first),
linked from the README. Every doc that says the token is in Secrets Manager is corrected.

## Tests

- Unit (`tests/test_lambdas.py`): the order; `deliver` only after a fresh `*Pending:Wait` check and the second GitHub
  check; each failure `ABANDON`s and raises; a duplicate that finds the runner listed completes nothing and raises; a
  listed instance gets no SSM command; `send_timeout` from the remaining time; the token and the ciphertext are in no
  log line. The real `RegistrationTokenSender` runs against a fake instance with a test signer, so the ciphertext the
  instance gets decrypts to the minted token.
- Integration (`tests/test_module.py`, both cases): no secret with the pool's prefix; each runner's delivery directory
  has the marker and no key or ciphertext; the instance role simulated (secrets denied, scale-in protection allowed);
  a warm-pool instance registered before it hibernated comes back into service with the same runner id and no new key
  request.
- `tests/test_module_migration.py`: a `from-6.1.1` case; the replaced runners register and no secret is left.

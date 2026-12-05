# SEC-46 slice 3, PR 4: the registration token over SSM

Linear: [SEC-46](https://linear.app/infrahouse/issue/SEC-46/runner-pools-sign-the-github-app-jwt-in-kms-and-keep-jobs-off-the),
slice 3, PR 4 of 5. The protocol is approved on SEC-46 (design note `605098df`, answers `38a76899`, approval
`6d71907a`) and is in infrahouse-core 1.5.0 (`infrahouse_core.registration_token_delivery`). The instance side is
infrahouse-toolkit 2.70.0 (`ih-github runner register --registration-token-delivery ssm`) and puppet-code#307
(`0.1.0-1build338`), which picks the path by the fact `registration_token_delivery`.

Update, after the first integration run: infrahouse-core 1.5.0's two SSM commands were bash scripts, and the SSM
agent runs commands with `sh` (dash on Ubuntu), so every key request failed on its first line and every new instance
was abandoned. 1.5.1 hands each script to bash (infrahouse/infrahouse-core#164). All three Lambdas require
`>= 1.5.1` (the registration Lambda first; the other two after the review of `a082d95`), and the unit tests' fake
instance accepts only a command dash can run. The receiver didn't change, so the instance side (toolkit 2.70.x, on
1.5.0) needs nothing.

Update, after the review of `03556d9`: the registration Lambda requires infrahouse-core `~= 1.10`. 1.10.0
(infrahouse/infrahouse-core#185) scopes `ASG`'s lifecycle calls to a `LifecycleActionToken` and takes a botocore
`Config` for its Auto Scaling client. The other two Lambdas stay on `>= 1.5.1`.

## Goal

The runner's instance role can't read or delete any registration-token secret. The registration Lambda hands the
token to the new instance over SSM, encrypted to a key the instance makes for that delivery.

## The registration Lambda

`RegistrationHook` (new code, so a class) handles the registration lifecycle action of one instance:

- GitHub lists `instance_id:<id>` (back from the warm pool): no SSM command, complete `CONTINUE`. Then delete the
  instance's leftover secret from a module version before this one, if any, after the action is complete, so a
  failed delete can't hold the instance.
- GitHub doesn't list it, in this order: `RecordLifecycleActionHeartbeat`;
  `request_key(send_timeout=min(180, remaining - 240), execution_timeout=60)`, with the remaining time from the Lambda
  context (under 30 s fails at once); `RecordLifecycleActionHeartbeat`; `ensure_pending_wait()` with the lifecycle
  state read again; GitHub still doesn't list the runner; mint the token in memory; `deliver(send_timeout=60,
  execution_timeout=60)`; complete `CONTINUE`.
- Any failure: check GitHub again. If it lists the runner, the runner registered, whoever delivered: another
  invocation for the same action (EventBridge delivers at least once), this one when the delivery ran and its result
  was lost, or the instance's earlier launch into the warm pool when the first look failed. Nothing tells them apart,
  so complete `CONTINUE` (the review of `da47186`; this replaces design answer 6's "complete nothing"). Otherwise
  complete `ABANDON`. Either way, re-raise, so the error alarm fires.
- Once GitHub listed the runner at the start, or this invocation delivered, complete `CONTINUE` with no other look.
- Whenever `CONTINUE` fails, complete `ABANDON` and re-raise. Of two invocations for one action, the one that
  completes it second is refused (the token) and raises, so the error alarm fires though the runner registered.
- The group's name comes from the lifecycle event, not from the instance's tags (an EC2 call). Account and region
  from the function's ARN in the context, parsed in the guarded path. A GitHub response without a token (`KeyError` in
  infrahouse-core) raises `ValueError`; an instance Auto Scaling no longer lists raises `IHASGInstanceNotFound`
  (infrahouse-core 1.10): both abandon. The certificate bundle is loaded once per execution environment. No crypto of
  its own.
- `LifecycleAction` (new code, so a class) makes the action's heartbeats and completions. Each carries the event's
  `LifecycleActionToken`, so it is for that action only: Auto Scaling refuses the token of an action that is over,
  even while the instance has a newer action pending on the same hook (infrahouse-core#185's live check). A warm-pool
  instance gets a launch action when it goes into the pool and another when it leaves; a late or duplicate invocation
  for the first can't touch the second. Each call goes to Auto Scaling once: the client has `total_max_attempts: 1`,
  a 3 s connect timeout and a 5 s read timeout, and the Lambda waits for it at most `CALL_SECONDS`.
- A completion that got no answer may still have reached Auto Scaling, once. Auto Scaling completes an action once:
  whichever of a late `CONTINUE` and the `ABANDON` after it arrives first completes the action, and the other is
  refused with `ValidationError` "No active Lifecycle Action found with token …". So when `CONTINUE` fails, the
  Lambda sends `ABANDON` with the token, and its answer settles the outcome: accepted, the action is abandoned and a
  late `CONTINUE` will be refused; refused, the action was over already, and if `CONTINUE` got no answer, it took
  (unless the hook timed out first). Either way the Lambda raises `CONTINUE`'s error. The same holds for every
  `ABANDON`: refused because the action is over, it is logged, and the caller's own error propagates. The lifecycle
  state can't tell whether `CONTINUE` took: both launch hooks fire together, so the instance stays in `Pending:Wait`
  until Puppet completes the bootstrap hook.
- The boto3 and botocore loggers are set to INFO: botocore logs each request's parameters and each response's body at
  DEBUG, and the delivery's `SendCommand` carries the ciphertext.

### Time budget

Three deadlines: the registration hook's heartbeat timeout, 300 s; the invocation's (`allowed_drain_time`); and the
instance's wait for the token. The hook stays at 300 s: every field of the provider's `initial_lifecycle_hook` is
`ForceNew`, so changing it would replace each pool's ASG.

- Every call to Auto Scaling (a heartbeat, the lifecycle state, completing the action) and to GitHub (the GitHub
  token, a look for the runner, the mint) runs in a worker thread, and the Lambda waits for it at most 10 s
  (`CALL_SECONDS`): botocore and infrahouse-core retry a call for minutes. Past that it raises `TimeoutError`, and
  the action is abandoned. The SSM commands stay in the main thread, bounded by infrahouse-core's SIGALRM timeouts.
- The heartbeat comes first, then the key request's wait for the SSM agent is computed from the time left: at most
  180 s (the agent answered within 46 s of the first try on all 11 instances of the integration runs), and its run,
  60 s, both between the two heartbeats.
- After the key request's send, the invocation keeps 255 s: the request's run (60), the delivery's send and run (60
  each), 70 for seven calls of 10 s, and 5 for the Lambda's own work between the calls (`WORK_SECONDS`). The seven
  calls: a heartbeat, the lifecycle state, a look at GitHub and the mint before the delivery; after a failed
  delivery, a look at GitHub, `CONTINUE` if it lists the runner, and `ABANDON` if not or if `CONTINUE` fails (after
  a delivery: `CONTINUE` and `ABANDON`, one call fewer). `allowed_drain_time`'s documented minimum is 430 (Aleks
  chose it on SEC-46 over 420 in the review of `da47186`, and kept it in the review of `22b8ddd`); there the key
  request waits up to 175 s. The variable stays unvalidated.
- Before the mint, the Lambda checks that the mint, the delivery and the longest completion (a look at GitHub,
  `CONTINUE` and `ABANDON`) end before its deadline; that the mint, the delivery, a look at GitHub and `CONTINUE` end
  before the hook's heartbeat timeout; and that the delivery lands within the instance's wait. Each also keeps
  2.5 s, half of `WORK_SECONDS`, for the Lambda's work after the check; the other half covers its work between the
  key request's send and the check. If not, it mints nothing and abandons the action.
- The instance's receiver waits 600 s (puppet-code's `--registration-token-wait`), counted from when Puppet runs
  `ih-github runner register`, which may come before the key request. So the Lambda counts it from the hook firing:
  the lifecycle event's `time`. EventBridge may deliver the event late, or retry it, so the time isn't assumed.
- The key request's wait for the SSM agent also leaves 225 s of the instance's wait: the request's run (60), a
  heartbeat, the lifecycle state, a look at GitHub and the mint (40), the delivery (120), and the Lambda's own work
  (5). So the delivery lands
  within the 600 s, however late the event came. The wait is checked twice: before the first heartbeat, so that an
  event too late for any wait of 30 s abandons the action at once, and after it, for the wait itself.
- The hook's heartbeat timeout also counts from the event's time until the first heartbeat.

## IAM

- Instance role: the statement with `secretsmanager:GetSecretValue` and `DeleteSecret` on `${prefix}-*` goes. It keeps
  `ec2:DescribeInstances`, `autoscaling:DescribeAutoScalingInstances` and `SetInstanceProtection` on its ASG, which
  `gha_prerun.sh` and `gha_postrun.sh` use. An explicit Deny of `secretsmanager:*` on `${prefix}-*` (sid
  `DenyRegistrationTokenSecrets`) keeps a caller's grant in `extra_instance_profile_permissions` or `extra_policies`
  from giving them back.
- Registration Lambda: loses `CreateSecret` and `PutSecretValue`; keeps `DescribeSecret` and `DeleteSecret` on
  `${prefix}-*` for the leftover cleanup above (design note, section 6). Gains
  `autoscaling:DescribeAutoScalingInstances` (resource `*`, as every Describe action), for the fresh lifecycle state
  before the delivery: the second integration run found it missing. Loses the unused `ec2:CreateTags` and
  `ec2:DescribeTags`.
- Deregistration Lambda: unchanged; its safety-net delete stays until 7.0.0.

## Facts, inputs, outputs

- `custom_facts`: `registration_token_delivery = "ssm"`; `registration_token_secret_prefix` is no longer set (design
  note, section 6): without it no new instance can take the secret path.
- No input or output removed. `registration_token_secret_prefix` (output and the sub-modules' inputs) is deprecated in
  its description. `allowed_drain_time` says it is the registration Lambda's timeout and must be 430 or more.

## Docs

`docs/upgrading.md` gets the Upgrading note (pools with their own Puppet code must implement the `ssm` path first),
linked from the README. Every doc that says the token is in Secrets Manager is corrected.

## Tests

- Unit (`tests/test_lambdas.py`): the order; `deliver` only after a fresh `*Pending:Wait` check and the second GitHub
  check; each failure `ABANDON`s and raises; a runner listed after a failure (a duplicate, a lost delivery result,
  a failed first look) is completed with `CONTINUE`, and a duplicate that completes second is refused and raises; a
  rejected `CONTINUE` on the listed and the delivered paths `ABANDON`s and raises; a listed instance gets no SSM
  command; `send_timeout` from the remaining time; with every SSM command run to its timeouts, every other call
  taking 10 s and 250 ms of the Lambda's own work before each call, the action is still completed before all three
  deadlines, with time left; a call that never returns abandons after
  10 s, at each point it can happen, and the action's final outcome is checked after the hung call returns; too
  little time before any deadline abandons before the mint; a minted token that isn't a non-empty string abandons,
  and isn't in the error; every heartbeat and completion carries the event's token on the bounded client, and an
  invocation whose action is over changes nothing on the instance's newer one; a `CONTINUE` without an answer that
  lands before the `ABANDON`, and one that lands after it; the key request's wait from the event's time, an event
  240 s late still delivered within the instance's 600 s, and an event too late abandoned before the heartbeat;
  the token and the ciphertext are in no log line, also with infrahouse-core's real `execute_command()` and
  botocore's serialization at DEBUG. The real `RegistrationTokenSender` runs against a fake instance with a test
  signer, so the ciphertext the instance gets decrypts to the minted token.
- Integration (`tests/test_module.py`, both cases): no secret with the pool's prefix; each runner's delivery directory
  has the marker and no key or ciphertext; the instance role simulated with a caller's overlapping grant, and again
  with a wildcard secrets policy added (token secrets `explicitDeny`, the caller's other grants and scale-in
  protection allowed);
  a warm-pool instance registered before it hibernated comes back into service with the same runner id and no new key
  request.
- `tests/test_module_migration.py`: a `from-6.1.1` case; the replaced runners register and no secret is left.

## Review of `a082d95`

Eight findings; 6, 7 and 8 were `design:` items, which Aleks decided on SEC-46.

1. A caller's grant could give the instance role the token secrets: the explicit Deny above.
2. botocore logged the ciphertext at DEBUG: the SDK loggers at INFO.
3. Some failures skipped `ABANDON`: the group's name from the event, the ARN in the guarded path, the malformed
   responses as handled errors.
4. A rejected `CONTINUE` deferred to a presumed duplicate: `ABANDON` and re-raise.
5. `ec2:CreateTags` and `ec2:DescribeTags` were unused: removed.
6. The time budget didn't fit the hook or the Lambda: the "Time budget" section. Aleks first approved a 600 s hook;
   that would replace every pool's ASG, so he chose to keep 300 s and shorten the SSM wait to 180 s.
7. `>= 1.5.1` in all three Lambdas.
8. CI doesn't run the migration test: for this PR, the local log from each head stands in (attached to SEC-46). The
   migration test moves into CI in its own PR, after the tests' runners are isolated by pool.

## Review of `e5190c8`

Two findings, neither `design:`. Aleks decided point 3 of finding 2 on SEC-46.

1. A minted token that isn't a non-empty string reached `token.encode()` in the sender and raised `AttributeError`,
   which skipped `ABANDON`: the Lambda raises `ValueError` for it, without the value.
2. The time budget wasn't enforced. infrahouse-core retries a GitHub call for minutes, and botocore an AWS call: each
   is now bounded at 10 s, with the deadline check before the mint (see "Time budget"). The receiver's 300 s wait
   started when Puppet reached it, which nothing ordered after the key request: Aleks chose to have puppet-code wait
   600 s (`--registration-token-wait 600`, exec timeout 720, inside the bootstrap hook's 1200 s), in its own
   puppet-code PR, released before PR 5 moves the pools. That is puppet-code#309 (issue #308), released as
   `0.1.0-1build339`; `docs/upgrading.md` requires it.

## Review of `03556d9`

Two `design:` findings. Aleks chose on SEC-46 to put the lifecycle token and the bounded client in infrahouse-core
first: infrahouse/infrahouse-core#185, released as 1.10.0.

1. A lifecycle write the Lambda stopped waiting for kept running, with botocore's retries, so a late `CONTINUE` could
   race the `ABANDON` after it; the hung-call test asserted before the hung call returned. Now each write goes to
   Auto Scaling once, scoped to the action's token, and the `ABANDON` after a failed `CONTINUE` settles the outcome
   (see `LifecycleAction` above). The escalation on SEC-46 said the Lambda would read the lifecycle state to tell
   whether `CONTINUE` took; it can't, because the bootstrap hook keeps the instance in `Pending:Wait`. The tests let
   each hung call end before they check the action's final outcome, with a `CONTINUE` that lands before the
   `ABANDON` and one that lands after it.
2. The instance's 600 s were counted from a guess, 60 s before the invocation; an event 240 s late could deliver at
   670 s. Now they count from the event's `time`, and the key request's wait leaves the delivery its time within
   them. Heartbeats and completions carry the event's `LifecycleActionToken`.

## Review of `da47186`

One `design:` finding, decided by Aleks on SEC-46.

1. After a failure, a runner GitHub lists was taken as another invocation's delivery, and the action was left to
   it. With no other invocation, it stayed pending until the hook's default `ABANDON` ended an instance whose runner
   registered: when the delivery ran and its result was lost, or when a warm-pool runner's first look at GitHub
   failed. Aleks chose `CONTINUE` with the event's token whenever GitHub lists the runner after a failure, and
   `ABANDON` if that `CONTINUE` fails. In a duplicate, the second completion is refused and that invocation raises:
   the alarm stays. The extra call after a failed delivery makes the reserve 250 s, and Aleks chose the minimum
   `allowed_drain_time` of 430 over keeping 420 without that `ABANDON`.

## Review of `22b8ddd`

One finding, in the fifth round, the agreed limit. Aleks chose on SEC-46 to fix it in a sixth.

1. The budget left nothing for the Lambda's own work between the calls: at 430, with every call at its limit, the
   fallback `ABANDON` ended at exactly 430 s, and 250 ms of work pushed it past the deadline. The hook's 300 s and
   the instance's wait had the same zero margin. Aleks chose a 5 s margin that keeps the 430 minimum, split into two
   halves of 2.5 s: one for the work up to the check before the mint, and one for the work after it, which the check
   requires at each deadline. The invocation keeps 255 s after the key request's send, and the instance's wait 225,
   so at 430 the key request waits up to 175 s. The slow-call test adds 250 ms of work before every call and
   requires time left at each deadline.

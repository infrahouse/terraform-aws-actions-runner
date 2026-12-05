# Integration tests: touch only the pool's own runners

## Why

Every test pool in the `infrahouse` org has the label `awesome`, and the tests find, delete and deregister runners by
it. Two integration runs at once (a local run and CI, or CI of two PRs) break each other, whatever their regions.

What happened on 2026-11-30 (PR #123): a local `test_module_migration[from-6.1.1]` in us-west-2 overlapped CI's
`test_module[token-noble-aws-6]` in us-east-1.

1. CI's `ensure_runners()` took the local run's runner as its seed (`runners[0]`), looked for its instance in us-east-1,
   and failed with `InvalidInstanceID.NotFound`.
2. CI's teardown deregistered every `awesome` runner in the org, the local run's included.
3. The local 6.1.1 instance, its runner gone, marked itself unhealthy and waited an hour in `Terminating:Wait`.
4. The migration test failed waiting for the 6.1.1 pool to settle, before its upgrade. On that path nothing destroys
   the runner stack (phase 1 applies with `destroy_after=False`), so the network fixture's destroy failed on the
   stack's Lambda ENIs, and the stack leaked: ASG, instances, Lambdas, VPC.

## The runner lookups

All in `tests/`, all by `awesome`:

| Where                                                    | What it does                                              |
|----------------------------------------------------------|-----------------------------------------------------------|
| `conftest.py` `ensure_runners()`                         | Seeds the ASG name from `runners[0]`                      |
| `conftest.py` `assert_no_inspector_exclusion_tag()`      | Same, from `runners[0]`                                   |
| `conftest.py` `assert_deregistration_token_deletes_runner()` | Deletes the first idle runner (`label="awesome"` default) |
| `test_module.py` teardown                                | Deregisters every runner                                  |
| `test_module_migration.py` teardown                      | Deregisters every runner                                  |

## The change

1. **Scope by the pool's `installation_id`.** The module labels each runner `installation_id:<uuid>`
   (`random_uuid.installation-id`), and its own Lambdas already scope by it: the deregistration sweep deregisters only
   runners with that label. The tests do the same.
   - New root output `installation_id`, passed through in `test_data/actions-runner/outputs.tf` and in
     `test_data/actions-runner-3/main.tf`. Not that fixture's `outputs.tf`: the migration test applies the old releases,
     which have no such output, from the same directory, and writes `main.tf` for each version, so `write_main_tf()`
     adds the pass-through for the current version only. The id has had the same address
     (`random_uuid.installation-id`) since 2.13.1, so the upgrade keeps it.
   - The migration test reads the id from phase 1's state (`module.actions-runner.random_uuid.installation-id`), since
     the old releases have no such output, before it looks up any runner. It then checks each instance in service is
     one of the pool's runners, and that phase 2's output is the same id: the new Lambdas manage the old runners only
     if it is. (Round 1 of the review; at first it read the label from the runners found by `instance_id:<id>`.)
   - The label is `f"installation_id:{...}"` in the two tests, not a new helper.
   - `ensure_runners()`, `assert_no_inspector_exclusion_tag()` and `assert_deregistration_token_deletes_runner()` take
     the pool's label (`installation_id:<uuid>`) as an argument, with no `awesome` default.
   - Both teardowns deregister only runners with that label, offline ones included.
   - Every runner lookup is among the pool's runners (`PoolRunners`, in `conftest.py`), never in the whole organization
     by another label such as `instance_id:<id>`. (Round 1.)
   - `extra_labels = ["awesome"]` stays in the fixtures. Finding runners by it was the only check that extra labels
     reach the runners, so `ensure_runners()` asserts that each runner in service carries `awesome`
     (`GitHubActionsRunner.labels`).
2. **The migration test destroys its runner stack when it fails before the upgrade's apply.**
   - The local-source `main.tf` is written right before phase 2's `terraform_apply`, not before the settle wait and the
     scale-in protection. Until then the directory still holds the old version's config, which matches `.terraform`.
   - Phase 1's `terraform_apply` and everything up to phase 2's run in `try`: phase 1 applies with
     `destroy_after=False`, so a failed phase-1 apply or check leaks the same way. On any exception, unless
     `keep_after`, it runs `terraform destroy` (pytest-infrahouse's `run_with_retries`, as `terraform_apply` does;
     0.24.1, the floor, has it) and re-raises.
   - After that destroy, it deregisters the pool's runners by the label. The destroy doesn't: the terminate hook
     depends on the ASG and goes first, and the deregistration Lambda goes with the stack. After the destroy, not
     before, so that a GitHub error can't leave the stack in place.
   - If phase 1 failed before it read the label, the label comes from the state (`terraform show -json`), read before
     the destroy. Phase 1's apply can fail after runners registered: the pool's instances bootstrap during the apply,
     and the id is in the launch template, so it is in state before any runner exists.
   - Once phase 2's `terraform_apply` is entered, its own `finally` destroys, as today.

   Round 1 of the review replaced the last bullet: see "Review of `d6fb3df`".

## Alternative to the new output

Give each run a unique label (`test-<hex>`) through `extra_labels`, and look up by it. No module change, but the test
fixtures' variables, the tfvars writers and the migration's `main.tf` writer all change, and the scoping wouldn't be the
one the module's Lambdas use. The output is the smaller change.

## Not in scope

- `make test` running one case at a time, and the order of integration runs across PRs: with the scoping above,
  overlapping runs no longer touch each other's runners.
- The 6.1.1 instance's `ExecStopPost` not completing the terminate hook when its runner is gone: old-version behaviour.

## Tests

- `make lint`; the plan-time tests (no AWS).
- CI's `test_module[token-noble-aws-6]`, alone in the org: the first run after this change still overlaps nothing.
- `test_module_migration[from-4.4.1]` locally, the oldest case that runs (3.0.3 is skipped), twice: as it is, and with
  a local-only `raise` after phase 1's apply and before phase 2's `terraform_apply`, to check the failure path destroys
  the stack and deregisters the pool's runners. The runs are recorded in the PR.

## Review of `d6fb3df`

Round 1 asked for changes (six findings). Finding 1 was a design question for Aleks.

1. **The label from the state first** (Aleks: yes). Phase 1 reads the id from the state right after its apply, then
   matches each instance in service among the pool's runners. No lookup in the whole organization by `instance_id:<id>`
   decides which runners the clean-up deletes.
2. **Lookups among the pool's runners.** `PoolRunners` lists the pool's runners once per check.
   - `ensure_runners()` seeds the ASG from an online runner of the pool, requires at least one instance, and matches
     each instance among the pool's runners, listed again after the refresh. An instance without an online runner of
     the pool is retried, not an `AttributeError`. `awesome` is checked on those matched runners.
   - `assert_deregistration_token_deletes_runner()` checks the deleted runner's id is gone from the pool's runners.
3. **One clean-up that owns the destroy** (`MigrationStack`, in the migration test). Both phases apply with
   `destroy_after=False`. Whatever stage the test reached, the clean-up runs once (not with `--keep-after`):
   1. If the switch to the local source didn't finish its init, put the old `main.tf` back and initialize it.
   2. Read the id from the state: phase 1 may have failed before the test read it, phase 2's apply before its output.
   3. Destroy.
   4. Delete the registration token secrets, by the outputs' prefixes.
   5. Deregister the runners of each label: phase 1's, phase 2's output (if the upgrade changed the id), the state's.

   Each step runs whether or not an earlier one failed. A failed step (Terraform, the file system, GitHub, AWS) is
   logged. If the test failed, the failure is noted on the test's error (`add_note`), and the test's error is re-raised.
   If it passed, the clean-up raises an `ExceptionGroup`. Any other error is a bug in the test, and stops the clean-up.
4. **The switch to the local source is guarded.** `main.tf` is replaced whole (`main.tf.new`, then renamed), so a
   failed write leaves the old one. The switch runs `terraform init` itself, inside the guard. Until that init
   succeeds, the clean-up destroys with the old `main.tf`.
5. **The runner sweep covers all of phase 2**, including an apply that fails before its output and a check before the
   runner checks. In `test_module`, the sweep runs whether or not the secret clean-up failed.
6. **Sweeps list, then delete.** A deletion while the organization's listing is paged through shifts later runners
   onto pages already read. A runner already gone (404) counts as deregistered.
7. **The secrets' prefix from the state too** (found after round 2 was posted, not by the review). Run 1's phase-1
   apply failed after two instances had registered: their registration token secrets were left, because the clean-up
   took the prefix only from an output. The clean-up's state read also takes `random_string.reg_token_suffix`, at the
   same address in every release the test upgrades from, and deletes `GH-reg-token-<suffix>-*`.

Checked with mocked GitHub, AWS and Terraform (not committed): each failure point in both phases cleans up once and
re-raises the test's error, the destroy runs with the `main.tf` the last init initialized, and other pools' runners
are never touched.

## Review of `0b9d2d5`

One finding: a phase-1 apply that fails before its output still leaves the registration token secrets, which is run
1's leak. The reviewer asked for the pool's exact prefix from the state before the destroy, and a check that a phase-1
failure deletes the pool's secrets and leaves another pool's alone.

1. `074b151` (item 7 above) takes the prefix from the state, in the clean-up's state read before the destroy.
2. The deletion matches `<prefix>-`, as the module's own IAM policies do (`<prefix>-*`), not the bare prefix. The
   suffix is 6 characters in every release, so the bare prefix didn't match another pool's secret either. With the
   `-`, that no longer depends on the length.

The mocked checks now list another pool's secret whose suffix starts with this pool's (`GH-reg-token-SFX2-…` beside
`GH-reg-token-SFX-…`). The pass and each failure point, phase 1's apply included, delete this pool's secret and leave
the other pool's. Against `074b151`'s bare-prefix match, 7 of those checks fail.

## Merge of `main` after #123 (`83e3e9e`), and round 4

Round 3 (`ad4fc8d`) was never reviewed. #123 merged first, so this branch merges `main` (no rebase) and asks for one
review of both.

1. **The conflict, `tests/test_module_migration.py`.** #123's SSM delivery checks stay, at the end of phase 2. Its
   `finally` clean-up goes: it deleted secrets by the bare output prefix and deregistered every runner labeled
   `awesome`. `MigrationStack.clean_up` does both for this pool only, on success and on failure. #123's `from-6.1.1`
   case, its `role_name` era and its instance role checks merge as they are.
2. **#123's lookups, scoped.** `PoolRegistrationChecks` (`tests/registration_delivery.py`) found a runner by
   `instance_id:<id>` across the organization, to wait for a resumed warm instance's runner and to list the warm
   pool's. It now takes the pool's `PoolRunners` instead of the organization's client, and looks the instance up among
   them. `test_module` and the migration test pass `PoolRunners(gha, label)`.
3. **Round 2's finding against 6.1.1.** Phase 1 of `from-6.1.1` applies 6.1.1, which still makes a
   `GH-reg-token-<suffix>-<instance id>` secret for each runner (its registration Lambda), with `reg_token_suffix` at
   the same address. So the clean-up's state read finds the prefix, and `<prefix>-*` is deleted, as for 4.4.1.
4. **Local runs, on the merge's head.** `from-6.1.1`, the case #123 added and the one whose phase 1 makes secrets
   under the SSM era's tests: the success path, and a forced failure in phase 1 before the test reads its outputs. The
   code between the phases is unchanged by the merge, so it gets no forced failure of its own.

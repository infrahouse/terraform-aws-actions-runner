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
   - The migration test reads the label from phase 1's runners (by `instance_id:<id>`), since the old releases have
     no such output, and checks that phase 2's output is the same id: the new Lambdas manage the old runners only if
     it is.
   - The label is `f"installation_id:{...}"` in the two tests, not a new helper.
   - `ensure_runners()`, `assert_no_inspector_exclusion_tag()` and `assert_deregistration_token_deletes_runner()` take
     the pool's label (`installation_id:<uuid>`) as an argument, with no `awesome` default.
   - Both teardowns deregister only runners with that label, offline ones included.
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

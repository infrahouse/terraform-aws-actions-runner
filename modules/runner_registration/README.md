# Runner Registration Module

This module handles the automatic registration of GitHub Actions self-hosted runners when they launch in the
Auto Scaling Group. It uses a Lambda function triggered by EC2 lifecycle hooks to register instances with your
GitHub organization before they start accepting workflow jobs.

## Overview

When an EC2 instance launches in the Auto Scaling Group:
1. An ASG lifecycle hook pauses the instance launch
2. EventBridge captures the lifecycle event and triggers this Lambda function
3. The Lambda function:
   - Gets a GitHub token: a classic token from Secrets Manager, or an installation token of the GitHub App, signed
     with the App key from Secrets Manager or through `kms:Sign`
   - If GitHub lists the instance's runner already (back from the warm pool), completes the lifecycle action and
     delivers nothing
   - Otherwise delivers a registration token to the instance over SSM, with infrahouse-core's
     `RegistrationTokenSender`: after a heartbeat, the instance makes a key in a ramfs and replies with its identity
     document signed by AWS; the Lambda verifies it, records another heartbeat, checks the instance is still
     `*Pending:Wait` and its runner still unlisted, then mints the token and writes it encrypted to that key. The
     token is never in a secret
   - Completes the lifecycle action, allowing the instance to continue launching; Puppet on the instance registers
     the runner with the delivered token

The module uses the [`infrahouse/lambda-monitored/aws`](https://registry.infrahouse.com/module/infrahouse/lambda-monitored/aws)
module for standardized monitoring and error alerting.

## Prerequisites

Before using this module, ensure you have:

1. **GitHub Credentials**: a GitHub Personal Access Token (classic) in AWS Secrets Manager, or a GitHub App whose
   private key is in a KMS key (`github_credentials.type = "kms"`) or in Secrets Manager (`"pem"`)
   - For GitHub App: the App must have the organization's Self-hosted runners permission, Read & Write. The Lambda's
     installation tokens get only that permission
   - See the main [terraform-aws-actions-runner](../../README.md) documentation for setup details

2. **VPC Configuration**:
   - Valid subnet IDs where Lambda will run (must have internet access or VPC endpoints for AWS services)
   - Security group IDs that allow outbound HTTPS traffic to GitHub API

3. **Email for Alerts**: At least one email address to receive Lambda error notifications
   (required for monitoring compliance)

## Key Features

- **Automated Dependency Management**: Uses `lambda-monitored` module for automatic Python dependency packaging
- **Built-in Monitoring**: An error alarm that fires on any failed registration, with SNS alerting
- **Long Timeout Support**: Default 15-minute timeout to handle slow registrations
- **Retry Prevention**: Automatic retries disabled to prevent consuming lifecycle hook timeout
- **Secure Credential Handling**: GitHub credentials retrieved at runtime; with `kms`, the Lambda can sign with the
  App key but can't read it
- **Registration token over SSM**: no secret is created, and the token, which exists only in the Lambda's memory, is
  encrypted to a key only the instance holds. The Lambda deletes a registration-token secret that an earlier module
  version left for an instance back from the warm pool

## Troubleshooting

### Lambda Timeout Errors

If you see timeout errors in CloudWatch Logs:
- Check VPC connectivity - Lambda must reach GitHub API (api.github.com)
- Verify security groups allow outbound HTTPS (port 443)
- Consider NAT Gateway or VPC endpoints for AWS services (Secrets Manager, EC2, SSM, Auto Scaling, and KMS with
  `kms`)

### Registration Failures

When the function can't get a GitHub token on the registration hook (for example `kms:Sign` is denied, KMS is
unreachable, or GitHub refuses the App's JWT), it completes the lifecycle action with `ABANDON` at once, so the ASG
replaces the instance, and the invocation fails, so the error alarm fires.

A failed delivery does the same: the SSM agent not online within 180 seconds, a reply whose identity document doesn't
verify, an instance no longer waiting in its launch hook, a failed SSM command, a call to Auto Scaling or GitHub that
takes more than 10 seconds, or too little time left to deliver and complete the hook before a deadline. One exception:
if GitHub lists the runner by then, the runner registered, so the function completes the action with `CONTINUE`
instead, and still fails. That happens when the delivery ran but its result was lost, or when another invocation for
the same lifecycle action delivered the token (EventBridge delivers at least once). Of two invocations for one action,
the one that completes it second fails too, and the error alarm fires, although the runner registered. The function's
timeout (`lambda_timeout`) must be 430 seconds or more.

If instances fail to register:
- Verify the GitHub credentials are valid (with `kms`, that the Lambda role may `kms:Sign` with the key)
- Check the GitHub App has the organization's Self-hosted runners permission, Read & Write
- Review CloudWatch Logs for detailed error messages
- Ensure the lifecycle hook timeout (default: 20 minutes) is longer than `lambda_timeout`

### Error Alerts

The `<asg-name>_registration-errors-immediate` alarm fires on any failed registration. The function runs only on
launch lifecycle events, which can be hours or days apart, so an error-rate alarm would have too few datapoints to
fire ([#91](https://github.com/infrahouse/terraform-aws-actions-runner/issues/91)). lambda-monitored sizes the
alarm's window from the function's timeout, so an error late in a long invocation still alarms.

If you receive an error alert:
- Check CloudWatch Logs for specific error patterns
- Verify GitHub API rate limits haven't been exceeded
- Review recent GitHub organization changes (renamed, archived, etc.)

## Related Documentation

- Main module: [terraform-aws-actions-runner](../../README.md)
- Monitoring module: [terraform-aws-lambda-monitored](https://registry.infrahouse.com/infrahouse/lambda-monitored/aws)
- Companion modules:
  - [runner_deregistration](../runner_deregistration/) - Cleans up runners when instances terminate
  - [record_metric](../record_metric/) - Records runner metrics to CloudWatch

---

<!-- BEGIN_TF_DOCS -->

## Requirements

| Name | Version |
|------|---------|
| <a name="requirement_terraform"></a> [terraform](#requirement\_terraform) | ~> 1.5 |
| <a name="requirement_aws"></a> [aws](#requirement\_aws) | >= 5.31, < 7.0 |

## Providers

| Name | Version |
|------|---------|
| <a name="provider_aws"></a> [aws](#provider\_aws) | >= 5.31, < 7.0 |

## Modules

| Name | Source | Version |
|------|--------|---------|
| <a name="module_lambda_monitored"></a> [lambda\_monitored](#module\_lambda\_monitored) | registry.infrahouse.com/infrahouse/lambda-monitored/aws | 2.2.1 |

## Resources

| Name | Type |
|------|------|
| [aws_cloudwatch_event_rule.scale](https://registry.terraform.io/providers/hashicorp/aws/latest/docs/resources/cloudwatch_event_rule) | resource |
| [aws_cloudwatch_event_target.scale-in-out](https://registry.terraform.io/providers/hashicorp/aws/latest/docs/resources/cloudwatch_event_target) | resource |
| [aws_iam_policy.runner_registration_permissions](https://registry.terraform.io/providers/hashicorp/aws/latest/docs/resources/iam_policy) | resource |
| [aws_lambda_permission.allow_cloudwatch_asg_lifecycle_hook](https://registry.terraform.io/providers/hashicorp/aws/latest/docs/resources/lambda_permission) | resource |
| [aws_caller_identity.current](https://registry.terraform.io/providers/hashicorp/aws/latest/docs/data-sources/caller_identity) | data source |
| [aws_iam_policy_document.runner_registration_permissions](https://registry.terraform.io/providers/hashicorp/aws/latest/docs/data-sources/iam_policy_document) | data source |
| [aws_region.current](https://registry.terraform.io/providers/hashicorp/aws/latest/docs/data-sources/region) | data source |

## Inputs

| Name | Description | Type | Default | Required |
|------|-------------|------|---------|:--------:|
| <a name="input_alarm_emails"></a> [alarm\_emails](#input\_alarm\_emails) | List of email addresses to receive alarm notifications for Lambda errors. At least one email is required for Lambda error monitoring. | `list(string)` | n/a | yes |
| <a name="input_architecture"></a> [architecture](#input\_architecture) | The CPU architecture for the Lambda function; valid values are `x86_64` or `arm64`. | `string` | `"x86_64"` | no |
| <a name="input_asg_name"></a> [asg\_name](#input\_asg\_name) | Autoscaling group name to assign this lambda to. | `string` | n/a | yes |
| <a name="input_cloudwatch_log_group_retention"></a> [cloudwatch\_log\_group\_retention](#input\_cloudwatch\_log\_group\_retention) | Number of days you want to retain log events in the log group. | `number` | `365` | no |
| <a name="input_github_app_id"></a> [github\_app\_id](#input\_github\_app\_id) | GitHub App that gives out GitHub tokens for Terraform. For instance, https://github.com/organizations/infrahouse/settings/apps/infrahouse-github-terraform | `string` | n/a | yes |
| <a name="input_github_credentials"></a> [github\_credentials](#input\_github\_credentials) | How the Lambda authenticates to GitHub. type "token": arn is a Secrets Manager secret with a classic GitHub token.<br/>type "pem": arn is a secret with the GitHub App's private key. type "kms": arn is a KMS key with the App's<br/>private key; the Lambda signs the App JWT with kms:Sign and can't read the key. | <pre>object(<br/>    {<br/>      type : string<br/>      arn : string<br/>    }<br/>  )</pre> | n/a | yes |
| <a name="input_github_org_name"></a> [github\_org\_name](#input\_github\_org\_name) | GitHub organization name. | `string` | n/a | yes |
| <a name="input_lambda_timeout"></a> [lambda\_timeout](#input\_lambda\_timeout) | Time in seconds to let lambda run. | `number` | `900` | no |
| <a name="input_python_version"></a> [python\_version](#input\_python\_version) | Python runtime for the Lambda function: python3.12 or python3.13. terraform-aws-lambda-monitored<br/>validates it, because only the Amazon Linux 2023 runtimes can load the manylinux\_2\_28 wheels it installs. | `string` | `"python3.12"` | no |
| <a name="input_registration_token_secret_prefix"></a> [registration\_token\_secret\_prefix](#input\_registration\_token\_secret\_prefix) | Deprecated, to be removed in a major version. The name prefix of the registration-token secrets that<br/>earlier versions of the module created. The Lambda deletes the leftover secret of an instance that comes<br/>back from the warm pool. | `string` | n/a | yes |
| <a name="input_role_name_prefix"></a> [role\_name\_prefix](#input\_role\_name\_prefix) | Name prefix for the Lambda execution role, passed to terraform-aws-lambda-monitored as role\_name\_prefix.<br/>It is used verbatim and Terraform appends a 26-character suffix, so end it with "-".<br/>1 to 38 characters from letters, digits and +=,.@\_-. | `string` | n/a | yes |
| <a name="input_security_group_ids"></a> [security\_group\_ids](#input\_security\_group\_ids) | List of security group ids where the lambda will be created. | `list(string)` | n/a | yes |
| <a name="input_subnet_ids"></a> [subnet\_ids](#input\_subnet\_ids) | List of subnet ids where the actions runner instances will be created. | `list(string)` | n/a | yes |
| <a name="input_tags"></a> [tags](#input\_tags) | A map of tags to assign to resources. | `map(string)` | `{}` | no |

## Outputs

| Name | Description |
|------|-------------|
| <a name="output_lambda_name"></a> [lambda\_name](#output\_lambda\_name) | Lambda function name that (de)registers runners |
<!-- END_TF_DOCS -->

variable "allowed_drain_time" {
  description = <<-EOT
    The timeout, in seconds, of the registration and deregistration Lambdas. At most 900.
    The registration Lambda delivers each new runner's registration token over SSM: it keeps 255 seconds
    for the delivery and waits the rest, up to 180, for the instance's SSM agent. Set 430 or more, a wait of
    175 seconds, or new runners may fail to register.
  EOT
  type        = number
  default     = 900
}

variable "ami_id" {
  description = <<-EOT
    AMI id for EC2 instances. By default, latest Ubuntu var.ubuntu_codename.
    Required with enable_runnerd: a runnerd host boots its image by ID (the image with the slots, SEC-93), never one
    the module looks up.
  EOT
  type        = string
  default     = null
}

variable "architecture" {
  description = "The CPU architecture for the Lambda function; valid values are `x86_64` or `arm64`."
  type        = string
  default     = "x86_64"

  validation {
    condition     = contains(["x86_64", "arm64"], var.architecture)
    error_message = "The architecture must be either 'x86_64' or 'arm64'."
  }
}

variable "asg_min_size" {
  description = "Minimal number of EC2 instances in the ASG. By default, the number of subnets."
  type        = number
  default     = null
}

variable "asg_max_size" {
  description = "Maximum number of EC2 instances in the ASG. By default, the number of subnets plus one."
  type        = number
  default     = null
}

variable "autoscaling_step" {
  description = "How many instances to add or remove when the autoscaling policy is triggered."
  type        = number
  default     = 1
}

variable "autoscaling_scaleout_evaluation_period" {
  description = "The duration, in seconds, that the autoscaling policy will evaluate the scaling conditions before executing a scale-out action. This period helps to prevent unnecessary scaling by allowing time for metrics to stabilize after fluctuations. Default value is 60 seconds."
  type        = number
  default     = 60
}

variable "cloudwatch_log_group_retention" {
  description = "Number of days you want to retain log events in the log group."
  type        = number
  default     = 365
}

variable "alarm_emails" {
  description = "List of email addresses to receive alarm notifications for Lambda function errors. At least one email is required for Lambda error monitoring."
  type        = list(string)
  validation {
    condition     = length(var.alarm_emails) > 0
    error_message = "At least one alarm email address must be provided for monitoring compliance"
  }
}

variable "error_rate_threshold" {
  description = <<-EOT
    Error rate threshold percentage for the runner_deregistration and record_metric Lambda error alarms.
    They alert when the error rate exceeds this percentage. The runner_registration alarm fires on any error
    and doesn't use it.
  EOT
  type        = number
  default     = 10.0
  validation {
    condition     = var.error_rate_threshold > 0 && var.error_rate_threshold <= 100
    error_message = "error_rate_threshold must be between 0 and 100"
  }
}

variable "enable_runnerd" {
  description = <<-EOT
    Launch runnerd hosts instead of one runner per instance (SEC-95). A host runs infrahouse/runnerd, which gives
    every job its own VM, restored from a snapshot, in one of the host's slots, and registers the slots' runners
    itself. The group is a fixed number of hosts on Spot, with nested virtualization, booting ami_id, and the host's
    role may sign the GitHub App's JWT with github_app_kms_key_arn. Off by default: the module then creates what it
    always has. See docs/runnerd.md.
  EOT
  type        = bool
  default     = false
  nullable    = false
}

variable "runnerd" {
  description = <<-EOT
    The runnerd hosts, when enable_runnerd is true; ignored otherwise.
    - hosts: how many hosts the group keeps in service, a fixed size.
    - slots, slot_vcpus, slot_memory_gb: how many slots a host runs, and each slot's vCPUs and memory in GiB. The
      host's image must have that many slots built in (SEC-93). Every instance type must have slot_vcpus vCPUs or
      more, and memory for all the slots plus 2 GiB for the host itself: slots may share vCPUs, not memory.
    - extra_instance_types: instance types besides instance_type that the group may launch on Spot, for more Spot
      capacity. Each must have nested virtualization and fit the slots, as instance_type must.
  EOT
  type = object({
    hosts                = optional(number, 1)
    slots                = optional(number, 3)
    slot_vcpus           = optional(number, 2)
    slot_memory_gb       = optional(number, 4)
    extra_instance_types = optional(list(string), [])
  })
  default  = {}
  nullable = false

  validation {
    condition = alltrue([
      for value in [var.runnerd.hosts, var.runnerd.slots, var.runnerd.slot_vcpus, var.runnerd.slot_memory_gb] :
      value >= 1 && floor(value) == value
    ])
    error_message = <<-EOT
      runnerd's hosts, slots, slot_vcpus and slot_memory_gb must be whole numbers of 1 or more.
      Got: hosts ${var.runnerd.hosts}, slots ${var.runnerd.slots}, slot_vcpus ${var.runnerd.slot_vcpus},
      slot_memory_gb ${var.runnerd.slot_memory_gb}.
    EOT
  }
}

variable "environment" {
  description = "Environment name. Passed on as a puppet fact."
  type        = string
}

variable "extra_files" {
  description = "Additional files to create on an instance."
  type = list(
    object(
      {
        content     = string
        path        = string
        permissions = string
      }
    )
  )
  default = []
}

variable "extra_instance_profile_permissions" {
  description = "A JSON with a permissions policy document. The policy will be attached to the ASG instance profile."
  type        = string
  default     = null
}

variable "extra_labels" {
  description = "A list of strings to be added as actions runner labels."
  type        = list(string)
  default     = []
}

variable "extra_policies" {
  description = "A map of additional policy ARNs to attach to the instance role."
  type        = map(string)
  default     = {}
}

variable "extra_repos" {
  description = "Additional APT repositories to configure on an instance."
  type = map(
    object(
      {
        source   = string
        key      = string
        machine  = optional(string)
        authFrom = optional(string)
        priority = optional(number)
      }
    )
  )
  default = {}
}

variable "idle_runners_target_count" {
  description = "How many idle runners to aim for in the autoscaling policy."
  type        = number
  default     = 1
}

variable "instance_type" {
  description = "EC2 Instance type"
  type        = string
  default     = "t3a.micro"
}

variable "gzip_userdata" {
  description = <<-EOT
    Whether to compress user data. Enable if user data exceeds the EC2 16 KB limit (base64-encoded).
    A runnerd pool's (enable_runnerd) is always compressed.
  EOT
  type        = bool
  default     = false
}

variable "github_token_secret_arn" {
  description = <<-EOT
    ARN of a Secrets Manager secret that stores a classic GitHub token with the admin:org scope.
    The Lambdas read it and call GitHub with it.
    Set exactly one GitHub credential: github_token_secret_arn, github_app_kms_key_arn (recommended) or
    github_app_pem_secret_arn. For backward compatibility, the token may be set together with
    github_app_pem_secret_arn; the token is then used and the PEM is ignored.
  EOT
  type        = string
  default     = null
}

variable "github_app_id" {
  description = <<-EOT
    ID of the GitHub App the Lambdas authenticate as, from the App's settings page. Required with
    github_app_kms_key_arn, and with github_app_pem_secret_arn unless github_token_secret_arn is set.
    For instance, https://github.com/organizations/infrahouse/settings/apps/infrahouse-github-terraform
  EOT
  type        = number
  default     = null
}

variable "github_app_kms_key_arn" {
  description = <<-EOT
    ARN of a KMS key that holds the GitHub App's private key: an RSA_2048 SIGN_VERIFY key with key material
    imported from the App key (see "GitHub App key in KMS" in the README). The key can't be exported: the Lambdas
    sign the App JWT with kms:Sign and get installation tokens with only the permissions each one needs.
    This is the recommended way to authenticate as a GitHub App. Requires github_app_id, and can't be combined with
    github_token_secret_arn or github_app_pem_secret_arn. A key ARN only, not an alias ARN or a key ID.
  EOT
  type        = string
  default     = null

  validation {
    # A key ID is a UUID, or mrk- and 32 hex digits for a multi-Region key.
    condition = var.github_app_kms_key_arn == null ? true : can(regex(
      join("", [
        "^arn:aws[a-z-]*:kms:[a-z0-9-]+:[0-9]{12}:key/",
        "(mrk-[0-9a-f]{32}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$",
      ]),
      var.github_app_kms_key_arn
    ))
    error_message = <<-EOT
      github_app_kms_key_arn must be a KMS key ARN, arn:<partition>:kms:<region>:<account>:key/<key ID>.
      An alias ARN or a bare key ID doesn't work: the Lambdas' kms:Sign permission is granted on the key ARN.
      Get it with: aws kms describe-key --key-id <alias or ID> --query KeyMetadata.Arn
      Got: ${jsonencode(var.github_app_kms_key_arn)}
    EOT
  }
}

variable "github_app_pem_secret_arn" {
  description = <<-EOT
    ARN of a Secrets Manager secret that stores the GitHub App's private key (PEM). The Lambdas read the key and
    sign the App JWT with it, so whoever can read the secret can copy the key. Prefer github_app_kms_key_arn.
    Requires github_app_id. For backward compatibility, it may be set together with github_token_secret_arn;
    the token is then used and the PEM is ignored. Can't be combined with github_app_kms_key_arn.
  EOT
  type        = string
  default     = null
}

variable "github_org_name" {
  description = "GitHub organization name."
  type        = string
}

variable "keypair_name" {
  description = "SSH key pair name that will be added to the actions runner instance. By default, create and use a new SSH keypair."
  type        = string
  default     = null
}

variable "max_instance_lifetime_days" {
  description = "The maximum amount of time, in _days_, that an instance can be in service, values must be either equal to 0 or between 1 and 365 days."
  type        = number
  default     = 30

  validation {
    condition     = var.max_instance_lifetime_days == 0 || (var.max_instance_lifetime_days >= 1 && var.max_instance_lifetime_days <= 365)
    error_message = "The max_instance_lifetime_days must be either 0 or between 1 and 365 days."
  }
}

variable "on_demand_base_capacity" {
  description = "If specified, the ASG will request spot instances and this will be the minimal number of on-demand instances. Also, warm pool will be disabled."
  type        = number
  default     = null
}

variable "packages" {
  description = "List of packages to install when the instances bootstraps."
  type        = list(string)
  default     = []
}

variable "post_runcmd" {
  description = "Commands to run after runcmd"
  type        = list(string)
  default     = []
}

variable "puppet_debug_logging" {
  description = "Enable debug logging if true."
  type        = bool
  default     = false
}

variable "puppet_environmentpath" {
  description = "A path for directory environments."
  type        = string
  default     = "{root_directory}/environments"
}

variable "puppet_hiera_config_path" {
  description = "Path to hiera configuration file."
  type        = string
  default     = "{root_directory}/environments/{environment}/hiera.yaml"
}

variable "puppet_manifest" {
  description = "Path to puppet manifest. By default ih-puppet will apply {root_directory}/environments/{environment}/manifests/site.pp."
  type        = string
  default     = null
}

variable "puppet_module_path" {
  description = "Path to common puppet modules."
  type        = string
  default     = "{root_directory}/environments/{environment}/modules:{root_directory}/modules"
}

variable "puppet_root_directory" {
  description = "Path where the puppet code is hosted."
  type        = string
  default     = "/opt/puppet-code"
}

variable "python_version" {
  description = <<-EOT
    Python runtime for the module's Lambda functions: python3.12 or python3.13.
    terraform-aws-lambda-monitored packages manylinux_2_28 wheels, which only the Amazon Linux 2023
    runtimes can load, so earlier runtimes (python3.11 and older, Amazon Linux 2) are not supported.
    See https://docs.aws.amazon.com/lambda/latest/dg/lambda-runtimes.html
  EOT
  type        = string
  default     = "python3.12"

  validation {
    condition     = contains(["python3.12", "python3.13"], var.python_version)
    error_message = <<-EOT
      python_version must be python3.12 or python3.13. Got ${jsonencode(var.python_version)}.
      Only the Amazon Linux 2023 runtimes can load the manylinux_2_28 wheels terraform-aws-lambda-monitored installs.
    EOT
  }
}

variable "root_volume_size" {
  description = "Root volume size in EC2 instance in Gigabytes"
  type        = number
  default     = 30
}

variable "alarm_topic_arns" {
  description = "List of existing SNS topic ARNs to fan alarm notifications out to (e.g. PagerDuty, Slack, shared org topics). The module always creates its own topic for alarm_emails; this list is additive."
  type        = list(string)
  default     = []
}

variable "subnet_ids" {
  description = "List of subnet ids where the actions runner instances will be created."
  type        = list(string)
}

variable "lambda_subnet_ids" {
  description = <<-EOT
    List of subnet IDs where the Lambda functions (runner_registration, runner_deregistration, record_metric) will run.

    REQUIREMENTS: The subnets MUST have either:
    - NAT Gateway/Instance for internet access to AWS services, OR
    - VPC Endpoints for: SSM, Secrets Manager, EC2, AutoScaling, CloudWatch

    The Lambda functions need VPC networking to:
    - Send SSM commands to EC2 instances (deliver the registration token, stop the actions-runner service)
    - Access Secrets Manager (GitHub credentials, and deleting registration-token secrets earlier versions left)
    - Call EC2/AutoScaling APIs (describe instances, complete lifecycle actions)
    - Publish CloudWatch metrics

    If not specified, defaults to var.subnet_ids (runner instance subnets).

    WARNING: Lambda functions will fail if subnets lack internet/AWS service access.
  EOT
  type        = list(string)
  default     = null
}

variable "tags" {
  description = "A map of tags to add to resources."
  type        = map(string)
  default     = {}
}
variable "ubuntu_codename" {
  description = "Ubuntu version to use for the actions runner."
  type        = string
  default     = "noble"
}

variable "warm_pool_min_size" {
  description = "How many instances to keep in the warm pool. By default, as many as idle runners count target plus one."
  type        = number
  default     = null
}

variable "warm_pool_max_size" {
  description = "Max allowed number of instances in the warm pool. By default, same as asg_max_size."
  type        = number
  default     = null
}

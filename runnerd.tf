# runnerd mode (SEC-95): runnerd hosts instead of one runner per instance. A host runs infrahouse/runnerd, which gives
# every job its own VM in one of the host's slots and registers the slots' runners itself, with an installation token
# of the GitHub App whose JWT the host signs in KMS. See docs/runnerd.md.
#
# The mode-off pool's pieces that a host doesn't need get count = 0 here (main.tf, registration.tf, autoscaling.tf,
# cloudwatch.tf, security_group.tf), and moved.tf keeps their addresses for a pool with the mode off.

locals {
  # The inputs that only a pool with the mode off reads, set to anything but their defaults. A runnerd pool refuses
  # them rather than ignore them, so a caller isn't misled. Terraform lists a map's keys in lexical order.
  runnerd_mode_off_inputs_set = [
    for name, is_set in {
      allowed_drain_time                     = var.allowed_drain_time != 900
      asg_max_size                           = var.asg_max_size != null
      asg_min_size                           = var.asg_min_size != null
      autoscaling_scaleout_evaluation_period = var.autoscaling_scaleout_evaluation_period != 60
      autoscaling_step                       = var.autoscaling_step != 1
      idle_runners_target_count              = var.idle_runners_target_count != 1
      keypair_name                           = var.keypair_name != null
      lambda_subnet_ids                      = var.lambda_subnet_ids != null
      on_demand_base_capacity                = var.on_demand_base_capacity != null
      root_volume_size                       = var.root_volume_size != 30
      warm_pool_max_size                     = var.warm_pool_max_size != null
      warm_pool_min_size                     = var.warm_pool_min_size != null
    } : name if is_set
  ]
  # 8.0.x's names in runnerd that are set, each with what to write instead.
  runnerd_old_inputs_set = [
    for name, instead in {
      hosts          = "the module works out the hosts. Set runnerd.runners, the pool's runners in all."
      slot_memory_gb = "it is runnerd.runner_memory_gb now."
      slot_vcpus     = "it is runnerd.runner_vcpus now."
      slots          = "set runnerd.runners, the pool's runners in all: the module works out how many a host has."
    } : "runnerd.${name}: ${instead}" if var.runnerd[name] != null
  ]
  # APT repositories whose credentials cloud-init reads from a secret: the host's role can't read one.
  runnerd_apt_auth_repos = [for name, repo in var.extra_repos : name if repo.authFrom != null]

  # The numbers of runnerd, for the arithmetic below. Terraform works that out with the mode off too, and beside the
  # check that refuses a number under 1 (terraform_data.runnerd), so here such a number is 1, not a division by zero.
  runnerd_numbers = {
    for name in ["runners", "runner_vcpus", "runner_memory_gb", "runner_disk_gb"] : name => max(1, var.runnerd[name])
  }
  # The memory one runner needs, in MiB.
  runnerd_runner_memory_mib = local.runnerd_numbers.runner_memory_gb * 1024
  # How many runners fit on a host of each type the group may launch, from what EC2 reports of the type. The memory
  # isn't shared, and the host keeps its own. The vCPUs are shared.
  runnerd_runners_fit = {
    for name, type in data.aws_ec2_instance_type.runnerd : name => min(
      floor((type.memory_size - local.runnerd_host_memory_reserve_mib) / local.runnerd_runner_memory_mib),
      floor(local.runnerd_runner_vcpus_per_host_vcpu * type.default_vcpus / local.runnerd_numbers.runner_vcpus),
    )
  }
  # Every host of the group gets the same configuration, so the type that fits the fewest counts. A host never has
  # more than the pool's runners, which also gives min() a number with the mode off, when no type is read. At least 1:
  # a type that fits none fails the plan at its own check below, not here at a division by zero.
  runnerd_runners_fit_on_a_host = max(
    1, min(concat(values(local.runnerd_runners_fit), [local.runnerd_numbers.runners])...)
  )
  runnerd_hosts = ceil(local.runnerd_numbers.runners / local.runnerd_runners_fit_on_a_host)
  # The runners are spread evenly, so the pool can have a few more than runnerd.runners, never fewer.
  runnerd_runners_per_host = ceil(local.runnerd_numbers.runners / local.runnerd_hosts)
  # The image's own root volume, in GB: a launch template can't ask for a smaller one.
  runnerd_image_volume_gb = max(concat([0], [
    for mapping in data.aws_ami.selected.block_device_mappings : try(tonumber(mapping.ebs.volume_size), 0)
    if mapping.device_name == data.aws_ami.selected.root_device_name
  ])...)
  runnerd_root_volume_gb = max(
    local.runnerd_host_disk_gb + local.runnerd_runners_per_host * (
      local.runnerd_numbers.runner_disk_gb + local.runnerd_runner_disk_beside_gb
    ),
    local.runnerd_image_volume_gb,
  )

  # The forms of what a job finds in its VM, as runnerd checks them when it reads its config: CONTENTS_* in its
  # runnerd.py, and "Slot contents" in its README. A value that runnerd would refuse fails the plan here: on a host it
  # would only show as a host that never gets ready. No form lets in whitespace, a quote, ;, $, a backtick, a
  # parenthesis or a leading -. Terraform's $ is the end of the text, never the place before a last line feed.
  runnerd_content_forms = {
    # Not ending in -, which apt-get install reads as a package to remove.
    package = {
      pattern = "^[a-z0-9][a-z0-9+.-]*[a-z0-9+.]$"
      what    = "a Debian package name: two or more of a-z, 0-9, + - and ., a letter or digit first, no - last"
    }
    # [registry[:port]/]path[:tag][@sha256:digest], as Docker's reference grammar has it.
    image = {
      pattern = join("", [
        "^(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*(?::[0-9]+)?/)?",
        "[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*(?:/[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*)*",
        "(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?(?:@sha256:[0-9a-f]{64})?$",
      ])
      what = "an image as docker pull takes it: a name, with a registry, a tag or a sha256 digest if need be"
    }
    # It names the repository's keyring and its source in the VM.
    name = {
      pattern = "^[a-z0-9][a-z0-9-]{0,62}$"
      what    = "a repository's name: a-z, 0-9 and -, 63 at most, a letter or digit first"
    }
    # No user, query or fragment.
    url = {
      pattern = "^https://[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?(?::[0-9]{1,5})?(?:/[A-Za-z0-9._~+/-]*)?$"
      what = join("", [
        "an https URL: a host, a port if need be, and a path of letters, digits and ._~+/-, without a user, a ",
        "query or a fragment",
      ])
    }
    word = {
      pattern = "^[A-Za-z0-9][A-Za-z0-9._-]*$"
      what    = "a suite or a component: letters, digits and ._-, a letter or digit first"
    }
    # runnerd reads it in either case, and writes it in uppercase.
    fingerprint = {
      pattern = "^(?:[0-9A-Fa-f]{40}|[0-9A-Fa-f]{64})$"
      what    = "a key's full fingerprint: 40 hex digits, or 64 for the newer keys, without spaces"
    }
  }
  # runnerd's longest image.
  runnerd_image_length = 255
  # A repository's strings, by key, with the form of each. With components, a list of words, they are its keys: runnerd
  # needs them all, and takes no other.
  runnerd_repository_strings = {
    name            = "name"
    url             = "url"
    suite           = "word"
    key_url         = "url"
    key_fingerprint = "fingerprint"
  }
  runnerd_repository_keys = concat(keys(local.runnerd_repository_strings), ["components"])

  # The contents as the caller wrote them. Their type is any (variables.tf), so that the plan sees what runnerd would:
  # for a list(string) Terraform turns a number into a string, and for a list(object) it drops a key that the object
  # type doesn't name, both without a word. Every value is carried here as its JSON, whose first character is its
  # type: values of different types in one expression would be turned into one type again.
  runnerd_contents_inputs = ["runner_packages", "runner_apt_repositories", "runner_prepull_images"]
  runnerd_contents_not_lists = [
    for input in local.runnerd_contents_inputs : input if !startswith(jsonencode(var.runnerd[input]), "[")
  ]
  # Nothing of an input that isn't a list, which is refused below for that.
  runnerd_contents_items = {
    for input in local.runnerd_contents_inputs : input => try(
      [
        for value in var.runnerd[input] : jsonencode(value) if !contains(local.runnerd_contents_not_lists, input)
      ],
      [],
    )
  }
  # Each repository that is an object: where it is, its values by key, and its components, none if they aren't a list.
  # What isn't an object is refused below.
  runnerd_repositories = [
    for index, repository in local.runnerd_contents_items.runner_apt_repositories : {
      where  = "runnerd.runner_apt_repositories[${index}]"
      values = { for key, value in jsondecode(repository) : key => jsonencode(value) }
      components = try(
        [
          for component in jsondecode(repository).components : jsonencode(component)
          if startswith(jsonencode(jsondecode(repository).components), "[")
        ],
        [],
      )
      missing = sort(setsubtract(local.runnerd_repository_keys, keys(jsondecode(repository))))
      unknown = sort(setsubtract(keys(jsondecode(repository)), local.runnerd_repository_keys))
    } if startswith(repository, "{")
  ]
  # Every value of the contents that must be a string of a form, with where it is.
  runnerd_contents = concat(
    [
      for index, value in local.runnerd_contents_items.runner_packages :
      { where = "runnerd.runner_packages[${index}]", value = value, form = "package" }
    ],
    [
      for index, value in local.runnerd_contents_items.runner_prepull_images :
      { where = "runnerd.runner_prepull_images[${index}]", value = value, form = "image" }
    ],
    flatten([
      for repository in local.runnerd_repositories : [
        for key, form in local.runnerd_repository_strings :
        { where = "${repository.where}.${key}", value = repository.values[key], form = form }
        if !contains(repository.missing, key)
      ]
    ]),
    flatten([
      for repository in local.runnerd_repositories : [
        for index, component in repository.components :
        { where = "${repository.where}.components[${index}]", value = component, form = "word" }
      ]
    ]),
  )
  # The name of each repository that has one, as JSON, with where the repository is.
  runnerd_repository_names = [
    for repository in local.runnerd_repositories : { where = repository.where, name = repository.values.name }
    if !contains(repository.missing, "name")
  ]
  # What the plan refuses of the contents: where it is, as an expression of the caller's own, and the rule it breaks.
  # Never the value: it can hold a password, as a private repository's URL does, and a plan's output goes to CI logs
  # and pull request comments. An unknown key is named, without its value.
  runnerd_contents_refused = concat(
    [for input in local.runnerd_contents_not_lists : "runnerd.${input} must be a list."],
    [
      for item in local.runnerd_contents : "${item.where} isn't a string." if !startswith(item.value, "\"")
    ],
    [
      for item in local.runnerd_contents : "${item.where} isn't ${local.runnerd_content_forms[item.form].what}."
      if startswith(item.value, "\"")
      && !can(regex(local.runnerd_content_forms[item.form].pattern, jsondecode(item.value)))
    ],
    [
      for item in local.runnerd_contents : "${item.where} is over ${local.runnerd_image_length} characters."
      if item.form == "image" && startswith(item.value, "\"")
      && try(length(jsondecode(item.value)) > local.runnerd_image_length, false)
    ],
    [
      for index, repository in local.runnerd_contents_items.runner_apt_repositories : join("", [
        "runnerd.runner_apt_repositories[${index}] isn't a repository, an object with ",
        "${join(", ", sort(local.runnerd_repository_keys))}.",
      ]) if !startswith(repository, "{")
    ],
    [
      for repository in local.runnerd_repositories : "${repository.where} lacks ${join(", ", repository.missing)}."
      if length(repository.missing) > 0
    ],
    [
      for repository in local.runnerd_repositories :
      "${repository.where} has ${join(", ", repository.unknown)}, which runnerd doesn't take."
      if length(repository.unknown) > 0
    ],
    [
      for repository in local.runnerd_repositories :
      "${repository.where}.components must be a list of one or more."
      if length(repository.components) == 0 && !contains(repository.missing, "components")
    ],
    [
      for index, repository in local.runnerd_repository_names :
      "${repository.where}.name is an earlier repository's name too."
      if contains([for earlier in slice(local.runnerd_repository_names, 0, index) : earlier.name], repository.name)
    ],
  )

  # The instances' role and profile: instance-profile's with the mode off, runnerd.tf's in runnerd mode. The mode-off
  # side names instance [0], not module.instance-profile[*]: a splat depends on the whole module, its policy too, which
  # depends on the group's name, and so on the launch template that reads this: a cycle. Terraform reports only the
  # chosen side's errors, so [0] of no instance in runnerd mode is no error.
  instance_profile_arn = (
    var.enable_runnerd
    ? one(aws_iam_instance_profile.runnerd[*].arn)
    : module.instance-profile[0].instance_profile_arn
  )
  instance_role_arn = (
    var.enable_runnerd ? one(aws_iam_role.runnerd[*].arn) : module.instance-profile[0].instance_role_arn
  )
  instance_role_name_created = (
    var.enable_runnerd ? one(aws_iam_role.runnerd[*].name) : module.instance-profile[0].instance_role_name
  )
}

# The rules of the mode's inputs, checked at plan. Like terraform_data.github_credentials, preconditions: a variable
# validation that reads another variable needs Terraform 1.9, and one that doesn't would refuse the input of a pool
# with the mode off, which ignores it.
resource "terraform_data" "runnerd" {
  count = var.enable_runnerd ? 1 : 0

  lifecycle {
    precondition {
      condition     = length(local.runnerd_old_inputs_set) == 0
      error_message = <<-EOT
        runnerd has inputs that 8.0.x took and this version doesn't:
        ${join("\n", local.runnerd_old_inputs_set)}
        You say what a runner is and how many there are (runners, runner_vcpus, runner_memory_gb, runner_disk_gb), and
        the module works out the hosts: see "Upgrading to 9.0.0" in docs/upgrading.md.
      EOT
    }
    precondition {
      # The arithmetic's number is another one where the caller's is under 1.
      condition = alltrue([
        for name, number in local.runnerd_numbers : var.runnerd[name] == number && floor(number) == number
      ])
      error_message = <<-EOT
        runnerd's runners, runner_vcpus, runner_memory_gb and runner_disk_gb must be whole numbers of 1 or more.
        Got: runners ${var.runnerd.runners}, runner_vcpus ${var.runnerd.runner_vcpus},
        runner_memory_gb ${var.runnerd.runner_memory_gb}, runner_disk_gb ${var.runnerd.runner_disk_gb}.
      EOT
    }
    precondition {
      condition     = length(local.runnerd_contents_refused) == 0
      error_message = <<-EOT
        runnerd would refuse these contents of a runner's VM, and a host would never get ready:
        ${join("\n", local.runnerd_contents_refused)}
        The values aren't shown, because one can hold a password.
        See "Slot contents" in runnerd's README: https://github.com/infrahouse/runnerd#slot-contents
      EOT
    }
    precondition {
      condition = (
        var.github_app_kms_key_arn != null && var.github_app_id != null
        && var.github_token_secret_arn == null && var.github_app_pem_secret_arn == null
      )
      error_message = <<-EOT
        enable_runnerd needs github_app_kms_key_arn and github_app_id, and no other GitHub credential: the host
        signs the GitHub App's JWT in KMS, and its role may read no secret. Remove github_token_secret_arn and
        github_app_pem_secret_arn, and set github_app_kms_key_arn and github_app_id.
      EOT
    }
    precondition {
      condition     = length(local.runnerd_mode_off_inputs_set) == 0
      error_message = <<-EOT
        These inputs are set, but only a pool with runnerd mode off reads them:
        ${join(", ", local.runnerd_mode_off_inputs_set)}.
        Remove them: a runnerd pool's group keeps the hosts that the module works out, on Spot, with no warm pool, no
        scaling on idle runners, no SSH key and no registration Lambdas. A host's root volume comes from its runners
        and runnerd.runner_disk_gb.
      EOT
    }
    precondition {
      condition = (
        (var.extra_policies == null ? true : length(var.extra_policies) == 0)
        && var.extra_instance_profile_permissions == null
      )
      error_message = <<-EOT
        enable_runnerd takes no extra_policies or extra_instance_profile_permissions. The host's role may sign as the
        GitHub App that controls the organization's runners; it has that, its own group's lifecycle actions, the
        pool's slot image bucket, writing to the pool's log group and SSM, and nothing else, so a grant can't widen
        what a host that runs every repository's jobs holds.
        Remove both inputs.
      EOT
    }
    precondition {
      condition     = length(local.runnerd_apt_auth_repos) == 0
      error_message = <<-EOT
        extra_repos ${join(", ", local.runnerd_apt_auth_repos)}:
        authFrom reads a secret, and the runnerd host's role can't read one. Use a repository without credentials.
      EOT
    }
  }
}

# Every instance type the group may launch must have nested virtualization and room for one runner: the module checks
# the types, it doesn't choose them. EC2 reports the feature per type, so the plan tells; the provider gives it as
# supported_cpu_features. What EC2 reports of the types' vCPUs and memory is also what sizes the hosts (above).
data "aws_ec2_instance_type" "runnerd" {
  for_each      = var.enable_runnerd ? toset(local.runnerd_instance_types) : toset([])
  instance_type = each.key

  lifecycle {
    postcondition {
      condition     = try(contains(self.supported_cpu_features, "nested-virtualization"), false)
      error_message = <<-EOT
        Instance type ${self.instance_type} has no nested virtualization, which a runnerd host needs for its runners'
        VMs.
        EC2 reports it per type (DescribeInstanceTypes: ProcessorInfo.SupportedFeatures, "nested-virtualization").
        Pick a type that has it, e.g. of the m7i, m7i-flex, c7i, r7i, m8i or c8i families; see docs/runnerd.md.
      EOT
    }
    # The runners don't share memory, and the host keeps its own.
    postcondition {
      condition     = self.memory_size >= local.runnerd_runner_memory_mib + local.runnerd_host_memory_reserve_mib
      error_message = <<-EOT
        Instance type ${self.instance_type} lacks the memory for one runner: it has ${self.memory_size} MiB, and a
        runner's ${var.runnerd.runner_memory_gb} GiB (runnerd.runner_memory_gb) with the host's own
        ${local.runnerd_host_memory_reserve_mib} MiB need
        ${local.runnerd_runner_memory_mib + local.runnerd_host_memory_reserve_mib} MiB.
        Pick a type with more memory, or a smaller runnerd.runner_memory_gb.
      EOT
    }
    # The runners share the host's vCPUs, but no runner can have more than the host.
    postcondition {
      condition     = self.default_vcpus >= var.runnerd.runner_vcpus
      error_message = <<-EOT
        Instance type ${self.instance_type} lacks the vCPUs for one runner: it has ${self.default_vcpus} vCPUs, and a
        runner has ${var.runnerd.runner_vcpus} (runnerd.runner_vcpus).
        Pick a type with more vCPUs, or a smaller runnerd.runner_vcpus.
      EOT
    }
  }
}

# The host's role: sign the GitHub App's JWT, end its own lifecycle actions, share the slot image through the pool's
# bucket, write its logs to the pool's log group, and SSM (AmazonSSMManagedInstanceCore). Nothing else. Its own
# resources, not instance-profile's: that module adds ec2:DescribeTags and Amazon Inspector's CIS session actions to
# every role it makes. Named as the mode-off pool's instance role is.
data "aws_iam_policy_document" "runnerd" {
  count = var.enable_runnerd ? 1 : 0

  # A job runs in a VM that can't reach the host's metadata, so it can't use this. The Lambdas' roles have the same
  # grant, with the same condition (modules/*/main.tf).
  statement {
    sid       = "SignGitHubAppJWT"
    actions   = ["kms:Sign"]
    resources = [var.github_app_kms_key_arn]
    condition {
      test     = "StringEquals"
      variable = "kms:SigningAlgorithm"
      values   = [local.github_app_jwt_signing_algorithm]
    }
  }
  # Heartbeats while the slots finish their jobs, then the end of the termination hook's action. Its own group
  # only: the name comes from the user data, and the role can't look up its group.
  statement {
    sid = "OwnGroupLifecycleActions"
    actions = [
      "autoscaling:CompleteLifecycleAction",
      "autoscaling:RecordLifecycleActionHeartbeat",
    ]
    resources = [
      format(
        "arn:%s:autoscaling:%s:%s:autoScalingGroup:*:autoScalingGroupName/%s",
        data.aws_partition.current.partition,
        data.aws_region.current.region,
        data.aws_caller_identity.current.account_id,
        local.asg_name,
      )
    ]
  }
  # The slot image, which one host builds and the others download, and the lock that picks that host, both in the
  # pool's own bucket (runnerd_bucket.tf). ListBucket: without it S3 answers 403, not 404, for an object that isn't
  # there, and a host couldn't tell a missing image or lock from a missing grant.
  statement {
    sid       = "ListSlotImageBucket"
    actions   = ["s3:ListBucket"]
    resources = [local.runnerd_bucket_arn]
  }
  # No DeleteObject: an image stays until the bucket's lifecycle rule expires it. AbortMultipartUpload: an upload that
  # fails half-way leaves its parts otherwise.
  statement {
    sid = "SlotImages"
    actions = [
      "s3:AbortMultipartUpload",
      "s3:GetObject",
      "s3:PutObject",
    ]
    resources = ["${local.runnerd_bucket_arn}/${local.runnerd_images_prefix}*"]
  }
  statement {
    sid = "SlotImageLocks"
    actions = [
      "s3:DeleteObject",
      "s3:GetObject",
      "s3:PutObject",
    ]
    resources = ["${local.runnerd_bucket_arn}/${local.runnerd_locks_prefix}*"]
  }
  # The host's logs, in the pool's own log group (runnerd_logs.tf). Any of its streams: IAM can't hold a host to one of
  # its own. No read, no delete and no change of the group: a host can't see or remove what any host has sent. The
  # group's exact name and then :log-stream:, which no log group's name can contain, so this matches no other group.
  statement {
    sid = "WriteHostLogs"
    actions = [
      "logs:CreateLogStream",
      "logs:PutLogEvents",
    ]
    resources = ["${aws_cloudwatch_log_group.this[0].arn}:log-stream:*"]
  }
  # As in the mode-off role (data_sources.tf): no grant can give the role the pool's registration-token secrets.
  statement {
    sid       = "DenyRegistrationTokenSecrets"
    effect    = "Deny"
    actions   = ["secretsmanager:*"]
    resources = [local.registration_token_secrets_arn]
  }
}

data "aws_iam_policy_document" "runnerd_assume" {
  count = var.enable_runnerd ? 1 : 0

  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "runnerd" {
  count              = var.enable_runnerd ? 1 : 0
  name               = local.instance_role_name
  description        = "A runnerd host's role: the GitHub App's JWT, its hooks, the slot image bucket, log group, SSM"
  assume_role_policy = data.aws_iam_policy_document.runnerd_assume[0].json
  tags = merge(
    { module_version = local.module_version },
    local.default_module_tags,
  )
}

# IAM can't change a policy's description, so another text replaces the policy, where another document only updates it.
# Leave the description as it is when a grant changes. If the policy is replaced all the same, as it is from 8.0.x, the
# new one is attached before the old one is detached: running hosts sign and send heartbeats with it all the while, and
# an apply that fails halfway leaves them one or the other.
resource "aws_iam_policy" "runnerd" {
  count       = var.enable_runnerd ? 1 : 0
  name_prefix = "${local.instance_role_name}-"
  description = "A runnerd host's grants (SEC-95): kms:Sign with the App's key, its group's hooks, its pool's bucket"
  policy      = data.aws_iam_policy_document.runnerd[0].json
  tags        = local.default_module_tags
  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_iam_role_policy_attachment" "runnerd" {
  count      = var.enable_runnerd ? 1 : 0
  role       = aws_iam_role.runnerd[0].name
  policy_arn = aws_iam_policy.runnerd[0].arn
  lifecycle {
    create_before_destroy = true
  }
}

# SSM, through the AWS managed policy a mode-off pool's role has too.
resource "aws_iam_role_policy_attachment" "runnerd_ssm" {
  count      = var.enable_runnerd ? 1 : 0
  role       = aws_iam_role.runnerd[0].name
  policy_arn = data.aws_iam_policy.ssm.arn
}

resource "aws_iam_instance_profile" "runnerd" {
  count = var.enable_runnerd ? 1 : 0
  name  = "actions-runner-${random_string.profile-suffix.result}"
  role  = aws_iam_role.runnerd[0].name
  tags  = local.default_module_tags
}

# The host's user data: Puppet's runnerd_host role, with the facts it reads. The role is SEC-94's, in puppet-code;
# the role's name and the facts are its contract with this module (docs/runnerd.md).
module "runnerd_userdata" {
  count   = var.enable_runnerd ? 1 : 0
  source  = "registry.infrahouse.com/infrahouse/cloud-init/aws"
  version = "2.4.1"

  environment              = var.environment
  role                     = local.runnerd_puppet_role
  puppet_debug_logging     = var.puppet_debug_logging
  puppet_environmentpath   = var.puppet_environmentpath
  puppet_hiera_config_path = var.puppet_hiera_config_path
  puppet_module_path       = var.puppet_module_path
  puppet_root_directory    = var.puppet_root_directory
  puppet_manifest          = var.puppet_manifest
  ubuntu_codename          = var.ubuntu_codename
  # Always: with the ready script, plain user data is over EC2's 16 KB. Compressed, it is about 8 KB, which leaves
  # room for the caller's files and commands.
  gzip_userdata = true
  packages      = var.packages
  extra_repos   = var.extra_repos
  # The ready script completes the group's launch hook once every slot's runner has listened. It is the bootstrap's
  # last command, so whatever fails before it, the caller's commands included, leaves the hook to time out: the host
  # is abandoned. Not the cloud-init module's lifecycle_hook_name: ih-aws, which that runs, looks the group up, and the
  # host's role can't.
  extra_files = concat(
    var.extra_files,
    [
      {
        path        = local.runnerd_ready_script
        permissions = "0755"
        content = templatefile(
          "${path.module}/files/runnerd-ready.sh.tftpl",
          {
            REGION        = data.aws_region.current.region
            ASG_NAME      = local.runnerd_asg_name
            HOOK_NAME     = local.runnerd_launch_hookname
            SLOTS         = local.runnerd_runners_per_host
            WAIT_SECONDS  = local.runnerd_ready_wait_seconds
            POLL_SECONDS  = local.runnerd_ready_poll_seconds
            RETRY_SECONDS = local.runnerd_ready_retry_seconds
          }
        )
      },
    ],
  )
  post_runcmd = concat(
    var.post_runcmd,
    [local.runnerd_ready_script],
  )
  custom_facts = {
    runnerd = {
      github_org_name        = var.github_org_name
      github_app_id          = var.github_app_id
      github_app_kms_key_arn = var.github_app_kms_key_arn
      # GitHub's labels of a self-hosted runner, which a just-in-time runner gets only if it is given them, the
      # pool's own label, by which record_metric counts its runners, and the caller's.
      labels = concat(
        ["self-hosted", "Linux", "X64", "installation_id:${random_uuid.installation-id.result}"],
        var.extra_labels,
      )
      # A slot is a runner's VM. The host's own number of them, which the module worked out, and each one's size.
      slots          = local.runnerd_runners_per_host
      slot_vcpus     = var.runnerd.runner_vcpus
      slot_memory_gb = var.runnerd.runner_memory_gb
      slot_disk_gb   = var.runnerd.runner_disk_gb
      # Where the pool's hosts share the image their slots are made from, once its policy is attached.
      slot_image_bucket = one(module.runnerd_bucket[*].bucket_name_with_policy)
      # What goes into that image besides runnerd's base.yaml, under runnerd's own config keys.
      packages         = var.runnerd.runner_packages
      apt_repositories = var.runnerd.runner_apt_repositories
      prepull_images   = var.runnerd.runner_prepull_images
      # The host completes this hook's action for itself, in this group, in this region.
      termination_hook_name = local.runnerd_termination_hookname
      asg_name              = local.runnerd_asg_name
      aws_region            = data.aws_region.current.region
      # Where Puppet sends the host's logs. The key is the one of a mode-off pool's contract (SEC-124).
      cloudwatch_log_group = one(aws_cloudwatch_log_group.this[*].name)
    }
    # Not for Puppet: a new instance role gives the hosts a new launch template version, so they roll (main.tf).
    instance_role_name = local.instance_role_name
  }
}

# No runner listening in the pool for ten minutes: jobs wait, whether the host is broken or all its slots are busy.
# The host's role can't publish a metric, so the count comes from record_metric, which lists the pool's online runners
# on GitHub with the App's KMS-signed token and publishes the idle ones.
resource "aws_cloudwatch_metric_alarm" "runnerd_no_listening_runner" {
  count = var.enable_runnerd ? 1 : 0

  alarm_name          = "RunnerdNoListeningRunner-${aws_autoscaling_group.actions-runner.name}"
  alarm_description   = "No runner of ${aws_autoscaling_group.actions-runner.name} listened for a job in 10 minutes"
  namespace           = "GitHubRunners"
  metric_name         = "IdleRunners"
  dimensions          = { asg_name = aws_autoscaling_group.actions-runner.name }
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 10
  datapoints_to_alarm = 10
  comparison_operator = "LessThanThreshold"
  threshold           = 1
  # No data means nothing counts the runners: as bad as none listening.
  treat_missing_data = "breaching"
  alarm_actions      = local.all_alarm_topic_arns
}

# Fewer hosts in service than the group's size for twenty minutes: Spot had no capacity, or hosts fail their checks.
# Twenty, because a new pool's first host isn't late before that: it builds the slot image first (locals.tf, also for
# how many runners on a host that holds). They are twenty minutes with a datapoint: see treat_missing_data.
resource "aws_cloudwatch_metric_alarm" "runnerd_hosts_below_size" {
  count = var.enable_runnerd ? 1 : 0

  alarm_name = "RunnerdHostsBelowSize-${aws_autoscaling_group.actions-runner.name}"
  alarm_description = join("", [
    "${aws_autoscaling_group.actions-runner.name}: hosts in service below its size for ",
    "${local.runnerd_hosts_below_size_minutes} minutes",
  ])
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 1
  evaluation_periods  = local.runnerd_hosts_below_size_minutes
  datapoints_to_alarm = local.runnerd_hosts_below_size_minutes
  # A new group has no datapoints for the minutes before it was there. As breaching, nineteen of them and the first
  # real one, with no host in service yet, would fire the alarm within minutes of every pool's creation. A group whose
  # metrics stop doesn't fire it either: a pool whose runners are gone fires the alarm above.
  treat_missing_data = "notBreaching"
  alarm_actions      = local.all_alarm_topic_arns

  metric_query {
    id          = "e1"
    expression  = "IF(m_is < m_dc, 1, 0)"
    label       = "In service below the group's size"
    return_data = true
  }

  metric_query {
    id = "m_is"
    metric {
      metric_name = "GroupInServiceInstances"
      namespace   = "AWS/AutoScaling"
      period      = 60
      stat        = "Average"
      dimensions = {
        AutoScalingGroupName = aws_autoscaling_group.actions-runner.name
      }
    }
  }

  metric_query {
    id = "m_dc"
    metric {
      metric_name = "GroupDesiredCapacity"
      namespace   = "AWS/AutoScaling"
      period      = 60
      stat        = "Average"
      dimensions = {
        AutoScalingGroupName = aws_autoscaling_group.actions-runner.name
      }
    }
  }
}

variable "region" {
  description = "AWS region to create the hosts in."
  type        = string
}

variable "environment" {
  description = <<-EOT
    Environment name: development, sandbox or production. Puppet configures the hosts from puppet-code's environment
    of that name.
  EOT
  type        = string
}

variable "github_org_name" {
  description = "GitHub organization the runners register with."
  type        = string
}

variable "subnet_ids" {
  description = <<-EOT
    Private subnets for the hosts. They need a way out to the internet, through a NAT gateway: the hosts reach
    GitHub, package archives and the Snap Store besides the AWS APIs.
  EOT
  type        = list(string)
}

variable "alarm_emails" {
  description = "Email addresses that receive the pool's alarms."
  type        = list(string)
}

variable "ami_id" {
  description = <<-EOT
    ID of the image the hosts boot. Leave it out for Canonical's newest Ubuntu 24.04: a host installs Multipass and
    runnerd and makes its slots itself. Set it to boot an Ubuntu 24.04 image of your own.
  EOT
  type        = string
  default     = null
}

# The type of the next three is any, as in the module, whose plan refuses what runnerd would. With list(string) and
# list(object) here, Terraform would turn a number into a string, and drop a repository's misspelled key, before the
# module sees them.
variable "runner_packages" {
  description = <<-EOT
    Debian packages a job finds in its VM, from Ubuntu's archive or one of runner_apt_repositories: a list of strings.
  EOT
  type        = any
  default     = []
}

variable "runner_apt_repositories" {
  description = <<-EOT
    apt repositories to add to the jobs' VMs, in the form of runnerd's apt_repositories: a list of objects with name,
    url, suite, components (a list of strings), key_url and key_fingerprint, the full fingerprint of the key that
    signs the repository.
  EOT
  type        = any
  default     = []
}

variable "runner_prepull_images" {
  description = "Images that docker pulls into the jobs' VMs ahead of the jobs, such as postgres:18: a list of strings."
  type        = any
  default     = []
}

variable "github_app_kms_key_arn" {
  description = <<-EOT
    ARN of the KMS key that holds the GitHub App's private key: an RSA_2048 SIGN_VERIFY key in the hosts' region,
    with the App's key imported with infrahouse-core's runbook "GitHub App key in KMS". A key ARN, not an alias.
  EOT
  type        = string
}

variable "github_app_id" {
  description = <<-EOT
    ID of the GitHub App, from its settings page. The App needs the organization's Self-hosted runners permission.
  EOT
  type        = number
}

variable "puppet_hiera_config_path" {
  description = <<-EOT
    Path, on the host, to the hiera.yaml of the Puppet data. Leave it out for puppet-code's, which every host installs.
    Set it to use your own, from one of packages.
  EOT
  type        = string
  # The module's own default.
  default = "{root_directory}/environments/{environment}/hiera.yaml"
}

variable "packages" {
  description = "APT packages to install on the host before Puppet runs, e.g. the package with your Puppet data."
  type        = list(string)
  default     = []
}

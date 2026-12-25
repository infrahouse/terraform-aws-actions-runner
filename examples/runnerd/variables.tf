variable "region" {
  description = "AWS region to create the hosts in."
  type        = string
}

variable "environment" {
  description = "Environment name, e.g. production. The module passes it on to Puppet."
  type        = string
}

variable "github_org_name" {
  description = "GitHub organization the runners register with."
  type        = string
}

variable "subnet_ids" {
  description = <<-EOT
    Private subnets for the hosts. They need a NAT gateway (or VPC endpoints) to reach GitHub and the AWS APIs.
  EOT
  type        = list(string)
}

variable "alarm_emails" {
  description = "Email addresses that receive the pool's alarms."
  type        = list(string)
}

variable "ami_id" {
  description = <<-EOT
    ID of the image the hosts boot. Leave it out for Canonical's newest Ubuntu 24.04: a host then installs Multipass
    and runnerd and makes its own slots, which needs the puppet-code release with SEC-94's part 3d. Until that
    release, set it to an image that has Multipass, runnerd and the slots built in.
  EOT
  type        = string
  default     = null
}

variable "runner_packages" {
  description = "Debian packages a job finds in its VM, from Ubuntu's archive or one of runner_apt_repositories."
  type        = list(string)
  default     = []
}

variable "runner_apt_repositories" {
  description = <<-EOT
    apt repositories to add to the jobs' VMs, each with the full fingerprint of the key that signs it, in the form of
    runnerd's apt_repositories.
  EOT
  type = list(object({
    name            = string
    url             = string
    suite           = string
    components      = list(string)
    key_url         = string
    key_fingerprint = string
  }))
  default = []
}

variable "runner_prepull_images" {
  description = "Images that docker pulls into the jobs' VMs ahead of the jobs, such as postgres:18."
  type        = list(string)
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
  description = "Path, on the host, to the hiera.yaml of your Puppet data."
  type        = string
}

variable "packages" {
  description = "APT packages to install on the host before Puppet runs, e.g. the package with your Puppet data."
  type        = list(string)
  default     = []
}

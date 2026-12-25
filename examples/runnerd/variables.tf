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
  description = "ID of the runnerd host's image, with the slots built in (SEC-93)."
  type        = string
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

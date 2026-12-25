variable "region" {
  description = "AWS region of the pool."
  type        = string
}

variable "role_arn" {
  description = "Role the AWS provider assumes, if any."
  type        = string
  default     = null
}

variable "github_org_name" {
  description = "GitHub organization of the pool."
  type        = string
}

variable "github_app_id" {
  description = "ID of the GitHub App whose JWT the host signs in KMS."
  type        = number
}

variable "github_app_kms_key_arn" {
  description = "ARN of the KMS key with the GitHub App's private key."
  type        = string
}

variable "subnet_ids" {
  description = "Subnets of the pool's host."
  type        = list(string)
}

variable "ami_id" {
  description = "ID of the image the host boots."
  type        = string
}

variable "instance_type" {
  description = "The host's instance type, the first of the group's types."
  type        = string
}

variable "extra_instance_types" {
  description = "More instance types for Spot capacity."
  type        = list(string)
  default     = []
}

variable "runner_packages" {
  description = "Debian packages for the runners' VMs."
  type        = list(string)
}

variable "runner_apt_repositories" {
  description = "apt repositories for the runners' VMs, in the form of runnerd's apt_repositories."
  type = list(object({
    name            = string
    url             = string
    suite           = string
    components      = list(string)
    key_url         = string
    key_fingerprint = string
  }))
}

variable "runner_prepull_images" {
  description = "Images to pull into the runners' VMs ahead of the jobs."
  type        = list(string)
}

variable "architecture" {
  description = "The CPU architecture of the record_metric Lambda: x86_64 or arm64."
  type        = string
}

variable "python_version" {
  description = "The record_metric Lambda's Python runtime."
  type        = string
}

variable "job_label" {
  description = "Label of the pool's runners that the test's own job asks for: its branch's name."
  type        = string
}

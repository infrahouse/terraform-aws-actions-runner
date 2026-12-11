variable "region" {
  description = "AWS region of the pool."
  type        = string
}

variable "role_arn" {
  description = "Role the AWS provider assumes, if any."
  type        = string
  default     = null
}

variable "github_token" {
  description = "Classic GitHub token the pool's Lambdas use."
  type        = string
  sensitive   = true
}

variable "github_org_name" {
  description = "GitHub organization of the pool."
  type        = string
}

variable "subnet_ids" {
  description = "Subnets of the pool's instances."
  type        = list(string)
}

variable "lambda_subnet_ids" {
  description = "Subnets of the pool's Lambdas."
  type        = list(string)
}

variable "architecture" {
  description = "The CPU architecture of the Lambdas: x86_64 or arm64."
  type        = string
}

variable "python_version" {
  description = "The Lambdas' Python runtime."
  type        = string
}

variable "on_demand_base_capacity" {
  description = "null for a pool with a warm pool; a number for a Spot pool, as the module's input."
  type        = number
  default     = null
}

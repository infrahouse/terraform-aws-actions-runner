terraform {
  required_version = "~> 1.5"
  //noinspection HILUnresolvedReference
  required_providers {
    aws = {
      source = "hashicorp/aws"
      # 6.33 is the first with cpu_options.nested_virtualization in a launch template, which runnerd mode sets.
      version = ">= 6.33, < 7.0"
    }
    null = {
      source  = "hashicorp/null"
      version = ">= 3.2"
    }
    random = {
      source  = "hashicorp/random"
      version = ">= 3.5"
    }
    # For the wait between a runnerd pool's bucket policy and its bucket at a destroy (runnerd_bucket.tf). Every pool
    # has the provider already: lambda-monitored requires it.
    time = {
      source  = "hashicorp/time"
      version = ">= 0.9"
    }
    tls = {
      source  = "hashicorp/tls"
      version = ">= 4.0"
    }
  }
}

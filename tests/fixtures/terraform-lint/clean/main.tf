terraform {
  required_version = ">= 1.10"

  required_providers {
    webbpulse = {
      source  = "terraform.webbpulse.com/webbpulse/webbpulse"
      version = "0.2.0-rc.12"
    }
  }
}

variable "name" {
  description = "A name the fixture echoes back."
  type        = string
  default     = "terraform-lint"
}

resource "terraform_data" "echo" {
  input = var.name
}

output "name" {
  description = "The name, read back through a resource."
  value       = terraform_data.echo.output
}

provider "webbpulse" {}

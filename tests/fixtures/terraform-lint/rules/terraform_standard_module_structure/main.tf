terraform {
  required_version = ">= 1.10"
}

variable "name" {
  description = "A variable that belongs in variables.tf."
  type        = string
}

resource "terraform_data" "echo" {
  input = var.name
}

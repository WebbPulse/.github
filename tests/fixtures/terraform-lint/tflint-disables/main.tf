terraform {
  required_version = ">= 1.10"
}

locals {
  # tflint-ignore: terraform_unused_declarations
  unused = "suppressed inline, with no allowlist entry"
}

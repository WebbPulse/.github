resource "aws_secretsmanager_secret_version" "plain" {
  secret_id     = "app"
  secret_string = var.secret
}

resource "aws_ssm_parameter" "secure" {
  name  = "/app/token"
  type  = "SecureString"
  value = var.secret
}

resource "aws_ssm_parameter" "insecure" {
  name           = "/app/other"
  type           = "SecureString"
  insecure_value = var.secret
}

resource "random_password" "db" {
  length = 32
}

resource "tls_private_key" "signing" {
  algorithm = "ED25519"
}

resource "aws_iam_access_key" "ci" {
  user = "ci"
}

resource "github_actions_secret" "token" {
  repository      = "app"
  secret_name     = "TOKEN"
  plaintext_value = var.secret
}

resource "github_actions_environment_secret" "token" {
  repository      = "app"
  environment     = "staging"
  secret_name     = "TOKEN"
  plaintext_value = var.secret
}

resource "aws_db_instance" "db" {
  instance_class = "db.t4g.micro"
  password       = var.secret
}

resource "azuread_application_password" "client" {
  application_id = "x"
}

resource "google_service_account_key" "ci" {
  service_account_id = "ci"
}

resource "aws_iam_user_login_profile" "console" {
  user = "person"
}

data "aws_secretsmanager_secret_version" "read" {
  secret_id = "app"
}

variable "secret" {
  type        = string
  description = "A secret value."
  sensitive   = true
}

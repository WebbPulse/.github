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

resource "aws_docdb_cluster" "docs" {
  master_password = var.secret
}

resource "aws_redshift_cluster" "warehouse" {
  master_password = var.secret
}

resource "aws_redshiftserverless_namespace" "warehouse" {
  admin_user_password = var.secret
}

resource "aws_cognito_user" "seeded" {
  user_pool_id       = "pool"
  username           = "person"
  temporary_password = var.secret
}

resource "aws_kms_ciphertext" "sealed" {
  key_id    = "alias/app"
  plaintext = var.secret
}

resource "azurerm_key_vault_secret" "app" {
  name         = "app"
  key_vault_id = "vault"
  value        = var.secret
}

resource "google_secret_manager_secret_version" "app" {
  secret      = "app"
  secret_data = var.secret
}

resource "google_sql_user" "app" {
  name     = "app"
  instance = "db"
  password = var.secret
}

resource "azuread_service_principal_password" "ci" {
  service_principal_id = "sp"
}

resource "random_bytes" "signing" {
  length = 32
}

resource "cloudflare_api_token" "ci" {
  name = "ci"
}

resource "cloudflare_account_token" "ci" {
  account_id = "account"
  name       = "ci"
}

resource "aws_api_gateway_api_key" "partner" {
  name = "partner"
}

resource "aws_appsync_api_key" "web" {
  api_id = "api"
}

resource "aws_iam_service_specific_credential" "git" {
  service_name = "codecommit.amazonaws.com"
  user_name    = "ci"
}

resource "aws_cognito_user_pool_client" "confidential" {
  name            = "server"
  user_pool_id    = "pool"
  generate_secret = true
}

resource "webbpulse_variable" "token" {
  key       = "TOKEN"
  value     = var.secret
  sensitive = true
}

resource "aws_dynamodb_table_item" "seed" {
  table_name = "users"
  hash_key   = "pk"
  item = jsonencode({
    pk            = { S = "user#1" }
    password_hash = { S = var.secret }
  })
}

data "aws_kms_secrets" "sealed" {
  secret {
    name    = "app"
    payload = "c2VhbGVk"
  }
}

data "aws_cognito_user_pool_client" "server" {
  client_id    = "client"
  user_pool_id = "pool"
}

data "azurerm_key_vault_secret" "app" {
  name         = "app"
  key_vault_id = "vault"
}

data "google_secret_manager_secret_version" "app" {
  secret = "app"
}

data "aws_ssm_parameters_by_path" "app" {
  path = "/app"
}

variable "secret" {
  type        = string
  description = "A secret value."
  sensitive   = true
}

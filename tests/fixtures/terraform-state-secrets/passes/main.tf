ephemeral "random_password" "db" {
  length = 32
}

ephemeral "tls_private_key" "signing" {
  algorithm = "ED25519"
}

ephemeral "aws_secretsmanager_secret_version" "read" {
  secret_id = "app"
}

resource "aws_secretsmanager_secret_version" "write_only" {
  secret_id                = "app"
  secret_string_wo         = ephemeral.random_password.db.result
  secret_string_wo_version = 1
}

resource "aws_ssm_parameter" "secure" {
  name             = "/app/token"
  type             = "SecureString"
  value_wo         = ephemeral.random_password.db.result
  value_wo_version = 1
}

resource "aws_ssm_parameter" "plain" {
  name  = "/app/table"
  type  = "String"
  value = "table-name"
}

resource "github_actions_secret" "token" {
  repository      = "app"
  secret_name     = "TOKEN"
  encrypted_value = "c2VhbGVk"
}

resource "aws_db_instance" "db" {
  instance_class              = "db.t4g.micro"
  manage_master_user_password = true
}

resource "aws_rds_cluster" "db" {
  master_password_wo         = ephemeral.random_password.db.result
  master_password_wo_version = 1
}

resource "google_service_account_key" "uploaded" {
  service_account_id = "ci"
  public_key_data    = "cHVibGlj"
}

resource "aws_iam_user_login_profile" "console" {
  user    = "person"
  pgp_key = "keybase:person"
}

data "aws_ssm_parameter" "name_only" {
  name            = "/app/token"
  with_decryption = false
}

ephemeral "random_bytes" "signing" {
  length = 32
}

resource "aws_docdb_cluster" "docs" {
  master_password_wo         = ephemeral.random_password.db.result
  master_password_wo_version = 1
}

resource "azurerm_key_vault_secret" "app" {
  name             = "app"
  key_vault_id     = "vault"
  value_wo         = ephemeral.random_password.db.result
  value_wo_version = 1
}

resource "google_secret_manager_secret_version" "app" {
  secret                 = "app"
  secret_data_wo         = ephemeral.random_bytes.signing.base64
  secret_data_wo_version = 1
}

resource "aws_cognito_user_pool_client" "public" {
  name            = "web"
  user_pool_id    = "pool"
  generate_secret = false
}

resource "webbpulse_variable" "region" {
  key   = "AWS_REGION"
  value = "us-west-2"
}

resource "aws_dynamodb_table_item" "project" {
  table_name = "projects"
  hash_key   = "pk"
  item = jsonencode({
    pk   = { S = "project#1" }
    name = { S = "e2e" }
  })
}

data "aws_ssm_parameters_by_path" "names" {
  path            = "/app"
  with_decryption = false
}

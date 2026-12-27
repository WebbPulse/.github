# METADATA
# description: Unit tests for state-secrets.
package terraform.state_secrets_test

import rego.v1

import data.terraform.state_secrets

# METADATA
# description: A parsed file holding one resource, this, of the type with the body.
resources(type, body) := {"resource": {type: {"this": [body]}}}

# METADATA
# description: The state-secrets denials for a parsed file, with no exceptions.
denied(parsed) := denials if {
	denials := state_secrets.deny with input as parsed
}

test_a_plain_secret_string_fails_with_the_rule_name if {
	denials := denied(resources("aws_secretsmanager_secret_version", {"secret_id": "a", "secret_string": "${var.x}"}))
	count(denials) == 1
	some msg in denials
	startswith(msg, "state-secrets: aws_secretsmanager_secret_version.this sets secret_string,")
	contains(msg, "secret_string_wo")
}

test_a_plain_secret_binary_fails if {
	count(denied(resources("aws_secretsmanager_secret_version", {"secret_binary": "${var.x}"}))) == 1
}

test_a_write_only_secret_string_passes if {
	body := {"secret_id": "a", "secret_string_wo": "${ephemeral.random_password.p.result}", "secret_string_wo_version": 1}
	count(denied(resources("aws_secretsmanager_secret_version", body))) == 0
}

test_a_secure_string_parameter_value_fails if {
	denials := denied(resources("aws_ssm_parameter", {"type": "SecureString", "value": "${var.x}"}))
	count(denials) == 1
	some msg in denials
	contains(msg, "value_wo")
}

test_a_secure_string_insecure_value_fails if {
	count(denied(resources("aws_ssm_parameter", {"type": "SecureString", "insecure_value": "x"}))) == 1
}

test_a_parameter_whose_type_is_an_expression_fails if {
	count(denied(resources("aws_ssm_parameter", {"type": "${var.type}", "value": "x"}))) == 1
}

test_a_plain_string_parameter_passes if {
	count(denied(resources("aws_ssm_parameter", {"type": "String", "value": "arn:aws:x"}))) == 0
	count(denied(resources("aws_ssm_parameter", {"type": "StringList", "insecure_value": "a,b"}))) == 0
}

test_a_write_only_secure_string_passes if {
	body := {"type": "SecureString", "value_wo": "${ephemeral.random_password.p.result}", "value_wo_version": 1}
	count(denied(resources("aws_ssm_parameter", body))) == 0
}

test_a_db_password_fails_and_its_write_only_and_managed_forms_pass if {
	count(denied(resources("aws_db_instance", {"password": "${var.x}"}))) == 1
	count(denied(resources("aws_db_instance", {"password_wo": "${var.x}", "password_wo_version": 1}))) == 0
	count(denied(resources("aws_db_instance", {"manage_master_user_password": true}))) == 0
	count(denied(resources("aws_rds_cluster", {"master_password": "${var.x}"}))) == 1
	count(denied(resources("aws_rds_cluster", {"master_password_wo": "${var.x}"}))) == 0
}

test_github_plaintext_secrets_fail_and_encrypted_ones_pass if {
	every type in ["github_actions_secret", "github_actions_environment_secret", "github_actions_organization_secret", "github_dependabot_secret", "github_dependabot_organization_secret"] {
		count(denied(resources(type, {"secret_name": "A", "plaintext_value": "${var.x}"}))) == 1
		count(denied(resources(type, {"secret_name": "A", "encrypted_value": "${var.sealed}"}))) == 0
	}
}

test_a_github_variable_passes if {
	count(denied(resources("github_actions_variable", {"variable_name": "A", "value": "x"}))) == 0
}

test_resources_whose_secret_always_lands_in_state_fail if {
	every type in ["random_password", "tls_private_key", "aws_iam_access_key", "azuread_application_password"] {
		count(denied(resources(type, {}))) == 1
	}
}

test_ephemeral_blocks_pass if {
	parsed := {"ephemeral": {
		"random_password": {"p": [{"length": 32}]},
		"tls_private_key": {"k": [{"algorithm": "ED25519"}]},
		"aws_secretsmanager_secret_version": {"s": [{"secret_id": "a"}]},
		"aws_ssm_parameter": {"s": [{"name": "a"}]},
	}}
	count(denied(parsed)) == 0
}

test_a_generated_service_account_key_fails_and_an_uploaded_one_passes if {
	count(denied(resources("google_service_account_key", {"service_account_id": "a"}))) == 1
	count(denied(resources("google_service_account_key", {"service_account_id": "a", "public_key_data": "${var.pub}"}))) == 0
}

test_a_login_profile_fails_without_pgp_key_and_passes_with_it if {
	count(denied(resources("aws_iam_user_login_profile", {"user": "a"}))) == 1
	count(denied(resources("aws_iam_user_login_profile", {"user": "a", "pgp_key": "keybase:a"}))) == 0
}

test_secret_data_sources_fail_with_their_data_address if {
	parsed := {"data": {
		"aws_secretsmanager_secret_version": {"s": [{"secret_id": "a"}]},
		"aws_ssm_parameter": {"p": [{"name": "a"}]},
	}}
	denials := denied(parsed)
	count(denials) == 2
	some msg in denials
	startswith(msg, "state-secrets: data.aws_secretsmanager_secret_version.s ")
}

test_an_undecrypted_parameter_data_source_passes if {
	parsed := {"data": {"aws_ssm_parameter": {"p": [{"name": "a", "with_decryption": false}]}}}
	count(denied(parsed)) == 0
}

test_unrelated_resources_pass if {
	parsed := {"resource": {"aws_secretsmanager_secret": {"s": [{"name": "a"}]}, "random_id": {"i": [{}]}}}
	count(denied(parsed)) == 0
}

test_an_exception_with_a_ticket_and_reason_allows_one_resource if {
	parsed := {"resource": {"aws_iam_access_key": {"smtp": [{}], "other": [{}]}}}
	exceptions := [{"rule": "state-secrets", "resource": "aws_iam_access_key.smtp", "ticket": "SEC-56", "reason": "SES SMTP"}]
	denials := state_secrets.deny with input as parsed with data.policy_exceptions as exceptions
	count(denials) == 1
	some msg in denials
	contains(msg, "aws_iam_access_key.other")
}

test_an_exception_without_a_reason_allows_nothing if {
	parsed := resources("aws_iam_access_key", {})
	exceptions := [{"rule": "state-secrets", "resource": "aws_iam_access_key.this", "ticket": "SEC-56"}]
	count(state_secrets.deny) == 1 with input as parsed with data.policy_exceptions as exceptions
}

test_an_exception_for_another_rule_allows_nothing if {
	parsed := resources("aws_iam_access_key", {})
	exceptions := [{"rule": "ec2-instance", "resource": "aws_iam_access_key.this", "ticket": "SEC-56", "reason": "x"}]
	count(state_secrets.deny) == 1 with input as parsed with data.policy_exceptions as exceptions
}

test_every_added_plain_argument_fails_and_its_absence_passes if {
	cases := [
		["aws_docdb_cluster", "master_password", "master_password_wo"],
		["aws_redshift_cluster", "master_password", "master_password_wo"],
		["aws_redshiftserverless_namespace", "admin_user_password", "admin_user_password_wo"],
		["aws_cognito_user", "password", "username"],
		["aws_cognito_user", "temporary_password", "username"],
		["aws_kms_ciphertext", "plaintext", "key_id"],
		["azurerm_key_vault_secret", "value", "value_wo"],
		["google_secret_manager_secret_version", "secret_data", "secret_data_wo"],
		["google_sql_user", "password", "password_wo"],
	]
	every case in cases {
		count(denied(resources(case[0], {case[1]: "${var.x}"}))) == 1
		count(denied(resources(case[0], {case[2]: "${var.x}"}))) == 0
	}
}

test_every_added_stored_resource_fails_whatever_it_sets if {
	types := [
		"azuread_service_principal_password",
		"random_bytes",
		"cloudflare_api_token",
		"cloudflare_account_token",
		"aws_api_gateway_api_key",
		"aws_appsync_api_key",
		"aws_iam_service_specific_credential",
	]
	every type in types {
		count(denied(resources(type, {}))) == 1
	}
}

test_an_ephemeral_random_bytes_passes if {
	count(denied({"ephemeral": {"random_bytes": {"k": [{"length": 32}]}}})) == 0
}

test_every_added_stored_data_source_fails if {
	types := ["aws_kms_secrets", "aws_cognito_user_pool_client", "azurerm_key_vault_secret", "google_secret_manager_secret_version"]
	every type in types {
		count(denied({"data": {type: {"d": [{}]}}})) == 1
	}
}

test_a_cognito_client_that_generates_a_secret_fails if {
	denials := denied(resources("aws_cognito_user_pool_client", {"generate_secret": true}))
	count(denials) == 1
	some msg in denials
	contains(msg, "generate_secret = false")
}

test_a_public_cognito_client_passes if {
	count(denied(resources("aws_cognito_user_pool_client", {"generate_secret": false}))) == 0
	count(denied(resources("aws_cognito_user_pool_client", {"name": "web"}))) == 0
}

test_a_sensitive_webbpulse_variable_with_a_value_fails if {
	denials := denied(resources("webbpulse_variable", {"key": "k", "value": "${local.v}", "sensitive": true}))
	count(denials) == 1
	some msg in denials
	startswith(msg, "state-secrets: webbpulse_variable.this sets value on a sensitive variable")
}

test_a_plain_webbpulse_variable_passes if {
	count(denied(resources("webbpulse_variable", {"key": "k", "value": "us-west-2"}))) == 0
	count(denied(resources("webbpulse_variable", {"key": "k", "value": "x", "sensitive": false}))) == 0
	count(denied(resources("webbpulse_variable", {"key": "k", "sensitive": true}))) == 0
}

test_a_dynamodb_item_with_a_secret_attribute_fails_naming_it if {
	item := "${jsonencode({\n    pk            = { S = \"user#1\" }\n    password_hash = { S = var.hash }\n  })}"
	denials := denied(resources("aws_dynamodb_table_item", {"table_name": "t", "hash_key": "pk", "item": item}))
	count(denials) == 1
	some msg in denials
	contains(msg, "writes item attribute password_hash,")
}

test_a_json_dynamodb_item_with_quoted_secret_keys_fails if {
	item := "{\n  \"pk\": {\"S\": \"a\"},\n  \"ApiKey\": {\"S\": \"b\"},\n  \"refresh_token\": {\"S\": \"c\"}\n}\n"
	denials := denied(resources("aws_dynamodb_table_item", {"item": item}))
	count(denials) == 1
	some msg in denials
	contains(msg, "writes item attribute ApiKey, refresh_token,")
}

test_a_dynamodb_item_without_secret_attributes_passes if {
	item := "${jsonencode({\n    pk   = { S = \"project#1\" }\n    name = { S = \"e2e\" }\n    slug = { S = \"secretless\" }\n  })}"
	count(denied(resources("aws_dynamodb_table_item", {"table_name": "t", "hash_key": "pk", "item": item}))) == 0
}

test_a_decrypting_parameters_by_path_data_source_fails if {
	count(denied({"data": {"aws_ssm_parameters_by_path": {"p": [{"path": "/a"}]}}})) == 1
	count(denied({"data": {"aws_ssm_parameters_by_path": {"p": [{"path": "/a", "with_decryption": true}]}}})) == 1
}

test_an_undecrypted_parameters_by_path_data_source_passes if {
	count(denied({"data": {"aws_ssm_parameters_by_path": {"p": [{"path": "/a", "with_decryption": false}]}}})) == 0
}

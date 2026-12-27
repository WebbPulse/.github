# METADATA
# description: >-
#   state-secrets. Terraform stores every argument and computed attribute in
#   state in plain text, and sensitive = true only hides a value from CLI
#   output. No configuration sets a secret-bearing argument in its plain form,
#   or creates a resource or data source whose secret lands in state, when a
#   write-only (*_wo) argument, an ephemeral block or a reference keeps it out.
#   An exception names the rule, the address, a ticket and a reason.
package terraform.state_secrets

import rego.v1

import data.terraform.lib

rule := "state-secrets"

plain_arguments := {
	"aws_secretsmanager_secret_version": {
		"arguments": ["secret_string", "secret_binary"],
		"fix": "set secret_string_wo and secret_string_wo_version instead",
	},
	"aws_db_instance": {
		"arguments": ["password"],
		"fix": "set password_wo and password_wo_version, or manage_master_user_password = true, instead",
	},
	"aws_rds_cluster": {
		"arguments": ["master_password"],
		"fix": "set master_password_wo and master_password_wo_version, or manage_master_user_password = true, instead",
	},
	"github_actions_secret": {
		"arguments": ["plaintext_value"],
		"fix": "set encrypted_value, sealed to the repository public key, instead",
	},
	"github_actions_environment_secret": {
		"arguments": ["plaintext_value"],
		"fix": "set encrypted_value, sealed to the repository public key, instead",
	},
	"github_actions_organization_secret": {
		"arguments": ["plaintext_value"],
		"fix": "set encrypted_value, sealed to the organization public key, instead",
	},
	"github_dependabot_secret": {
		"arguments": ["plaintext_value"],
		"fix": "set encrypted_value, sealed to the repository public key, instead",
	},
	"github_dependabot_organization_secret": {
		"arguments": ["plaintext_value"],
		"fix": "set encrypted_value, sealed to the organization public key, instead",
	},
	"aws_docdb_cluster": {
		"arguments": ["master_password"],
		"fix": "set master_password_wo and master_password_wo_version, or manage_master_user_password = true, instead",
	},
	"aws_redshift_cluster": {
		"arguments": ["master_password"],
		"fix": "set master_password_wo and master_password_wo_version, or manage_master_password = true, instead",
	},
	"aws_redshiftserverless_namespace": {
		"arguments": ["admin_user_password"],
		"fix": "set admin_user_password_wo and admin_user_password_wo_version, or manage_admin_password = true, instead",
	},
	"aws_cognito_user": {
		"arguments": ["password", "temporary_password"],
		"fix": "leave both unset so Cognito generates and sends the temporary password",
	},
	"aws_kms_ciphertext": {
		"arguments": ["plaintext"],
		"fix": "encrypt outside Terraform and pass only the ciphertext",
	},
	"azurerm_key_vault_secret": {
		"arguments": ["value"],
		"fix": "set value_wo and value_wo_version instead",
	},
	"google_secret_manager_secret_version": {
		"arguments": ["secret_data"],
		"fix": "set secret_data_wo and secret_data_wo_version instead",
	},
	"google_sql_user": {
		"arguments": ["password"],
		"fix": "set password_wo and password_wo_version instead",
	},
}

secret_item_attribute := `(?i)(?:^|[^A-Za-z0-9_])"?([A-Za-z0-9_]*(?:password|passwd|secret|token|api_?key|private_?key|credential|hash)[A-Za-z0-9_]*)"?[ \t]*[=:]`

ssm_plain_types := {"String", "StringList"}

stored_resources := {
	"random_password": "stores its result in state; use an ephemeral \"random_password\" block and pass its result to a write-only argument",
	"tls_private_key": "stores the private key in state; use an ephemeral \"tls_private_key\" block and pass it to a write-only argument",
	"aws_iam_access_key": "stores the secret access key and ses_smtp_password_v4 in state, and pgp_key does not cover the SMTP password; use an IAM role through OIDC, or create the key outside Terraform and keep it in Secrets Manager",
	"azuread_application_password": "stores the client secret in state; use a federated identity credential, or create the password outside Terraform",
	"azuread_service_principal_password": "stores the client secret in state; use a federated identity credential, or create the password outside Terraform",
	"random_bytes": "stores its base64 and hex results in state; use an ephemeral \"random_bytes\" block and pass its result to a write-only argument",
	"cloudflare_api_token": "stores the token value in state; mint the token outside Terraform and keep it in the secret store, or have the consumer authenticate through OIDC",
	"cloudflare_account_token": "stores the token value in state; mint the token outside Terraform and keep it in the secret store, or have the consumer authenticate through OIDC",
	"aws_api_gateway_api_key": "stores the key value in state; authorize with IAM or a Lambda authorizer, or create the key outside Terraform",
	"aws_appsync_api_key": "stores the key in state; authorize with IAM, Cognito or a Lambda authorizer, or create the key outside Terraform",
	"aws_iam_service_specific_credential": "stores the service password in state; use an IAM role, or create the credential outside Terraform",
}

stored_data_sources := {
	"aws_secretsmanager_secret_version": "stores the secret value in state; use an ephemeral \"aws_secretsmanager_secret_version\" block, or pass the secret ARN and read it at runtime",
	"aws_secretsmanager_random_password": "stores the generated password in state; use an ephemeral \"aws_secretsmanager_random_password\" block",
	"aws_kms_secrets": "decrypts the plaintext into state; use an ephemeral \"aws_kms_secrets\" block, or decrypt at runtime",
	"aws_cognito_user_pool_client": "stores the client secret in state; reference the resource's id, or read the secret at runtime",
	"azurerm_key_vault_secret": "stores the secret value in state; use an ephemeral \"azurerm_key_vault_secret\" block, or pass the secret id and read it at runtime",
	"google_secret_manager_secret_version": "stores the secret data in state; use an ephemeral \"google_secret_manager_secret_version\" block, or pass the secret name and read it at runtime",
}

# METADATA
# description: True when the block body sets the argument to a value other than null.
set_in(body, argument) if object.get(body, argument, null) != null

# METADATA
# description: A resource that sets a secret-bearing argument in its plain form.
violations contains {"resource": resource, "problem": problem} if {
	some block in lib.blocks("resource")
	spec := plain_arguments[block.type]
	some argument in spec.arguments
	set_in(block.body, argument)
	resource := lib.address("resource", block)
	problem := sprintf("sets %s, which Terraform stores in state in plain text; %s", [argument, spec.fix])
}

# METADATA
# description: >-
#   An SSM parameter that is not a literal String or StringList and sets value
#   or insecure_value, which Terraform stores in state in plain text.
violations contains {"resource": resource, "problem": problem} if {
	some block in lib.blocks("resource")
	block.type == "aws_ssm_parameter"
	not object.get(block.body, "type", "") in ssm_plain_types
	some argument in ["value", "insecure_value"]
	set_in(block.body, argument)
	resource := lib.address("resource", block)
	problem := sprintf(
		"sets %s on a parameter that is not a literal String or StringList, and Terraform stores it in state in plain text; set value_wo and value_wo_version instead",
		[argument],
	)
}

# METADATA
# description: A resource whose secret always lands in state, whatever it sets.
violations contains {"resource": resource, "problem": problem} if {
	some block in lib.blocks("resource")
	problem := stored_resources[block.type]
	resource := lib.address("resource", block)
}

# METADATA
# description: A service account key Google generates, whose private key lands in state.
violations contains {"resource": resource, "problem": problem} if {
	some block in lib.blocks("resource")
	block.type == "google_service_account_key"
	not set_in(block.body, "public_key_data")
	resource := lib.address("resource", block)
	problem := "stores the generated private key in state; use workload identity federation, or upload a public key generated outside Terraform with public_key_data"
}

# METADATA
# description: A console login profile without pgp_key, whose password lands in state in plain text.
violations contains {"resource": resource, "problem": problem} if {
	some block in lib.blocks("resource")
	block.type == "aws_iam_user_login_profile"
	not set_in(block.body, "pgp_key")
	resource := lib.address("resource", block)
	problem := "stores the generated password in state in plain text; set pgp_key so only the encrypted password is stored, or create the profile outside Terraform"
}

# METADATA
# description: A Cognito app client that generates a secret, which lands in state.
violations contains {"resource": resource, "problem": problem} if {
	some block in lib.blocks("resource")
	block.type == "aws_cognito_user_pool_client"
	object.get(block.body, "generate_secret", false) == true
	resource := lib.address("resource", block)
	problem := "generates a client secret, which Terraform stores in state; use a public client with PKCE (generate_secret = false), or create the client outside Terraform"
}

# METADATA
# description: A WebbPulse workspace variable marked sensitive, whose value still lands in state.
violations contains {"resource": resource, "problem": problem} if {
	some block in lib.blocks("resource")
	block.type == "webbpulse_variable"
	object.get(block.body, "sensitive", false) == true
	set_in(block.body, "value")
	resource := lib.address("resource", block)
	problem := "sets value on a sensitive variable, which Terraform stores in state in plain text; sensitive only hides it from the API, so set the value outside Terraform"
}

# METADATA
# description: A DynamoDB item whose attribute names say it carries a password, secret, token, key or hash.
violations contains {"resource": resource, "problem": problem} if {
	some block in lib.blocks("resource")
	block.type == "aws_dynamodb_table_item"
	item := object.get(block.body, "item", "")
	is_string(item)
	names := {match[1] | some match in regex.find_all_string_submatch_n(secret_item_attribute, item, -1)}
	count(names) > 0
	resource := lib.address("resource", block)
	problem := sprintf(
		"writes item attribute %s, which Terraform stores in state in plain text; write secret-bearing items at runtime instead",
		[concat(", ", sort(names))],
	)
}

# METADATA
# description: An SSM parameters-by-path data source that decrypts, whose values land in state.
violations contains {"resource": resource, "problem": problem} if {
	some block in lib.blocks("data")
	block.type == "aws_ssm_parameters_by_path"
	object.get(block.body, "with_decryption", true) != false
	resource := lib.address("data", block)
	problem := "decrypts every parameter under the path into state; set with_decryption = false, or read the parameters at runtime"
}

# METADATA
# description: A data source whose secret value lands in state.
violations contains {"resource": resource, "problem": problem} if {
	some block in lib.blocks("data")
	problem := stored_data_sources[block.type]
	resource := lib.address("data", block)
}

# METADATA
# description: An SSM parameter data source that decrypts, whose value lands in state.
violations contains {"resource": resource, "problem": problem} if {
	some block in lib.blocks("data")
	block.type == "aws_ssm_parameter"
	object.get(block.body, "with_decryption", true) != false
	resource := lib.address("data", block)
	problem := "decrypts the parameter into state; use an ephemeral \"aws_ssm_parameter\" block, set with_decryption = false, or pass the parameter name and read it at runtime"
}

# METADATA
# description: True when an exception with a ticket and a reason names this rule and address.
excepted(resource) if {
	some exception in lib.entries
	exception.rule == rule
	exception.resource == resource
	filled(exception, "ticket")
	filled(exception, "reason")
}

# METADATA
# description: True when the entry sets the field to a non-blank string.
filled(entry, field) if {
	is_string(entry[field])
	trim_space(entry[field]) != ""
}

# METADATA
# description: One message per violation no exception allows.
deny contains msg if {
	some violation in violations
	not excepted(violation.resource)
	msg := sprintf(
		"%s: %s %s. Fix it, or add an exceptions entry with rule %q, resource %q, a ticket and a reason.",
		[rule, violation.resource, violation.problem, rule, violation.resource],
	)
}

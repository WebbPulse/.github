# METADATA
# description: Unit tests for iam-wildcard-action.
package terraform.iam_wildcard_action_test

import rego.v1

import data.terraform.iam_wildcard_action

# METADATA
# description: A parsed file with one aws_iam_policy_document holding this statement.
document(statement) := {"data": {"aws_iam_policy_document": {"d": [{"statement": [statement]}]}}}

# METADATA
# description: A parsed file with one aws_iam_policy holding this policy text.
policy(text) := {"resource": {"aws_iam_policy": {"p": [{"policy": text}]}}}

test_a_policy_document_allowing_star_fails if {
	denials := iam_wildcard_action.deny with input as document({"actions": ["*"], "resources": ["*"]})
	count(denials) == 1
	some msg in denials
	startswith(msg, "iam-wildcard-action: data.aws_iam_policy_document.d allows every action.")
}

test_a_policy_document_allowing_star_colon_star_fails if {
	count(iam_wildcard_action.deny) == 1 with input as document({"effect": "Allow", "actions": ["*:*"]})
}

test_a_deny_statement_with_star_passes if {
	count(iam_wildcard_action.deny) == 0 with input as document({"effect": "Deny", "actions": ["*"]})
}

test_a_scoped_action_passes if {
	count(iam_wildcard_action.deny) == 0 with input as document({"actions": ["s3:*", "dynamodb:GetItem"]})
}

test_a_json_policy_string_allowing_star_colon_star_fails if {
	text := `{"Statement":[{"Effect":"Allow","Action":"*:*","Resource":"*"}]}`
	count(iam_wildcard_action.deny) == 1 with input as policy(text)
}

test_a_json_policy_string_with_a_statement_object_fails if {
	text := `{"Statement":{"Effect":"Allow","Action":["*"],"Resource":"*"}}`
	count(iam_wildcard_action.deny) == 1 with input as policy(text)
}

test_a_scoped_json_policy_string_passes if {
	text := `{"Statement":[{"Effect":"Allow","Action":["s3:GetObject"],"Resource":"*"}]}`
	count(iam_wildcard_action.deny) == 0 with input as policy(text)
}

test_a_jsonencode_allowing_star_fails if {
	text := `${jsonencode({ Statement = [{ Effect = "Allow", Action = "*", Resource = "*" }] })}`
	count(iam_wildcard_action.deny) == 1 with input as policy(text)
}

test_a_jsonencode_with_a_scoped_action_list_passes if {
	text := `${jsonencode({ Statement = [{ Effect = "Allow", Action = ["s3:GetObject"], Resource = "*" }] })}`
	count(iam_wildcard_action.deny) == 0 with input as policy(text)
}

test_a_role_inline_policy_allowing_star_fails if {
	text := `{"Statement":[{"Effect":"Allow","Action":"*","Resource":"*"}]}`
	parsed := {"resource": {"aws_iam_role": {"r": [{"inline_policy": [{"name": "all", "policy": text}]}]}}}
	count(iam_wildcard_action.deny) == 1 with input as parsed
}

test_an_exception_allows_one_document if {
	exceptions := [{"rule": "iam-wildcard-action", "resource": "data.aws_iam_policy_document.d", "ticket": "PLAT-1"}]
	count(iam_wildcard_action.deny) == 0 with input as document({"actions": ["*"]}) with data.policy_exceptions as exceptions
}

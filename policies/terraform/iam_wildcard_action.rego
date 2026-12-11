# METADATA
# description: >-
#   iam-wildcard-action. No IAM statement allows every action, written as * or
#   *:*, whether in an aws_iam_policy_document, a JSON policy string or a
#   jsonencode call.
package terraform.iam_wildcard_action

import rego.v1

import data.terraform.lib

rule := "iam-wildcard-action"

wildcards := {"*", "*:*"}

policy_resources := {
	"aws_iam_policy",
	"aws_iam_role_policy",
	"aws_iam_user_policy",
	"aws_iam_group_policy",
	"aws_iam_role",
}

policy_attributes := {"policy", "assume_role_policy", "inline_policy"}

# METADATA
# description: A value as a list, wrapping a single value.
as_list(value) := value if is_array(value)

as_list(value) := [value] if not is_array(value)

# METADATA
# description: An aws_iam_policy_document statement that allows * or *:*.
violations contains {"resource": resource, "problem": "allows every action"} if {
	some block in lib.blocks("data")
	block.type == "aws_iam_policy_document"
	some statement in object.get(block.body, "statement", [])
	object.get(statement, "effect", "Allow") != "Deny"
	some action in object.get(statement, "actions", [])
	action in wildcards
	resource := lib.address("data", block)
}

# METADATA
# description: An IAM resource whose policy text allows * or *:*.
violations contains {"resource": resource, "problem": "allows every action"} if {
	some block in lib.blocks("resource")
	block.type in policy_resources
	some attribute in policy_attributes
	text := policy_texts(block.body, attribute)[_]
	wildcard_in(text)
	resource := lib.address("resource", block)
}

# METADATA
# description: The policy strings an attribute holds, directly or in nested blocks.
policy_texts(body, attribute) := [text] if {
	text := body[attribute]
	is_string(text)
}

policy_texts(body, attribute) := [text |
	some nested in body[attribute]
	is_object(nested)
	text := nested.policy
	is_string(text)
] if is_array(body[attribute])

# METADATA
# description: True when JSON policy text, or a jsonencode expression, allows * or *:*.
wildcard_in(text) if {
	document := json.unmarshal(text)
	some statement in as_list(object.get(document, "Statement", []))
	object.get(statement, "Effect", "Allow") == "Allow"
	some action in as_list(object.get(statement, "Action", []))
	action in wildcards
}

wildcard_in(text) if {
	not json.is_valid(text)
	regex.match(`Action"?\s*[=:]\s*\[?[^\]=]*?"\*(:\*)?"`, text)
}

# METADATA
# description: One message per violation no exception allows.
deny contains msg if {
	some violation in violations
	not lib.excepted(rule, violation.resource)
	msg := lib.message(rule, violation.resource, violation.problem)
}

# METADATA
# description: Unit tests for variable-type-description.
package terraform.variable_type_description_test

import rego.v1

import data.terraform.variable_type_description

test_a_typed_and_described_variable_passes if {
	parsed := {"variable": {"name": [{"type": "${string}", "description": "The name."}]}}
	count(variable_type_description.deny) == 0 with input as parsed
}

test_a_bare_variable_fails_once_per_missing_attribute if {
	denials := variable_type_description.deny with input as {"variable": {"bare": [{}]}}
	count(denials) == 2
	some msg in denials
	startswith(msg, "variable-type-description: var.bare has no type.")
}

test_a_blank_description_fails if {
	parsed := {"variable": {"name": [{"type": "${string}", "description": "  "}]}}
	count(variable_type_description.deny) == 1 with input as parsed
}

test_an_exception_allows_one_variable if {
	exceptions := [{"rule": "variable-type-description", "resource": "var.bare", "ticket": "PLAT-1"}]
	count(variable_type_description.deny) == 0 with input as {"variable": {"bare": [{}]}} with data.policy_exceptions as exceptions
}

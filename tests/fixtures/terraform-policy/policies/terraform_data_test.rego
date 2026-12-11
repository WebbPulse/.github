# METADATA
# description: Unit tests for the caller fixture policy.
package caller.terraform_data_test

import rego.v1

import data.caller.terraform_data

test_terraform_data_with_input_passes if {
	count(terraform_data.deny) == 0 with input as {"resource": {"terraform_data": {"echo": [{"input": "x"}]}}}
}

test_terraform_data_without_input_fails if {
	count(terraform_data.deny) == 1 with input as {"resource": {"terraform_data": {"echo": [{}]}}}
}

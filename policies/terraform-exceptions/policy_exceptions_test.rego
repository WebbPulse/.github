# METADATA
# description: Unit tests for the exceptions file check.
package terraform.policy_exceptions_test

import rego.v1

import data.terraform.policy_exceptions

test_a_complete_entry_passes if {
	parsed := {"policy_exceptions": [{"rule": "ec2-instance", "resource": "aws_instance.web", "ticket": "PLAT-1"}]}
	count(policy_exceptions.deny) == 0 with input as parsed
}

test_an_empty_list_passes if {
	count(policy_exceptions.deny) == 0 with input as {"policy_exceptions": []}
}

test_a_missing_list_fails if {
	policy_exceptions.deny == {"policy_exceptions: the file must hold a policy_exceptions list."} with input as {"exceptions": []}
}

test_an_entry_without_a_ticket_fails if {
	parsed := {"policy_exceptions": [{"rule": "ec2-instance", "resource": "aws_instance.web", "ticket": " "}]}
	policy_exceptions.deny == {"policy_exceptions: entry 1 needs a non-empty ticket."} with input as parsed
}

test_every_missing_field_is_reported if {
	count(policy_exceptions.deny) == 3 with input as {"policy_exceptions": [{}]}
}

test_a_state_secrets_entry_with_a_reason_passes if {
	entry := {"rule": "state-secrets", "resource": "aws_iam_access_key.smtp", "ticket": "SEC-56", "reason": "SES SMTP needs a key"}
	count(policy_exceptions.deny) == 0 with input as {"policy_exceptions": [entry]}
}

test_a_state_secrets_entry_without_a_reason_fails if {
	entry := {"rule": "state-secrets", "resource": "aws_iam_access_key.smtp", "ticket": "SEC-56", "reason": "  "}
	policy_exceptions.deny == {"policy_exceptions: entry 1 is a state-secrets exception and needs a non-empty reason."} with input as {"policy_exceptions": [entry]}
}

test_other_rules_need_no_reason if {
	entry := {"rule": "ec2-instance", "resource": "aws_instance.web", "ticket": "PLAT-1"}
	count(policy_exceptions.deny) == 0 with input as {"policy_exceptions": [entry]}
}

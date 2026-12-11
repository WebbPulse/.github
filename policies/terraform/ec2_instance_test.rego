# METADATA
# description: Unit tests for ec2-instance.
package terraform.ec2_instance_test

import rego.v1

import data.terraform.ec2_instance

test_an_ec2_instance_fails_with_the_rule_name if {
	denials := ec2_instance.deny with input as {"resource": {"aws_instance": {"web": [{"ami": "x"}]}}}
	count(denials) == 1
	some msg in denials
	startswith(msg, "ec2-instance: aws_instance.web creates EC2 compute.")
}

test_launch_templates_and_auto_scaling_groups_fail if {
	parsed := {"resource": {
		"aws_launch_template": {"t": [{}]},
		"aws_autoscaling_group": {"g": [{}]},
	}}
	count(ec2_instance.deny) == 2 with input as parsed
}

test_serverless_resources_pass if {
	parsed := {"resource": {"aws_lambda_function": {"api": [{}]}, "aws_dynamodb_table": {"t": [{}]}}}
	count(ec2_instance.deny) == 0 with input as parsed
}

test_an_exception_allows_one_instance if {
	parsed := {"resource": {"aws_instance": {"web": [{}], "other": [{}]}}}
	exceptions := [{"rule": "ec2-instance", "resource": "aws_instance.web", "ticket": "PLAT-1"}]
	denials := ec2_instance.deny with input as parsed with data.policy_exceptions as exceptions
	count(denials) == 1
	some msg in denials
	contains(msg, "aws_instance.other")
}

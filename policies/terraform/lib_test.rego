# METADATA
# description: Unit tests for the shared helpers.
package terraform.lib_test

import rego.v1

import data.terraform.lib

test_blocks_flattens_type_name_and_body if {
	parsed := {"resource": {"aws_s3_bucket": {"logs": [{"bucket": "x"}]}}}
	lib.blocks("resource") == [{"type": "aws_s3_bucket", "name": "logs", "body": {"bucket": "x"}}] with input as parsed
}

test_blocks_of_a_missing_kind_is_empty if {
	lib.blocks("data") == [] with input as {}
}

test_address_prefixes_data_sources if {
	lib.address("data", {"type": "aws_iam_policy_document", "name": "d"}) == "data.aws_iam_policy_document.d"
	lib.address("resource", {"type": "aws_instance", "name": "web"}) == "aws_instance.web"
}

test_an_exception_needs_a_ticket if {
	not lib.excepted("ec2-instance", "aws_instance.web") with data.policy_exceptions as [{"rule": "ec2-instance", "resource": "aws_instance.web"}]
	not lib.excepted("ec2-instance", "aws_instance.web") with data.policy_exceptions as [{"rule": "ec2-instance", "resource": "aws_instance.web", "ticket": ""}]
	lib.excepted("ec2-instance", "aws_instance.web") with data.policy_exceptions as [{"rule": "ec2-instance", "resource": "aws_instance.web", "ticket": "PLAT-1"}]
}

test_an_exception_matches_rule_and_resource_exactly if {
	exceptions := [{"rule": "ec2-instance", "resource": "aws_instance.web", "ticket": "PLAT-1"}]
	not lib.excepted("s3-public-acl", "aws_instance.web") with data.policy_exceptions as exceptions
	not lib.excepted("ec2-instance", "aws_instance.other") with data.policy_exceptions as exceptions
}

test_no_exceptions_file_excepts_nothing if {
	not lib.excepted("ec2-instance", "aws_instance.web")
}

# METADATA
# description: Unit tests for s3-public-acl.
package terraform.s3_public_acl_test

import rego.v1

import data.terraform.s3_public_acl

# METADATA
# description: A parsed file with one aws_s3_bucket using this ACL.
bucket(acl) := {"resource": {"aws_s3_bucket": {"logs": [{"bucket": "logs", "acl": acl}]}}}

test_a_public_read_bucket_fails_with_the_rule_name if {
	denials := s3_public_acl.deny with input as bucket("public-read")
	count(denials) == 1
	some msg in denials
	startswith(msg, "s3-public-acl: aws_s3_bucket.logs sets the public canned ACL public-read.")
}

test_every_public_canned_acl_fails if {
	every acl in ["public-read", "public-read-write", "authenticated-read"] {
		count(s3_public_acl.deny) == 1 with input as bucket(acl)
	}
}

test_a_private_bucket_passes if {
	count(s3_public_acl.deny) == 0 with input as bucket("private")
	count(s3_public_acl.deny) == 0 with input as {"resource": {"aws_s3_bucket": {"logs": [{"bucket": "logs"}]}}}
}

test_a_public_bucket_acl_resource_fails if {
	parsed := {"resource": {"aws_s3_bucket_acl": {"a": [{"acl": "public-read-write"}]}}}
	count(s3_public_acl.deny) == 1 with input as parsed
}

test_a_public_access_block_switched_off_fails_per_protection if {
	parsed := {"resource": {"aws_s3_bucket_public_access_block": {"p": [{
		"block_public_acls": false,
		"block_public_policy": true,
		"ignore_public_acls": false,
		"restrict_public_buckets": true,
	}]}}}
	count(s3_public_acl.deny) == 2 with input as parsed
}

test_an_exception_allows_one_bucket if {
	exceptions := [{"rule": "s3-public-acl", "resource": "aws_s3_bucket.logs", "ticket": "PLAT-1"}]
	count(s3_public_acl.deny) == 0 with input as bucket("public-read") with data.policy_exceptions as exceptions
}

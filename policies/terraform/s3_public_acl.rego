# METADATA
# description: >-
#   s3-public-acl. No S3 bucket is granted to the public through a canned ACL,
#   and no public access block switches a protection off.
package terraform.s3_public_acl

import rego.v1

import data.terraform.lib

rule := "s3-public-acl"

public_acls := {"public-read", "public-read-write", "authenticated-read"}

protections := ["block_public_acls", "block_public_policy", "ignore_public_acls", "restrict_public_buckets"]

# METADATA
# description: A bucket or bucket ACL resource set to a public canned ACL.
violations contains {"resource": resource, "problem": problem} if {
	some block in lib.blocks("resource")
	block.type in {"aws_s3_bucket", "aws_s3_bucket_acl"}
	block.body.acl in public_acls
	resource := lib.address("resource", block)
	problem := sprintf("sets the public canned ACL %s", [block.body.acl])
}

# METADATA
# description: A public access block with one of its protections set to false.
violations contains {"resource": resource, "problem": problem} if {
	some block in lib.blocks("resource")
	block.type in {"aws_s3_bucket_public_access_block", "aws_s3_account_public_access_block"}
	some protection in protections
	block.body[protection] == false
	resource := lib.address("resource", block)
	problem := sprintf("sets %s = false", [protection])
}

# METADATA
# description: One message per violation no exception allows.
deny contains msg if {
	some violation in violations
	not lib.excepted(rule, violation.resource)
	msg := lib.message(rule, violation.resource, violation.problem)
}

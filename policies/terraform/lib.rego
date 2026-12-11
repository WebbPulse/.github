# METADATA
# description: >-
#   Helpers the starter policies share: walking the blocks of a Terraform file
#   parsed by conftest's hcl2 parser, and the per-resource exceptions a caller
#   reviews into its repository.
package terraform.lib

import rego.v1

# METADATA
# description: Every block of one kind, such as resource or data, as type, name and body.
blocks(kind) := [block |
	some type, named in object.get(input, kind, {})
	some name, bodies in named
	some body in bodies
	block := {"type": type, "name": name, "body": body}
]

# METADATA
# description: The address a block has in its module, such as aws_s3_bucket.logs or data.x.y.
address(kind, block) := sprintf("%s.%s", [block.type, block.name]) if kind == "resource"

address(kind, block) := sprintf("data.%s.%s", [block.type, block.name]) if kind == "data"

default entries := []

# METADATA
# description: The policy_exceptions list the caller's exceptions file holds.
entries := data.policy_exceptions

# METADATA
# description: True when an exception with a ticket names this rule and address.
excepted(rule, resource) if {
	some exception in entries
	exception.rule == rule
	exception.resource == resource
	is_string(exception.ticket)
	exception.ticket != ""
}

# METADATA
# description: A violation message naming the rule, the address and how to allow it.
message(rule, resource, problem) := sprintf(
	"%s: %s %s. Fix it, or add an exceptions entry with rule %q, resource %q and a ticket.",
	[rule, resource, problem, rule, resource],
)

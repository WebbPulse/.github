# METADATA
# description: >-
#   A caller's own policy, as a policy-directory holds it: every terraform_data
#   resource sets input.
package caller.terraform_data

import rego.v1

# METADATA
# description: One message per terraform_data resource without an input.
deny contains msg if {
	some name, bodies in object.get(input, "resource", {}).terraform_data
	some body in bodies
	not body.input
	msg := sprintf("caller-terraform-data: terraform_data.%s sets no input.", [name])
}

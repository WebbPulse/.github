# METADATA
# description: >-
#   variable-type-description. Every variable declares a type and a non-empty
#   description.
package terraform.variable_type_description

import rego.v1

import data.terraform.lib

rule := "variable-type-description"

# METADATA
# description: One message per variable attribute missing without an exception.
deny contains msg if {
	some name, bodies in object.get(input, "variable", {})
	some body in bodies
	some attribute in ["type", "description"]
	not declared(body, attribute)
	resource := sprintf("var.%s", [name])
	not lib.excepted(rule, resource)
	msg := lib.message(rule, resource, sprintf("has no %s", [attribute]))
}

# METADATA
# description: True when the attribute is set to a non-blank value.
declared(body, attribute) if {
	is_string(body[attribute])
	trim_space(body[attribute]) != ""
}

# METADATA
# description: >-
#   Checks the caller's exceptions file itself: it holds a policy_exceptions
#   list, and every entry names a rule, a resource address and the ticket that
#   reviewed it. A state-secrets entry also gives the reason the secret may sit
#   in state. The workflow runs this package over that file alone.
package terraform.policy_exceptions

import rego.v1

fields := ["rule", "resource", "ticket"]

# METADATA
# description: A file whose policy_exceptions key is missing or not a list.
deny contains "policy_exceptions: the file must hold a policy_exceptions list." if {
	not listed
}

# METADATA
# description: True when the file's policy_exceptions key holds a list.
listed if is_array(input.policy_exceptions)

# METADATA
# description: An entry missing one of rule, resource or ticket, or leaving it blank.
deny contains msg if {
	some index, entry in input.policy_exceptions
	some field in fields
	not filled(entry, field)
	msg := sprintf("policy_exceptions: entry %d needs a non-empty %s.", [index + 1, field])
}

# METADATA
# description: A state-secrets entry without the reason its secret may sit in state.
deny contains msg if {
	some index, entry in input.policy_exceptions
	entry.rule == "state-secrets"
	not filled(entry, "reason")
	msg := sprintf("policy_exceptions: entry %d is a state-secrets exception and needs a non-empty reason.", [index + 1])
}

# METADATA
# description: True when the entry sets the field to a non-blank string.
filled(entry, field) if {
	is_string(entry[field])
	trim_space(entry[field]) != ""
}

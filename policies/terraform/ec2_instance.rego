# METADATA
# description: >-
#   ec2-instance. The estate builds serverless, so no EC2 instance, launch
#   template or Auto Scaling group is created without a reviewed exception.
package terraform.ec2_instance

import rego.v1

import data.terraform.lib

rule := "ec2-instance"

ec2_types := {
	"aws_instance",
	"aws_spot_instance_request",
	"aws_spot_fleet_request",
	"aws_ec2_fleet",
	"aws_launch_template",
	"aws_launch_configuration",
	"aws_autoscaling_group",
}

# METADATA
# description: One message per EC2 compute resource no exception allows.
deny contains msg if {
	some block in lib.blocks("resource")
	block.type in ec2_types
	resource := lib.address("resource", block)
	not lib.excepted(rule, resource)
	msg := lib.message(rule, resource, "creates EC2 compute")
}

variable "bare" {}

resource "aws_s3_bucket" "logs" {
  bucket = "logs"
  acl    = "public-read"
}

data "aws_iam_policy_document" "admin" {
  statement {
    actions   = ["*"]
    resources = ["*"]
  }
}

resource "aws_instance" "web" {
  ami           = "ami-00000000000000000"
  instance_type = "t4g.nano"
}

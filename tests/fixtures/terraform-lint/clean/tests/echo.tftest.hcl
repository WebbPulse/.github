mock_provider "webbpulse" {}

run "echo" {
  command = plan

  assert {
    condition     = terraform_data.echo.input == "terraform-lint"
    error_message = "The echo resource does not carry the default name."
  }
}

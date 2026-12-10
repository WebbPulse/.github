run "echo" {
  command = plan

  assert {
    condition     = terraform_data.echo.input == "a different name"
    error_message = "The echo resource carries the default name, so this test always fails."
  }
}

resource "google_organization_iam_member" "viewer" {
  org_id = "123456789012"
  role   = "roles/viewer"
  member = "group:viewers@example.com"
}

resource "google_project_iam_binding" "project_viewers" {
  project = "example-project"
  role    = "roles/viewer"
  members = ["group:viewers@example.com"]
}

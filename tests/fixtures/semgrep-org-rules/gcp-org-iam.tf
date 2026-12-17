data "google_iam_policy" "organization" {
  binding {
    role    = "roles/viewer"
    members = ["group:viewers@example.com"]
  }
}

# ruleid: gcp-org-iam-authoritative
resource "google_organization_iam_policy" "organization" {
  org_id      = "123456789012"
  policy_data = data.google_iam_policy.organization.policy_data
}

# ruleid: gcp-org-iam-authoritative
resource "google_organization_iam_binding" "viewers" {
  org_id  = "123456789012"
  role    = "roles/viewer"
  members = ["group:viewers@example.com"]
}

# ruleid: gcp-org-iam-member-organization-admin
resource "google_organization_iam_member" "admin" {
  org_id = "123456789012"
  role   = "roles/resourcemanager.organizationAdmin"
  member = "user:admin@example.com"
}

# ok: gcp-org-iam-member-organization-admin
resource "google_organization_iam_member" "viewer" {
  org_id = "123456789012"
  role   = "roles/viewer"
  member = "group:viewers@example.com"
}

# ok: gcp-org-iam-authoritative
resource "google_project_iam_binding" "project_viewers" {
  project = "example-project"
  role    = "roles/viewer"
  members = ["group:viewers@example.com"]
}

# ok: gcp-org-iam-authoritative
resource "google_organization_iam_custom_role" "auditor" {
  org_id      = "123456789012"
  role_id     = "auditor"
  title       = "Auditor"
  permissions = ["resourcemanager.organizations.get"]
}

# Containers only: no secret value goes through Terraform or its state.
resource "google_secret_manager_secret" "this" {
  for_each = local.secret_ids

  secret_id = each.value

  # Pinned: the organisation's location policy refuses automatic replication.
  replication {
    user_managed {
      replicas {
        location = var.region
      }
    }
  }
}

resource "google_secret_manager_secret_iam_member" "runtime" {
  for_each = local.secret_ids

  secret_id = google_secret_manager_secret.this[each.value].id
  role      = "roles/secretmanager.secretAccessor"
  member    = google_service_account.runtime.member
}

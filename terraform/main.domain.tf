# The certificate is issued once the name is a CNAME to ghs.googlehosted.com.
resource "google_cloud_run_domain_mapping" "this" {
  count = var.custom_domain_name != "" ? 1 : 0

  name     = var.custom_domain_name
  location = var.region

  metadata {
    namespace = var.project_id
  }

  spec {
    route_name = google_cloud_run_v2_service.this.name
  }
}

# The domain mapping is made by hand (see the README): only an owner of the domain
# can create one, and the pipeline identity isn't one.
removed {
  from = google_cloud_run_domain_mapping.this

  lifecycle {
    destroy = false
  }
}

# health's failover standby. It has no jobs: AI, Garmin and backups stay on Google.
resource "azurerm_container_app" "this" {
  name                         = "ca-health-dev"
  container_app_environment_id = data.azurerm_container_app_environment.platform.id
  resource_group_name          = data.azurerm_resource_group.this.name
  revision_mode                = "Single"

  # Stated, or every plan proposes clearing what the API reports back.
  workload_profile_name = "Consumption"

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.app.id]
  }

  # `make deploy-standby` maps it to MICROSOFT_SIGN_IN_KEY, so it must be applied first.
  secret {
    name  = local.microsoft_sign_in_key_secret
    value = random_password.microsoft_sign_in_key.result
  }

  ingress {
    # The app's own sign-in stands in front of it, as on Google.
    external_enabled = true
    target_port      = local.port
    transport        = "auto"

    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }

  template {
    # One at most: each save rewrites a single document.
    min_replicas = 0
    max_replicas = 1

    container {
      name   = "health"
      image  = local.placeholder_image
      cpu    = 0.25
      memory = "0.5Gi"

      # No `command`: the image's ENTRYPOINT names the script.
      args = ["serve"]

      dynamic "env" {
        for_each = {
          AZURE_CLIENT_ID   = azurerm_user_assigned_identity.app.client_id
          ENVIRONMENT       = local.environment
          KEY_VAULT_URI     = azurerm_key_vault.this.vault_uri
          LOG_CONTAINER_URL = local.log_container_url
          # Read only by the placeholder image, so the probes find it.
          PORT = tostring(local.port)
        }
        content {
          name  = env.key
          value = env.value
        }
      }

      # Doesn't read storage, or a blob blip restarts the container.
      liveness_probe {
        transport               = "HTTP"
        port                    = local.port
        path                    = "/healthz"
        initial_delay           = 5
        interval_seconds        = 30
        timeout                 = 5
        failure_count_threshold = 3
      }

      readiness_probe {
        transport               = "HTTP"
        port                    = local.port
        path                    = "/readyz"
        interval_seconds        = 10
        timeout                 = 5
        failure_count_threshold = 3
        success_count_threshold = 1
      }
    }
  }

  tags = local.tags

  # `make deploy` owns the image and env after the first revision.
  lifecycle {
    ignore_changes = [
      template[0].container[0].image,
      template[0].container[0].env,
    ]
  }
}

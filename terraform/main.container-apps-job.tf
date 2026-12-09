# The weekly AI insight. A job, not an in-process timer: the app scales to zero.
resource "azurerm_container_app_job" "insight" {
  name                         = local.names.container_app_job.insight
  resource_group_name          = data.azurerm_resource_group.this.name
  container_app_environment_id = data.azurerm_container_app_environment.platform.id

  # Unlike the app, which rejects this argument: a job must state its own region.
  location = data.azurerm_container_app_environment.platform.location

  # Stated, or every plan proposes clearing what the API reports back.
  workload_profile_name = "Consumption"

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.this.id]
  }

  # Generous: a retry costs another DeepSeek call.
  replica_timeout_in_seconds = 300
  replica_retry_limit        = 1

  schedule_trigger_config {
    # Sunday 20:00 UTC: the week is done, and it's ready before the next session.
    cron_expression          = "0 20 * * SUN"
    parallelism              = 1
    replica_completion_count = 1
  }

  template {
    container {
      name   = "insight"
      image  = local.image
      cpu    = local.container_cpu
      memory = local.container_memory

      # `--email` sends it through Resend once saved.
      args = ["insight", "--email"]

      dynamic "env" {
        for_each = local.insight_env
        content {
          name  = env.key
          value = env.value
        }
      }
    }
  }

  tags = local.tags

  # `make deploy` owns the image and env, as for the app.
  lifecycle {
    ignore_changes = [
      template[0].container[0].image,
      template[0].container[0].env,
    ]
  }
}

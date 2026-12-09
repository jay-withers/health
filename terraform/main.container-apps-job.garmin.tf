resource "azurerm_container_app_job" "garmin_sync" {
  name                         = local.names.container_app_job.garmin
  resource_group_name          = data.azurerm_resource_group.this.name
  container_app_environment_id = data.azurerm_container_app_environment.platform.id

  # Unlike the app, which rejects this argument.
  location = data.azurerm_container_app_environment.platform.location

  workload_profile_name = "Consumption"

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.this.id]
  }

  # Generous: a retry costs another round of calls against an unofficial API.
  replica_timeout_in_seconds = 600
  replica_retry_limit        = 1

  schedule_trigger_config {
    # 09:00 UTC: last night's sleep only exists once the watch syncs after waking.
    cron_expression          = "0 9 * * *"
    parallelism              = 1
    replica_completion_count = 1
  }

  template {
    container {
      name   = "garmin-sync"
      image  = local.image
      cpu    = local.container_cpu
      memory = local.container_memory

      args = ["garmin-sync"]

      dynamic "env" {
        for_each = local.common_env
        content {
          name  = env.key
          value = env.value
        }
      }
    }
  }

  tags = local.tags

  lifecycle {
    ignore_changes = [
      template[0].container[0].image,
      template[0].container[0].env,
    ]
  }
}

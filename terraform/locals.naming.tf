locals {
  # Written out from the archived Azure/naming module's formula, so every name
  # is byte-identical to the one it gave.
  name_suffix = "${var.project_name}-${var.environment}"

  names = {
    container_app          = substr("ca-${local.name_suffix}", 0, 32)
    key_vault              = substr("kv-${local.name_suffix}", 0, 24)
    resource_group         = substr("rg-${local.name_suffix}", 0, 90)
    storage_account        = substr("st${var.project_name}${var.environment}", 0, 24)
    user_assigned_identity = substr("uai-${local.name_suffix}", 0, 128)

    # The workload suffix is how the job-failure alert and heartbeat check find a job.
    container_app_job = {
      for workload in ["insight", "garmin", "backup"] :
      workload => substr("caj-${local.name_suffix}-${workload}", 0, 32)
    }
  }
}

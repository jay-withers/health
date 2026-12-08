locals {
  # Resource names, written out rather than taken from the archived
  # Azure/naming/azurerm registry module. Each is that module's formula
  # (0.4.4, no prefix): `<abbreviation>-<project>-<environment>`, or
  # `st<project><environment>` for the storage account, which allows no
  # dashes, cut to the resource's length limit, so every name is
  # byte-identical to the one the module gave. Both parts are validated
  # non-empty and lowercase, so nothing needs the module's `compact` or
  # `lower`. Nothing used the module's random `name_unique`.
  name_suffix = "${var.project_name}-${var.environment}"

  names = {
    container_app          = substr("ca-${local.name_suffix}", 0, 32)
    key_vault              = substr("kv-${local.name_suffix}", 0, 24)
    resource_group         = substr("rg-${local.name_suffix}", 0, 90)
    storage_account        = substr("st${var.project_name}${var.environment}", 0, 24)
    user_assigned_identity = substr("uai-${local.name_suffix}", 0, 128)

    # A job's name carries its workload, caj-<project>-<env>-<workload>: the
    # platform's job-failure alert and observability's heartbeat check learn
    # jobs by it.
    container_app_job = {
      for workload in ["insight", "garmin", "backup"] :
      workload => substr("caj-${local.name_suffix}-${workload}", 0, 32)
    }
  }
}

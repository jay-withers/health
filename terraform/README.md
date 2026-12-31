# terraform

<!-- BEGIN_TF_DOCS -->
## Requirements

| Name | Version |
| ---- | ------- |
| <a name="requirement_terraform"></a> [terraform](#requirement\_terraform) | >= 1.9 |
| <a name="requirement_google"></a> [google](#requirement\_google) | ~> 8.0 |

## Providers

| Name | Version |
| ---- | ------- |
| <a name="provider_google"></a> [google](#provider\_google) | ~> 8.0 |

## Modules

No modules.

## Resources

| Name | Type |
| ---- | ---- |
| [google_cloud_run_v2_job.backup](https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/cloud_run_v2_job) | resource |
| [google_cloud_run_v2_job.failback](https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/cloud_run_v2_job) | resource |
| [google_cloud_run_v2_job.garmin](https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/cloud_run_v2_job) | resource |
| [google_cloud_run_v2_job.insight](https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/cloud_run_v2_job) | resource |
| [google_cloud_run_v2_job.replicate](https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/cloud_run_v2_job) | resource |
| [google_cloud_run_v2_job_iam_member.backup_scheduler](https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/cloud_run_v2_job_iam_member) | resource |
| [google_cloud_run_v2_job_iam_member.garmin_scheduler](https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/cloud_run_v2_job_iam_member) | resource |
| [google_cloud_run_v2_job_iam_member.insight_scheduler](https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/cloud_run_v2_job_iam_member) | resource |
| [google_cloud_run_v2_job_iam_member.replicate_scheduler](https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/cloud_run_v2_job_iam_member) | resource |
| [google_cloud_run_v2_service.this](https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/cloud_run_v2_service) | resource |
| [google_cloud_run_v2_service_iam_member.public](https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/cloud_run_v2_service_iam_member) | resource |
| [google_cloud_scheduler_job.backup](https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/cloud_scheduler_job) | resource |
| [google_cloud_scheduler_job.garmin](https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/cloud_scheduler_job) | resource |
| [google_cloud_scheduler_job.insight](https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/cloud_scheduler_job) | resource |
| [google_cloud_scheduler_job.replicate](https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/cloud_scheduler_job) | resource |
| [google_logging_metric.backup_succeeded](https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/logging_metric) | resource |
| [google_logging_metric.replica_current](https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/logging_metric) | resource |
| [google_logging_metric.visitor_requests](https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/logging_metric) | resource |
| [google_monitoring_alert_policy.backup_missing](https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/monitoring_alert_policy) | resource |
| [google_monitoring_alert_policy.replica_behind](https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/monitoring_alert_policy) | resource |
| [google_monitoring_alert_policy.service_crashed](https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/monitoring_alert_policy) | resource |
| [google_monitoring_notification_channel.email](https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/monitoring_notification_channel) | resource |
| [google_secret_manager_secret.this](https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/secret_manager_secret) | resource |
| [google_secret_manager_secret_iam_member.runtime](https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/secret_manager_secret_iam_member) | resource |
| [google_service_account.runtime](https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/service_account) | resource |
| [google_service_account.scheduler](https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/service_account) | resource |
| [google_storage_bucket.log](https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/storage_bucket) | resource |
| [google_storage_bucket_iam_member.administrators](https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/storage_bucket_iam_member) | resource |
| [google_storage_bucket_iam_member.runtime](https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/storage_bucket_iam_member) | resource |

## Inputs

| Name | Description | Type | Default | Required |
| ---- | ----------- | ---- | ------- | :------: |
| <a name="input_administrators"></a> [administrators](#input\_administrators) | IAM members (e.g. `user:someone@example.com`) granted read and write on the log bucket's objects, for `make import`, `make show` and the migration. | `set(string)` | `[]` | no |
| <a name="input_alert_email_address"></a> [alert\_email\_address](#input\_alert\_email\_address) | Where monitoring alerts are emailed. Not committed: CI reads it from the TF\_VAR\_ALERT\_EMAIL\_ADDRESS secret on the `dev` environment; a local plan needs TF\_VAR\_alert\_email\_address exported. | `string` | n/a | yes |
| <a name="input_backup_age_recipient"></a> [backup\_age\_recipient](#input\_backup\_age\_recipient) | The owner's age public key (`age1...`). Every backup is encrypted to it, and its private half stays offline. Empty leaves the backup job failing until it is set. | `string` | `""` | no |
| <a name="input_backup_bucket"></a> [backup\_bucket](#input\_backup\_bucket) | The R2 bucket the backup job writes to (the cloudflare repo's `jw-app-backups`). Empty turns the backup job's selfcheck checks off, and its runs fail as not configured. | `string` | `""` | no |
| <a name="input_backup_r2_endpoint"></a> [backup\_r2\_endpoint](#input\_backup\_r2\_endpoint) | The bucket's S3 endpoint, `https://<account id>.eu.r2.cloudflarestorage.com` (the cloudflare repo's `backup_bucket` output). Empty leaves the backup job failing until it is set. | `string` | `""` | no |
| <a name="input_custom_domain_name"></a> [custom\_domain\_name](#input\_custom\_domain\_name) | Hostname of the service's hand-made domain mapping, used by Google sign-in and in the links it emails. Empty uses the `run.app` address. | `string` | `""` | no |
| <a name="input_environment"></a> [environment](#input\_environment) | Deployment environment. | `string` | n/a | yes |
| <a name="input_failover_url"></a> [failover\_url](#input\_failover\_url) | Address of the Cloudflare Worker that knows which cloud is active. Empty turns copying to the Azure standby off. Follow the README's steps to set or empty it: a deploy must follow, and a rollback doesn't undo it. | `string` | `""` | no |
| <a name="input_image_proxy"></a> [image\_proxy](#input\_image\_proxy) | gcp-landingzone's Artifact Registry proxy of ghcr.io (its `repository` output): Cloud Run can't pull from ghcr.io itself. | `string` | `"europe-west1-docker.pkg.dev/jaywithers-platform/ghcr"` | no |
| <a name="input_insight_email_from"></a> [insight\_email\_from](#input\_insight\_email\_from) | Sender of the weekly insight email, e.g. `Health <insights@jaywithers.uk>`. Must be on a domain verified in Resend. The recipient is the secret `INSIGHT-EMAIL-TO`, not a variable, so the address stays out of the repository and the state. | `string` | `""` | no |
| <a name="input_project_id"></a> [project\_id](#input\_project\_id) | The Google Cloud project, created by gcp-landingzone. The log bucket is named after it. | `string` | n/a | yes |
| <a name="input_region"></a> [region](#input\_region) | Region of everything. Domain mappings need one that supports them, as europe-west1 does. | `string` | `"europe-west1"` | no |
| <a name="input_replica"></a> [replica](#input\_replica) | Where saves are copied on Azure, and as whom: terraform/standby's `log_container_url`, `tenant_id` and `replicator_client_id` outputs. Unused while `failover_url` is empty. | <pre>object({<br/>    container_url = string<br/>    tenant_id     = string<br/>    client_id     = string<br/>  })</pre> | <pre>{<br/>  "client_id": "",<br/>  "container_url": "",<br/>  "tenant_id": ""<br/>}</pre> | no |

## Outputs

| Name | Description |
| ---- | ----------- |
| <a name="output_app_url"></a> [app\_url](#output\_app\_url) | The service's own `run.app` URL, which works whatever DNS says. |
| <a name="output_backup_age_recipient"></a> [backup\_age\_recipient](#output\_backup\_age\_recipient) | The owner's age public key, which `make deploy` sets on the backup job. |
| <a name="output_backup_bucket"></a> [backup\_bucket](#output\_backup\_bucket) | The backup job's R2 bucket, which `make deploy` sets on it. |
| <a name="output_backup_r2_endpoint"></a> [backup\_r2\_endpoint](#output\_backup\_r2\_endpoint) | The backup bucket's S3 endpoint, which `make deploy` sets on the backup job. |
| <a name="output_failover_env"></a> [failover\_env](#output\_failover\_env) | The failover settings as `NAME=value` pairs, for `make deploy` and the targets that save to the deployed log. Never empty: off, the values are. |
| <a name="output_image_repository"></a> [image\_repository](#output\_image\_repository) | The app's image, untagged, as Cloud Run pulls it through the proxy. |
| <a name="output_insight_email_from"></a> [insight\_email\_from](#output\_insight\_email\_from) | Sender of the weekly insight email, for `make deploy`. |
| <a name="output_job_backup_name"></a> [job\_backup\_name](#output\_job\_backup\_name) | The nightly backup job. |
| <a name="output_job_failback_name"></a> [job\_failback\_name](#output\_job\_failback\_name) | The job `make failback` runs. |
| <a name="output_job_garmin_name"></a> [job\_garmin\_name](#output\_job\_garmin\_name) | The daily Garmin sync job. |
| <a name="output_job_insight_name"></a> [job\_insight\_name](#output\_job\_insight\_name) | The weekly insight job. |
| <a name="output_job_replicate_name"></a> [job\_replicate\_name](#output\_job\_replicate\_name) | The hourly job that catches up copies to the Azure standby. |
| <a name="output_project_id"></a> [project\_id](#output\_project\_id) | The project, for `gcloud` and for `GCP_PROJECT` when the CLI runs locally. |
| <a name="output_public_url"></a> [public\_url](#output\_public\_url) | Where people open the app, for `make deploy`: Google sign-in returns there and the insight email links to it. |
| <a name="output_region"></a> [region](#output\_region) | Region of the service and jobs. |
| <a name="output_service_name"></a> [service\_name](#output\_service\_name) | The Cloud Run service, which `make deploy` updates. |
| <a name="output_state_bucket"></a> [state\_bucket](#output\_state\_bucket) | The bucket holding the training log. |
<!-- END_TF_DOCS -->

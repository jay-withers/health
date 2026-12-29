environment = "dev"
project_id  = "jaywithers-health-dev"

custom_domain_name = "health.jaywithers.uk"

insight_email_from = "Health <insights@jaywithers.uk>"

# The owner's age public key; its private half is in their password manager only.
backup_bucket        = "jw-app-backups"
backup_r2_endpoint   = "https://4984ee9defcc3f275ef47f477222beba.eu.r2.cloudflarestorage.com"
backup_age_recipient = "age1fkakxklnyl37d64j8e3g3y3llsgjqrc9cqpch7ltkp3gef7a2qmqwvq7ry"

# Follow the README's "Failing over to Azure" to change it: a deploy must follow.
failover_url = "https://health-failover.jaywithers.uk"

# terraform/standby's outputs.
replica = {
  container_url = "https://sthealthdevvzb0.blob.core.windows.net/log"
  tenant_id     = "28196807-fbf1-46c7-b662-310b49e6b582"
  client_id     = "795c0364-2931-45f4-a616-893fd3a4f79a"
}

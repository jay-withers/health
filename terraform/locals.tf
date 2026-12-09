locals {
  default_tags = {
    environment = var.environment
    managed-by  = "terraform"
  }

  tags = merge(local.default_tags, var.tags)
}

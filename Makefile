TF_DIR := terraform
ENV ?= dev

IMAGE_REGISTRY ?= ghcr.io/jay-withers/health
IMAGE_TAG ?= $(shell git rev-parse --short HEAD)
# `file` means the ?= default fired rather than the caller passing one.
IMAGE_TAG_EXPLICIT := $(filter-out file,$(origin IMAGE_TAG))
# Release images up to v0.51.2 predate the rename and live under the old name.
LEGACY_IMAGE := ghcr.io/jay-withers/gym-log/gymlog
LAST_LEGACY_TAG := v0.51.2
IS_LEGACY_TAG = $(shell echo '$(IMAGE_TAG)' | grep -qE '^v[0-9]' \
	&& [ "$$(printf '%s\n' $(LAST_LEGACY_TAG) '$(IMAGE_TAG)' | sort -V | tail -n 1)" = $(LAST_LEGACY_TAG) ] \
	&& echo yes)
IMAGE = $(if $(IS_LEGACY_TAG),$(LEGACY_IMAGE),$(IMAGE_REGISTRY)/health)

.DEFAULT_GOAL := help

.PHONY: help install lint test e2e typecheck run seed build push deploy deployed-tag smoke url logs import show insight insight-local garmin-sync garmin-sync-local init fmt validate plan apply secrets

help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-12s\033[0m %s\n", $$1, $$2}'

install: ## Install mise tools, pre-commit hooks and Python dependencies
	mise install
	pre-commit install
	pre-commit install --hook-type commit-msg
	uv sync --extra dev

test: ## Run the test suite
	# --extra dev: pytest is an extra, which `uv run` doesn't install.
	uv run --extra dev pytest

# `--with-deps` is left to CI: it needs root for apt.
e2e: ## Install Playwright's Chromium and run the browser tests in tests/e2e/
	uv run --extra dev playwright install chromium
	uv run --extra dev pytest tests/e2e

typecheck: ## Type-check src/ and tests/ with mypy (config in pyproject.toml)
	uv run --extra dev mypy

lint: ## Run every pre-commit hook against every file
	pre-commit run --all-files

# Browsers treat localhost as secure, so the Secure cookie works over http.
run: ## Serve locally on PORT (default 8000) against a local log file
	APP_PASSCODE=$${APP_PASSCODE:-local} uv run health serve --reload --port "$(or $(PORT),8000)"

# STATE_CONTAINER_URL is cleared so this never overwrites the real log.
seed: ## Write a sample log to the local file (FORCE=1 replaces an existing one)
	@STATE_CONTAINER_URL= uv run health seed $(if $(FORCE),--force,) || { \
		echo "hint: make seed FORCE=1   # replaces the existing local log" >&2; \
		exit 1; }

# Against the real blob: needs Storage Blob Data Contributor on the container.
import: ## Import a block from an .xlsx (FILE=path, NAME=label)
	@if [ -z "$(FILE)" ]; then echo "error: pass FILE=/path/to/Gym_3.xlsx" >&2; exit 1; fi
	STATE_CONTAINER_URL="$$(terraform -chdir=$(TF_DIR) output -raw state_container_url)" \
		uv run health import "$(FILE)" --name "$(NAME)"

show: ## Print the deployed training log as JSON
	STATE_CONTAINER_URL="$$(terraform -chdir=$(TF_DIR) output -raw state_container_url)" \
		uv run health show

# Container Apps runs amd64 only; an arm64 image crash-loops with exec format error.
build: ## Build the image for linux/amd64 (set IMAGE_TAG, defaults to the git SHA)
	docker buildx build --platform linux/amd64 --load \
		-t $(IMAGE_REGISTRY)/health:$(IMAGE_TAG) .

push: ## Push the image to ghcr.io (needs write:packages)
	gh auth token | docker login ghcr.io -u $$(gh api user --jq .login) --password-stdin
	docker push $(IMAGE_REGISTRY)/health:$(IMAGE_TAG)

# No default tag: the local SHA may never have been pushed.
deploy: ## Roll an image tag onto the app and every job (IMAGE_TAG required)
	@if [ -z "$(IMAGE_TAG_EXPLICIT)" ]; then \
		echo "error: pass a tag explicitly, e.g. make deploy IMAGE_TAG=v0.1.0" >&2; exit 1; fi
	@case "$(IMAGE_TAG)" in latest|main|unset) \
		echo "error: $(IMAGE_TAG) is a moving tag. Container Apps only creates a revision when the template changes, so re-pushing one deploys nothing and reports success." >&2; exit 1;; esac
	terraform -chdir=$(TF_DIR) init -reconfigure -backend-config=backends/$(ENV).hcl
	az containerapp update \
		--name "$$(terraform -chdir=$(TF_DIR) output -raw container_app_name)" \
		--resource-group "$$(terraform -chdir=$(TF_DIR) output -raw resource_group_name)" \
		--image $(IMAGE):$(IMAGE_TAG) \
		--set-env-vars IMAGE_TAG=$(IMAGE_TAG) \
		STATE_CONTAINER_URL="$$(terraform -chdir=$(TF_DIR) output -raw state_container_url)"
	az containerapp job update \
		--name "$$(terraform -chdir=$(TF_DIR) output -raw container_app_job_name)" \
		--resource-group "$$(terraform -chdir=$(TF_DIR) output -raw resource_group_name)" \
		--image $(IMAGE):$(IMAGE_TAG) \
		--set-env-vars IMAGE_TAG=$(IMAGE_TAG) \
		STATE_CONTAINER_URL="$$(terraform -chdir=$(TF_DIR) output -raw state_container_url)" \
		INSIGHT_EMAIL_FROM="$$(terraform -chdir=$(TF_DIR) output -raw insight_email_from)" \
		PUBLIC_URL="$$(terraform -chdir=$(TF_DIR) output -raw public_url)"
	az containerapp job update \
		--name "$$(terraform -chdir=$(TF_DIR) output -raw container_app_job_garmin_name)" \
		--resource-group "$$(terraform -chdir=$(TF_DIR) output -raw resource_group_name)" \
		--image $(IMAGE):$(IMAGE_TAG) \
		--set-env-vars IMAGE_TAG=$(IMAGE_TAG) \
		STATE_CONTAINER_URL="$$(terraform -chdir=$(TF_DIR) output -raw state_container_url)"
	az containerapp job update \
		--name "$$(terraform -chdir=$(TF_DIR) output -raw container_app_job_backup_name)" \
		--resource-group "$$(terraform -chdir=$(TF_DIR) output -raw resource_group_name)" \
		--image $(IMAGE):$(IMAGE_TAG) \
		--set-env-vars IMAGE_TAG=$(IMAGE_TAG) \
		STATE_CONTAINER_URL="$$(terraform -chdir=$(TF_DIR) output -raw state_container_url)" \
		BACKUP_BUCKET="$$(terraform -chdir=$(TF_DIR) output -raw backup_bucket)" \
		BACKUP_R2_ENDPOINT="$$(terraform -chdir=$(TF_DIR) output -raw backup_r2_endpoint)" \
		BACKUP_AGE_RECIPIENT="$$(terraform -chdir=$(TF_DIR) output -raw backup_age_recipient)"

# Empty while the app still runs Terraform's placeholder image.
deployed-tag: ## Print the image tag live on the app
	@terraform -chdir=$(TF_DIR) init -reconfigure -backend-config=backends/$(ENV).hcl >/dev/null
	@az containerapp show \
		--name "$$(terraform -chdir=$(TF_DIR) output -raw container_app_name)" \
		--resource-group "$$(terraform -chdir=$(TF_DIR) output -raw resource_group_name)" \
		--query 'properties.template.containers[0].image' -o tsv \
		| sed -n -e 's|^$(IMAGE_REGISTRY)/health:||p' -e 's|^$(LEGACY_IMAGE):||p'

# The shared smoke.sh, at the commit cd-publish pins the deploy workflow to.
WORKFLOWS_SHA = $(shell sed -n 's|.*container-apps-deploy\.yml@\([0-9a-f]\{40\}\).*|\1|p' .github/workflows/cd-publish.yml | head -n 1)
SMOKE_SH_URL = https://raw.githubusercontent.com/jay-withers/workflows/$(WORKFLOWS_SHA)/scripts/smoke.sh

smoke: ## Check IMAGE_TAG is live and ready on the app, and selfcheck every job (IMAGE_TAG required)
	@if [ -z "$(IMAGE_TAG_EXPLICIT)" ]; then \
		echo "error: pass the tag to check, e.g. make smoke IMAGE_TAG=v0.1.0" >&2; exit 1; fi
	@terraform -chdir=$(TF_DIR) init -reconfigure -backend-config=backends/$(ENV).hcl >/dev/null
	@[ -n "$(WORKFLOWS_SHA)" ] || { echo "smoke: no container-apps-deploy.yml@<sha> pin in .github/workflows/cd-publish.yml" >&2; exit 1; }
	@script="$$(mktemp)"; trap 'rm -f "$$script"' EXIT; \
	curl -fsSL --retry 3 -o "$$script" "$(SMOKE_SH_URL)" || { echo "smoke: can't fetch $(SMOKE_SH_URL)" >&2; exit 1; }; \
	bash "$$script" $(IMAGE_TAG) \
		"$$(terraform -chdir=$(TF_DIR) output -raw resource_group_name)" \
		$(IMAGE) \
		app:"$$(terraform -chdir=$(TF_DIR) output -raw container_app_name)" \
		job:"$$(terraform -chdir=$(TF_DIR) output -raw container_app_job_name)" \
		job:"$$(terraform -chdir=$(TF_DIR) output -raw container_app_job_garmin_name)" \
		job:"$$(terraform -chdir=$(TF_DIR) output -raw container_app_job_backup_name)"

url: ## Print the application's URL
	@terraform -chdir=$(TF_DIR) output -raw app_url; echo

logs: ## Tail the deployed app's logs
	az containerapp logs show \
		--name "$$(terraform -chdir=$(TF_DIR) output -raw container_app_name)" \
		--resource-group "$$(terraform -chdir=$(TF_DIR) output -raw resource_group_name)" \
		--container gymlog --follow

secrets: ## Print the az commands that populate this project's Key Vault
	@echo "az keyvault secret set --vault-name $$(terraform -chdir=$(TF_DIR) output -raw key_vault_name) --name APP-PASSCODE --value <passcode>"
	@echo "az keyvault secret set --vault-name $$(terraform -chdir=$(TF_DIR) output -raw key_vault_name) --name DEEPSEEK-API-KEY --value <api-key>"
	@echo "az keyvault secret set --vault-name $$(terraform -chdir=$(TF_DIR) output -raw key_vault_name) --name GARMIN-EMAIL --value <email>"
	@echo "az keyvault secret set --vault-name $$(terraform -chdir=$(TF_DIR) output -raw key_vault_name) --name GARMIN-PASSWORD --value <password>"
	@echo "az keyvault secret set --vault-name $$(terraform -chdir=$(TF_DIR) output -raw key_vault_name) --name RESEND-API-KEY --value <api-key>"
	@echo "az keyvault secret set --vault-name $$(terraform -chdir=$(TF_DIR) output -raw key_vault_name) --name INSIGHT-EMAIL-TO --value <email>"
	@echo "az keyvault secret set --vault-name $$(terraform -chdir=$(TF_DIR) output -raw key_vault_name) --name R2-ACCESS-KEY-ID --value <r2 access key id>"
	@echo "az keyvault secret set --vault-name $$(terraform -chdir=$(TF_DIR) output -raw key_vault_name) --name R2-SECRET-ACCESS-KEY --value <r2 secret access key>"
	@echo "uv run python -c 'from pyrage import x25519; print(x25519.Identity.generate())' | az keyvault secret set --vault-name $$(terraform -chdir=$(TF_DIR) output -raw key_vault_name) --name BACKUP-AGE-DRILL-KEY --file /dev/stdin -o none"

insight: ## Generate a weekly insight against the real blob (needs DEEPSEEK-API-KEY in Key Vault)
	STATE_CONTAINER_URL="$$(terraform -chdir=$(TF_DIR) output -raw state_container_url)" \
		uv run health insight

insight-local: ## Generate a weekly insight against the local log (needs DEEPSEEK_API_KEY)
	STATE_CONTAINER_URL= uv run health insight

# DAYS= backfills: the daily job's window never re-fetches older records.
garmin-sync: ## Sync the trailing GARMIN_SYNC_DAYS from Garmin against the real blob (DAYS=N to widen, needs GARMIN-EMAIL/PASSWORD in Key Vault)
	STATE_CONTAINER_URL="$$(terraform -chdir=$(TF_DIR) output -raw state_container_url)" \
		uv run health garmin-sync $(if $(DAYS),--days $(DAYS))

garmin-sync-local: ## Sync the trailing GARMIN_SYNC_DAYS from Garmin against the local log (DAYS=N to widen, needs GARMIN_EMAIL/GARMIN_PASSWORD)
	STATE_CONTAINER_URL= uv run health garmin-sync $(if $(DAYS),--days $(DAYS))

init: ## terraform init, without configuring the state backend
	terraform -chdir=$(TF_DIR) init -backend=false

fmt: ## terraform fmt -recursive
	terraform -chdir=$(TF_DIR) fmt -recursive

validate: init ## terraform init + validate (no Azure credentials needed)
	terraform -chdir=$(TF_DIR) validate

plan: ## terraform init + plan
	terraform -chdir=$(TF_DIR) init -reconfigure -backend-config=backends/$(ENV).hcl
	terraform -chdir=$(TF_DIR) plan -var-file=environments/$(ENV).tfvars

apply: ## terraform init + apply
	terraform -chdir=$(TF_DIR) init -reconfigure -backend-config=backends/$(ENV).hcl
	terraform -chdir=$(TF_DIR) apply -var-file=environments/$(ENV).tfvars

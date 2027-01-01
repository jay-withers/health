TF_DIR := terraform
ENV ?= dev

IMAGE_REGISTRY ?= ghcr.io/jay-withers/health
IMAGE_TAG ?= $(shell git rev-parse --short HEAD)
# `file` means the ?= default fired rather than the caller passing one.
IMAGE_TAG_EXPLICIT := $(if $(strip $(IMAGE_TAG)),$(filter-out file,$(origin IMAGE_TAG)))

TF_OUTPUT = terraform -chdir=$(TF_DIR) output -raw
TF_INIT = terraform -chdir=$(TF_DIR) init -reconfigure -backend-config=backends/$(ENV).hcl
GCP_WHERE = --project "$$($(TF_OUTPUT) project_id)" --region "$$($(TF_OUTPUT) region)"
# The deployed log, for the targets that run the CLI here against it. Without both
# values the CLI would quietly work on the local file, so the recipe stops.
LIVE = project="$$($(TF_OUTPUT) project_id)" && bucket="$$($(TF_OUTPUT) state_bucket)" \
	&& failover="$$($(TF_OUTPUT) failover_env)" \
	&& [ -n "$$project" ] && [ -n "$$bucket" ] && [ -n "$$failover" ] \
	|| { echo "error: no project_id, state_bucket and failover_env from terraform output (make init)" >&2; exit 1; }; \
	export $$(printf %s "$$failover" | tr , " "); \
	GCP_PROJECT="$$project" STATE_BUCKET="$$bucket"

comma := ,

STANDBY_DIR := terraform/standby
STANDBY_INIT = terraform -chdir=$(STANDBY_DIR) init -reconfigure -input=false
# `out <name>` prints one of the standby's outputs, or ends the recipe. Read each into a
# variable of its own first: among a command's arguments, a failed read would go unseen.
# Only microsoft_client_id may be empty, which turns Microsoft sign-in off.
STANDBY_OUT = set -eu; out() { \
	v="$$(terraform -chdir=$(STANDBY_DIR) output -raw "$$1")" && { [ -n "$$v" ] || [ "$$1" = microsoft_client_id ]; } \
		|| { echo "error: can't read $$1 from the standby's Terraform: run cd-terraform-standby first" >&2; exit 1; }; \
	printf %s "$$v"; }

define TAG_GUARD
@if [ -z "$(IMAGE_TAG_EXPLICIT)" ]; then \
	echo "error: pass a tag explicitly, e.g. make $@ IMAGE_TAG=v0.1.0" >&2; exit 1; fi
@case "$(IMAGE_TAG)" in latest|main|unset) \
	echo "error: $(IMAGE_TAG) is a moving tag, so a rollback couldn't say what was live." >&2; exit 1;; esac
endef

.DEFAULT_GOAL := help

.PHONY: help install lint test e2e typecheck run seed restore-local build push deploy deployed-tag smoke url logs deploy-standby deployed-tag-standby smoke-standby secrets-standby microsoft-sign-in failback import show insight insight-local garmin-sync garmin-sync-local init fmt validate plan apply secrets

help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-20s\033[0m %s\n", $$1, $$2}'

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
# This machine only: that passcode is public, and a restored log is the real one.
# The stores are cleared so an edit here never reaches the live log.
run: ## Serve locally on PORT (default 8000) against a local log file (BIND=0.0.0.0 for other devices)
	STATE_BUCKET= LOG_CONTAINER_URL= APP_PASSCODE=$${APP_PASSCODE:-local} uv run health serve --reload --host "$(or $(BIND),127.0.0.1)" --port "$(or $(PORT),8000)"

# STATE_BUCKET is cleared so this never overwrites the real log.
seed: ## Write a sample log to the local file (FORCE=1 replaces an existing one)
	@STATE_BUCKET= uv run health seed $(if $(FORCE),--force,) || { \
		echo "hint: make seed FORCE=1   # replaces the existing local log" >&2; \
		exit 1; }

# Asks for the owner's age key, so it is never on a command line. Then `make run`.
restore-local: ## Decrypt a downloaded backup into the local log (FILE=gymlog.json.age, CHAT=chat.json.age, FORCE=1 to replace)
	@if [ -z "$(FILE)" ]; then echo "error: pass FILE=/path/to/gymlog.json.age" >&2; exit 1; fi
	STATE_BUCKET= uv run health restore "$(FILE)" $(if $(CHAT),--chat "$(CHAT)") $(if $(FORCE),--force)

# Against the real bucket, as your own `gcloud auth application-default login`.
import: ## Import a block from an .xlsx (FILE=path, NAME=label)
	@if [ -z "$(FILE)" ]; then echo "error: pass FILE=/path/to/Gym_3.xlsx" >&2; exit 1; fi
	$(LIVE) uv run health import "$(FILE)" --name "$(NAME)"

show: ## Print the deployed training log as JSON
	$(LIVE) uv run health show

# Cloud Run runs amd64 only; an arm64 image fails with exec format error.
build: ## Build the image for linux/amd64 (set IMAGE_TAG, defaults to the git SHA)
	docker buildx build --platform linux/amd64 --load \
		-t $(IMAGE_REGISTRY)/health:$(IMAGE_TAG) .

push: ## Push the image to ghcr.io (needs write:packages)
	gh auth token | docker login ghcr.io -u $$(gh api user --jq .login) --password-stdin
	docker push $(IMAGE_REGISTRY)/health:$(IMAGE_TAG)

# No default tag: the local SHA may never have been pushed.
deploy: ## Roll an image tag onto the service and every job (IMAGE_TAG required)
	$(TAG_GUARD)
	$(TF_INIT)
	@if [ -z "$$($(TF_OUTPUT) failover_env)" ]; then \
		echo "error: Terraform has no failover_env output yet: run cd-terraform first." >&2; exit 1; fi
	public_url="$$($(TF_OUTPUT) public_url)"; \
	if [ -z "$$public_url" ]; then \
		echo "error: Terraform has no public_url output yet: run cd-terraform first." >&2; exit 1; fi; \
	gcloud run services update "$$($(TF_OUTPUT) service_name)" $(GCP_WHERE) \
		--image "$$($(TF_OUTPUT) image_repository):$(IMAGE_TAG)" \
		--update-env-vars "IMAGE_TAG=$(IMAGE_TAG),STATE_BUCKET=$$($(TF_OUTPUT) state_bucket),PUBLIC_URL=$$public_url,$$($(TF_OUTPUT) failover_env)"
	gcloud run jobs update "$$($(TF_OUTPUT) job_insight_name)" $(GCP_WHERE) \
		--image "$$($(TF_OUTPUT) image_repository):$(IMAGE_TAG)" \
		--update-env-vars "IMAGE_TAG=$(IMAGE_TAG),STATE_BUCKET=$$($(TF_OUTPUT) state_bucket),INSIGHT_EMAIL_FROM=$$($(TF_OUTPUT) insight_email_from),PUBLIC_URL=$$($(TF_OUTPUT) public_url),$$($(TF_OUTPUT) failover_env)"
	gcloud run jobs update "$$($(TF_OUTPUT) job_garmin_name)" $(GCP_WHERE) \
		--image "$$($(TF_OUTPUT) image_repository):$(IMAGE_TAG)" \
		--update-env-vars "IMAGE_TAG=$(IMAGE_TAG),STATE_BUCKET=$$($(TF_OUTPUT) state_bucket),$$($(TF_OUTPUT) failover_env)"
	gcloud run jobs update "$$($(TF_OUTPUT) job_backup_name)" $(GCP_WHERE) \
		--image "$$($(TF_OUTPUT) image_repository):$(IMAGE_TAG)" \
		--update-env-vars "IMAGE_TAG=$(IMAGE_TAG),STATE_BUCKET=$$($(TF_OUTPUT) state_bucket),BACKUP_BUCKET=$$($(TF_OUTPUT) backup_bucket),BACKUP_R2_ENDPOINT=$$($(TF_OUTPUT) backup_r2_endpoint),BACKUP_AGE_RECIPIENT=$$($(TF_OUTPUT) backup_age_recipient)"
	gcloud run jobs update "$$($(TF_OUTPUT) job_replicate_name)" $(GCP_WHERE) \
		--image "$$($(TF_OUTPUT) image_repository):$(IMAGE_TAG)" \
		--update-env-vars "IMAGE_TAG=$(IMAGE_TAG),STATE_BUCKET=$$($(TF_OUTPUT) state_bucket),$$($(TF_OUTPUT) failover_env)"
	gcloud run jobs update "$$($(TF_OUTPUT) job_failback_name)" $(GCP_WHERE) \
		--image "$$($(TF_OUTPUT) image_repository):$(IMAGE_TAG)" \
		--update-env-vars "IMAGE_TAG=$(IMAGE_TAG),STATE_BUCKET=$$($(TF_OUTPUT) state_bucket),$$($(TF_OUTPUT) failover_env)"

# Empty while the service still runs Terraform's placeholder image.
deployed-tag: ## Print the image tag live on the service
	@$(TF_INIT) >/dev/null
	@gcloud run services describe "$$($(TF_OUTPUT) service_name)" $(GCP_WHERE) \
		--format='value(spec.template.spec.containers[0].image)' \
		| sed -n "s|^$$($(TF_OUTPUT) image_repository):||p"

# The shared script, at the commit cd-publish pins the deploy workflow to.
WORKFLOWS_SHA = $(shell sed -n 's|.*container-apps-deploy\.yml@\([0-9a-f]\{40\}\).*|\1|p' .github/workflows/cd-publish.yml | head -n 1)
SMOKE_SH_URL = https://raw.githubusercontent.com/jay-withers/workflows/$(WORKFLOWS_SHA)/scripts/$(SMOKE_SCRIPT)
FETCH_SMOKE = [ -n "$(WORKFLOWS_SHA)" ] || { echo "smoke: no container-apps-deploy.yml@<sha> pin in .github/workflows/cd-publish.yml" >&2; exit 1; }; \
	script="$$(mktemp)"; trap 'rm -f "$$script"' EXIT; \
	curl -fsSL --retry 3 -o "$$script" "$(SMOKE_SH_URL)" || { echo "smoke: can't fetch $(SMOKE_SH_URL)" >&2; exit 1; }

smoke: SMOKE_SCRIPT = smoke-cloud-run.sh
# Not /healthz and /readyz: Cloud Run's front end may answer those itself.
smoke: ## Check IMAGE_TAG is live and ready, and selfcheck every job (IMAGE_TAG required)
	@if [ -z "$(IMAGE_TAG_EXPLICIT)" ]; then \
		echo "error: pass the tag to check, e.g. make smoke IMAGE_TAG=v0.1.0" >&2; exit 1; fi
	@$(TF_INIT) >/dev/null
	@$(FETCH_SMOKE); \
	SMOKE_HEALTH_PATH=/health SMOKE_READY_PATH=/ready bash "$$script" $(IMAGE_TAG) \
		"$$($(TF_OUTPUT) project_id)" \
		"$$($(TF_OUTPUT) region)" \
		"$$($(TF_OUTPUT) image_repository)" \
		service:"$$($(TF_OUTPUT) service_name)" \
		job:"$$($(TF_OUTPUT) job_insight_name)" \
		job:"$$($(TF_OUTPUT) job_garmin_name)" \
		job:"$$($(TF_OUTPUT) job_backup_name)" \
		job:"$$($(TF_OUTPUT) job_replicate_name)" \
		job:"$$($(TF_OUTPUT) job_failback_name)"

url: ## Print the application's URL
	@$(TF_OUTPUT) app_url; echo

logs: ## Tail the deployed service's logs
	gcloud beta run services logs tail "$$($(TF_OUTPUT) service_name)" $(GCP_WHERE)

# --- the Azure standby: nothing here reaches Google, which may be down -------

# failover_url comes from the committed file, as reading its output means signing in to
# Google. az prints nothing, or the object IDs would be in a public log.
deploy-standby: ## Roll an image tag onto the Azure standby (IMAGE_TAG required)
	$(TAG_GUARD)
	$(STANDBY_INIT)
	@$(STANDBY_OUT); \
	app="$$(out container_app_name)"; \
	group="$$(out resource_group_name)"; \
	environment="$$(out environment)"; \
	public_url="$$(out public_url)"; \
	log="$$(out log_container_url)"; \
	vault="$$(out key_vault_uri)"; \
	identity="$$(out app_client_id)"; \
	ms_client="$$(out microsoft_client_id)"; \
	ms_tenant="$$(out tenant_id)"; \
	ms_allowed="$$(out microsoft_allowed_object_ids)"; \
	ms_key="$$(out microsoft_sign_in_key_secret)"; \
	line="$$(sed -n 's/^[[:space:]]*failover_url[[:space:]]*=[[:space:]]*//p' "$(TF_DIR)/environments/$(ENV).tfvars")"; \
	failover="$$(printf %s "$$line" | sed -n 's|^"\(https://[^"[:space:]]*\)"$$|\1|p')"; \
	if [ -z "$$failover" ] && [ -n "$$line" ] && [ "$$line" != '""' ]; then \
		echo 'error: failover_url in $(ENV).tfvars must be "https://..." with nothing after it' >&2; exit 1; fi; \
	echo "updating $$app to $(IMAGE_TAG)"; \
	az containerapp update --name "$$app" --resource-group "$$group" --output none \
		--image "$(IMAGE_REGISTRY)/health:$(IMAGE_TAG)" \
		--set-env-vars IMAGE_TAG="$(IMAGE_TAG)" \
		ENVIRONMENT="$$environment" \
		PUBLIC_URL="$$public_url" \
		LOG_CONTAINER_URL="$$log" \
		KEY_VAULT_URI="$$vault" \
		AZURE_CLIENT_ID="$$identity" \
		FAILOVER_URL="$$failover" \
		MICROSOFT_CLIENT_ID="$$ms_client" \
		MICROSOFT_TENANT_ID="$$ms_tenant" \
		MICROSOFT_ALLOWED_OBJECT_IDS="$$ms_allowed" \
		MICROSOFT_SIGN_IN_KEY="secretref:$$ms_key"

# Empty while the standby still runs Terraform's placeholder image.
deployed-tag-standby: ## Print the image tag live on the standby
	@$(STANDBY_INIT) >/dev/null
	@$(STANDBY_OUT); \
	app="$$(out container_app_name)"; \
	group="$$(out resource_group_name)"; \
	image="$$(az containerapp show --name "$$app" --resource-group "$$group" \
		--query 'properties.template.containers[0].image' -o tsv)"; \
	printf '%s\n' "$$image" | sed -n 's|^$(IMAGE_REGISTRY)/health:||p'

smoke-standby: SMOKE_SCRIPT = smoke.sh
smoke-standby: ## Check IMAGE_TAG is live and ready on the standby (IMAGE_TAG required)
	@if [ -z "$(IMAGE_TAG_EXPLICIT)" ]; then \
		echo "error: pass the tag to check, e.g. make smoke-standby IMAGE_TAG=v0.1.0" >&2; exit 1; fi
	@$(STANDBY_INIT) >/dev/null
	@$(STANDBY_OUT); \
	app="$$(out container_app_name)"; \
	group="$$(out resource_group_name)"; \
	$(FETCH_SMOKE); \
	bash "$$script" "$(IMAGE_TAG)" "$$group" "$(IMAGE_REGISTRY)/health" "app:$$app"

secrets-standby: ## Print the az commands that set the standby's own secrets
	@$(STANDBY_INIT) >/dev/null
	@$(STANDBY_OUT); \
	vault="$$(out key_vault_name)"; \
	echo "APP-PASSCODE is required, the same as Google's. MCP-TOKEN is optional." >&2; \
	echo "Each command waits for the value: type or paste it, press Enter, then Ctrl-D." >&2; \
	for name in APP-PASSCODE MCP-TOKEN; do \
		echo "printf %s \"\$$(cat)\" | az keyvault secret set --vault-name $$vault --name $$name --file /dev/stdin -o none"; \
	done

microsoft-sign-in: ## Print the az commands that set up Microsoft sign-in on the standby, for the owner to run once
	@$(STANDBY_INIT) >/dev/null
	@$(STANDBY_OUT); \
	tenant="$$(out tenant_id)"; \
	principal="$$(out app_principal_id)"; \
	url="$$(out app_url)"; \
	scripts/microsoft-sign-in.sh "$$tenant" "$$principal" "$$url" https://health.jaywithers.uk

# KEEP settles a divergence it stopped on: that side's version wins.
failback: ## Bring the Azure standby's saves back to Google and make Google active (KEEP=azure|google)
	@case "$(KEEP)" in ""|azure|google) ;; *) echo "error: KEEP is azure or google" >&2; exit 1;; esac
	gcloud run jobs execute "$$($(TF_OUTPUT) job_failback_name)" $(GCP_WHERE) \
		--args "failback$(if $(KEEP),$(comma)--keep$(comma)$(KEEP))" --wait

# `$(cat)` takes the value from the keyboard (end with Ctrl-D) without the newline,
# so it is never part of a command line.
secrets: ## Print the commands that populate this project's secrets
	@project="$$($(TF_OUTPUT) project_id)"; \
	for name in APP-PASSCODE GARMIN-EMAIL GARMIN-PASSWORD RESEND-API-KEY \
		INSIGHT-EMAIL-TO R2-ACCESS-KEY-ID R2-SECRET-ACCESS-KEY MCP-TOKEN GOOGLE-SIGN-IN \
		FAILOVER-ADMIN-TOKEN SENTRY-DSN; do \
		echo "printf %s \"\$$(cat)\" | gcloud secrets versions add $$name --project $$project --data-file=-"; \
	done; \
	echo "uv run python -c 'import sys; from pyrage import x25519; sys.stdout.write(str(x25519.Identity.generate()))' | gcloud secrets versions add BACKUP-AGE-DRILL-KEY --project $$project --data-file=-"

# Vertex AI refuses a user's credentials without a quota project.
insight: ## Generate a weekly insight against the real log
	$(LIVE) GOOGLE_CLOUD_QUOTA_PROJECT="$$project" uv run health insight

insight-local: ## Generate a weekly insight against the local log (needs GCP_PROJECT and gcloud auth application-default login)
	STATE_BUCKET= GOOGLE_CLOUD_QUOTA_PROJECT="$(GCP_PROJECT)" uv run health insight

# DAYS= backfills: the daily job's window never re-fetches older records.
garmin-sync: ## Sync the trailing GARMIN_SYNC_DAYS from Garmin against the real log (DAYS=N to widen, needs GARMIN-EMAIL/PASSWORD set)
	$(LIVE) uv run health garmin-sync $(if $(DAYS),--days $(DAYS))

garmin-sync-local: ## Sync the trailing GARMIN_SYNC_DAYS from Garmin against the local log (DAYS=N to widen, needs GARMIN_EMAIL/GARMIN_PASSWORD)
	STATE_BUCKET= uv run health garmin-sync $(if $(DAYS),--days $(DAYS))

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

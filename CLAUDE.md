# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with
code in this repository.

`README.md` covers *why* and how to run it. This file covers the traps.

## What this repo does

A training log for two full-body sessions a week, replacing `Gym_3.xlsx`. One
Cloud Run service and five jobs, one runtime service account, Secret Manager
and one bucket, in the `jaywithers-health-dev` project (europe-west1). The
projects, the deploy identity, the state bucket and the ghcr.io proxy are
`jay-withers/gcp-landingzone`'s.

## The name that still says gymlog: leave it

`BLOB_NAME = "gymlog.json"` (`store.py`) is the log's object name. Renaming it
would start an empty log beside the real one.

Telemetry history is split: until the move to Google Cloud it is in the Azure
platform's App Insights (as `health-<role>`, `gymlog-<role>` before that),
since then in Cloud Logging. Local state without a bucket is `.health.json`,
`.health.chat.json` and `.health.garmin-session.json`; `.gitignore` also lists
the older `.gymlog*.json`, so neither set gets committed.

## The GCP layout

- **The pipeline identity (`health-deploy`) has no project IAM and can't set a
  service account's IAM policy.** Terraform here may grant on a bucket, a
  secret, a service or a job; anything project-wide belongs in
  gcp-landingzone. Only the APIs its bootstrap lists are enabled.
- **Every secret the code reads has its container in `local.secret_ids`**,
  optional ones too: with access granted per secret, reading a missing one is
  `PermissionDenied`, which raises. Add it there and to `make secrets`.
- **Public paths must not end in `z`.** Cloud Run's front end may answer them
  itself, so the probes and the smoke test use `/health` and `/ready`.
- **Cloud Run sets `PORT`** from the service's container port, and Terraform
  may not set it.
- **The placeholder image exits in a job only when `CONTAINER_APP_JOB_NAME` is
  set**, so each job's env carries it. Without it a scheduled run before the
  first deploy serves until it times out.
- **Call Gemini at the `eu` endpoint only** (`insights.complete`). `global` may
  process health data anywhere. The runtime account's grant is
  gcp-landingzone's `modelCaller` role, and `selfcheck` can't tell it is missing.
- **The bucket can't be deleted by anyone**: `prevent_destroy` here, and
  gcp-landingzone's deny policy.
- **SIGTERM ends `serve` with exit 0** (`cli.py`). It is how Cloud Run stops an
  idle instance, and a non-zero exit would raise the crash alert. A job
  stopped by it still fails.
- **No `STATE_BUCKET` on Cloud Run is an error** (`store.py`), not the local
  file it means elsewhere.
- **The Google button links to `PUBLIC_URL`, not a relative path.** The app also
  answers on its `run.app` address, where the flow's cookie would never reach
  the callback. No `PUBLIC_URL`, one that isn't an origin, or no
  `GOOGLE-SIGN-IN` means no button.
- **Only `make deploy` gives the service `PUBLIC_URL`**: in Terraform it can be
  the service's own address, a cycle.

## The Azure standby (`terraform/standby`)

- **It must never depend on Google Cloud to run or be applied**: no Google provider or
  state, and no `needs:` on the Google Terraform jobs. It exists for when Google is down.
- **`cd-publish` deploys it only after Google's deploy, on purpose**, so one bad release
  can't break both. While Google is down, use `make deploy-standby`.
- **Google signs in as `google_runtime_account_id`, the runtime service account's
  numeric ID.** Recreating that account changes it, and copying stops until
  `terraform.tfvars` has the new one.
- **The copying identity is apart from the app's**, so Google never reaches the
  standby's secrets.
- **One sign-in provider per home**: Google's off the standby, Microsoft's on it, each
  useless where the other cloud may be down. appkit's `SignIn` sets `gate.people` when it
  is constructed, so the second replaces the first and would sign everyone out of the
  live site. `api/deps.py` keeps both and picks one on each use. The passcode is the same
  on both, so its sessions carry over.
- **The Microsoft button needs `PUBLIC_URL` too**, which `make deploy-standby` sets from
  `public_url`: the real address, so signing in on the standby's own ends up there.
- **`/takeover` is what the Worker asks**, never `/readyz`, which passes on an empty
  container so that the standby can be deployed before copying is on. The Worker must
  match `{"ready": true}` exactly: the placeholder image answers 200 to everything.
- **What needs Google or Garmin refuses on the standby before it calls or writes**
  (`_refuse_on_standby` in `api/routes.py`), and its page shows the same sentence.
- **`make deploy-standby` may not read Google's state**, so it takes `failover_url` from
  the committed `dev.tfvars`. Its log is public: never print the object IDs, az's output
  included.
- **Key Vault lookups go through `settings._from_vault`**, not `appkit.keyvault`'s, which
  can't be given time limits.
- **Its apply stays in its own workflow.** `cd-publish` waits for all of
  `cd-terraform`, and a run by hand there would apply both roots on one yes.

## Copying to the standby, and who may save

On while `failover_url` is set in `dev.tfvars`. With no `REPLICA_*`, `FAILOVER_URL` or `LOG_CONTAINER_URL`, no Azure
module is even imported. `failover.py` holds the rules, `failback.py` the two
commands and `azure_blobs.py` the container. README has the settings.

- **`writer.json` is `gcp`, `azure` or `failback`** (neither side saves). A missing
  blob means `gcp`. A missing container or any other error is *unreadable*, never
  `gcp`: Google then saves only if the Worker says Google is active and not frozen.
- **On the standby, read the document's ETag before checking the writer**, and write
  against that ETag. Checked first, a save could pass, wait out a whole failback and
  land on Azure after Google took over.
- **Failback rewrites every Azure blob, even one that already matches**, for the same
  reason: only a new ETag refuses that late save.
- **Failback judges every document before it writes any**, and marks Azure's blob only
  after Google has the bytes, so a rerun after a crash sees equal bytes, not a
  divergence.
- **Google copies after its own save, never before**, and a failed copy never fails the
  save. A copy never replaces a blob marked `changed_on_azure` or a newer
  `gcs_generation`.
- **A document the standby creates has no ETag to protect it**, so it checks the writer
  again after the write and deletes the new blob unless it still says `azure`.
- **Failback rewrites `writer.json` even when it already says `gcp`**, so a standby's
  first claim that passed its checks is refused.
- **The chat is changed through `store.update_chat`, on every store**: read, change,
  write against that version. Never write back a conversation read before the model
  replied.
- **Azure calls on Google give up in 3 seconds with no SDK retries.** The SDK's defaults
  would turn an Azure outage into minutes on every save. The standby does retry, and
  `azure_blobs.write` recognises its own write when the first answer was lost.
- **Anything that saves to the bucket needs the `failover_env` output**, a new job or
  Makefile target included: with only `STATE_BUCKET` it saves to Google without
  checking the writer. Off, its values are empty rather than absent, because
  `--update-env-vars` leaves what it isn't given.
- **The alert watches two log lines** of `health replicate`: all current, or the
  standby is the writer. Rewording either breaks its filter (`tests/test_failover.py`
  catches it).
- **The Worker's contract.** `GET /status`, `POST /freeze` and `POST /activate` all answer
  200 with `{"active": "google"|"azure", "frozen": true|false}`, the state after the
  call; anything else, a redirect included, counts as no answer. The POSTs need
  `Authorization: Bearer <FAILOVER-ADMIN-TOKEN>`. `freeze` has no body; `activate` sends
  `{"side": "google"|"azure"}` and also unfreezes.
- `tests/test_failover.py` runs Azure's real SDK against `fake_azure.py`, which stands
  in at the HTTP layer. Add a fault there, not a mock of our own functions.

## The `command` decision — do not undo this

**The containers set no `command`.** The Dockerfile's `ENTRYPOINT` names the
console script; `args = ["serve"]` picks the subcommand.

market-agent took a full outage from the opposite arrangement in September 2026:
`command = ["marketagent"]` under `ignore_changes` went stale against a renamed
script and every workload crash-looped on `executable file not found`. Two
sources of truth for one string, only one of them versioned with the code that
defines it.

## Shared code comes from appkit

The modules career, finances and health used to copy from one another now
come from [jay-withers/appkit](https://github.com/jay-withers/appkit), pinned
by tag in `pyproject.toml`'s `[tool.uv.sources]` (the builder image carries
git for it). Renovate raises the bump, `uv lock` included, like any other.

- `appkit.headers`: security headers and the CSP nonce (`api/main.py`).
- `appkit.csrf`: refuses cross-site POSTs (installed before `headers` in
  `api/main.py`), and the login form's `csrf_token`, which `/login` checks
  before the passcode. Tests sign in through `login_data()`, which reads the
  token from `GET /login`.
- `appkit.manifest`: the home-screen install manifest (`/manifest.json` in
  `api/routes.py`), which opens on `/` unless given another `start_url`.
- `appkit.passcode`: the gate. `api/deps.py` names the cookie.
- `appkit.googlesignin`: signing in with Google, beside the passcode. `api/deps.py`
  wires it to the gate, and `/login/google` and its callback are in
  `api/routes.py`. `tests/fake_google.py` stands in for Google.
- `appkit.microsoftsignin`: the same for the Azure standby, with
  `tests/fake_microsoft.py`.
- `appkit.mcp`: the server behind `/mcp`, its bearer-token gate (wired in
  `api/main.py`, reading `MCP-TOKEN`) and the record paging. `mcp.py` keeps
  the tools, the instructions and `SENT`.
- `appkit.secretmanager`: secret resolution. `settings.py` keeps `Settings` and
  the cached `secret`/`optional_secret`/`storage_client` wrappers the tests
  clear.
- `appkit.backup`, `appkit.restore` and `appkit.selfcheck`: the job, the way back and the check loop.
  `backup.py` and `selfcheck.py` keep what is this app's (the documents, the
  secrets).

**Fix a bug in those in appkit, with its regression test there**, then bump the
pin here. `telemetry.py` sends every logger, appkit's included, to stdout, as
JSON on Cloud Run, and
[errors and page timings to Sentry](#errors-and-slow-pages-in-sentry).

## Errors and slow pages in Sentry

- **A line at ERROR sends its template to Sentry**, never its arguments or an
  exception's message. So log `"save failed: %s", value`, never an f-string, which
  would send the value too.
- **The clouds' logs get the whole line**, so never log an exercise, a date, an id from
  Garmin, a reading or anything typed. (Cloud Run's own request log has each full
  address regardless.) `telemetry.py`'s formatter drops exception
  messages from tracebacks there, but not one logged with `%s`: `Log.from_json` and
  `chat.parse` raise errors that are safe to log that way, and an `IntegrityError`
  isn't (use `integrity.summary`).
- **`garminconnect.api`'s own lines are silenced** (`telemetry._PRIVATE`), as they name
  the day or activity asked for. `garmin.py` logs each failure itself.
- `tests/test_sentry.py` posts marked values to every route that writes and looks for
  them in what is sent and logged, so add a new route to its `_writes`.
- **Page timings send route templates and the host names of outside calls as they are**,
  so neither may hold anything from the log. A route a machine polls goes in
  `telemetry.py`'s `untimed`.
- **Only `serving()` and the commands in `cli.JOBS` turn it on**, and only on Cloud Run,
  so the standby never asks Google or Sentry for anything. Don't move
  `telemetry.send_errors` to `create_app` or module level: the tests use both. A new
  Cloud Run job goes in `JOBS`.
- **A job that exits 1 must log an ERROR or raise**, or Sentry never hears of it.
  `replicate` does so only on its last attempt: `failback.REPLICATE_RETRIES` matches
  Terraform's `max_retries`.
- **A crashed `/mcp` tool reaches Sentry through `mcp.server.mcpserver`**, the SDK's
  logger. The rest of `mcp` is left out, as one of its ERROR lines has a session ID in
  its text.
- **Stopping the service takes up to 9 of Cloud Run's 10 seconds**: 6 for open
  requests, then 3 for the flush that ends the lifespan (both in `telemetry.py`). The
  standby has neither limit: Azure allows it 30 seconds. A failing job waits up to 5 for
  its own flush.
- `SENTRY-DSN` is not in `selfcheck.SECRETS`: until it is set, nothing is sent to Sentry,
  and a
  release still deploys.

## Storage: the inversion from repo-agent

`store.py` began as repo-agent's `state.py`, and **the error handling is
deliberately the opposite**.

repo-agent's state is commentary — it decides which findings are "new" — so every
failure degrades silently to an empty document and the run continues. Here the
document *is* the product. Returning an empty log on an unreadable object would
present a year of training as a blank slate and then overwrite it with the next
session. So reads raise, writes raise, and the only tolerated absence is an
object that has never existed (a missing bucket is also a 404, and raises). A
create writes with `if_generation_match=0`, an update with the generation read.

**`integrity.check` is the log's rules**, because `Log.from_json` forgives
everything: no negative reps or load, no load that isn't a finite number, no
session date that doesn't parse, one session per date and day, one entry per
exercise in it, no duplicate ids or Garmin dates, no diet item eaten on more
than 7 (or fewer than 0) days a week, or with a `since`/`stopped` that isn't a
date or a `since` after its `stopped`. `store.update` refuses a change that adds a
problem (an old one is tolerated, so the log never goes read-only; `integrity.added`
compares how many there are of each kind, as a removal renumbers positions), the deploy
selfcheck runs appkit's round trip against the live log (will this
release drop a stored value?) but not the rules, which a deploy can't affect,
and the nightly backup judges the copied log's rules and round trip. Only the
impossible is a rule; the absurd (over `MAX_REPS`, over `MAX_LOAD_KG`) is
refused at the form in `api/routes.py`, so an old typo doesn't fail the backup
every night. **A new rule should hold for the live log**, or the backup fails
nightly until the data is fixed.
Problems name a date, an id, a day and positions, so the page shows them in full but
a log line gets only `integrity.summary`. The round trip keeps the stored `schema` stamp
(`integrity.parse`/`dump`), so bumping `SCHEMA_VERSION` alone is not a reported
loss. A reader that reshapes stored fields still is: that needs the new shape
written before a release depends on reading it.

For the same reason the bucket carries `prevent_destroy = true` and is
versioned. It is the one resource here whose contents cannot be reconstructed.

## Terraform conventions

- **File layout is enforced, not conventional.** `locals`/`variable`/`output`/
  `data` blocks live in a matching `locals.tf`/`variables.tf`/`outputs.tf`/
  `data.tf` or a topic-scoped variant, via `scripts/check-tf-standards.sh`. That
  script is **shared verbatim** with `market-agent`, `repo-agent`,
  `terraform-root-aks`, `azure-landingzone` and `github-repos` — a change here
  should be re-copied there rather than allowed to diverge.
- Variables split by whether they must be supplied: `variables.required.tf`
  (`environment`, `project_id`, `alert_email_address`) and
  `variables.optional.tf` (everything with a default).
- Names are `health`, `health-<job>` and `<project_id>-log`. No random suffix.
- `terraform/tests/` holds `terraform test` runs against a mocked provider,
  which `ci-terraform` runs. A check a plan can make belongs there.
- **The lock file must carry hashes for every platform that runs Terraform:**
  `terraform providers lock -platform=linux_amd64 -platform=linux_arm64
  -platform=darwin_arm64`. arm64-only hashes fail `pre-commit / Pre-commit` in CI
  on every PR, because CI runs amd64, adds a hash during `init`, and the modified
  tracked file trips the hook.
- `terraform console` needs a real backend, unlike `validate` and `test`.
- **Comments and outputs earn their place.** Comment the non-obvious — a cost
  trade-off, a provider quirk, a trap — not what the code already says.

## `make deploy` is gcloud, not terraform apply

`terraform apply` creates the service and jobs on dev-containers' `placeholder`
image (200 on every path on `$PORT`), never a guessed release tag. After that
`image` and `env` sit under `ignore_changes` and `make deploy` owns them, so a
deploy needs no state lock and no plan of unrelated drift. The trade-off:
changing any *other* value in the env maps needs a `make deploy` to land on a
running revision — `terraform plan` reports no diff even though the value it
computes has moved. `make deploy` re-sends the ones that can change.

The whole `env` list is ignored rather than `IMAGE_TAG`'s entry, because
indexing into a map-driven `dynamic` block by position would silently shift if
a map gained or lost a key.

## The smoke test lives in jay-withers/workflows

`make smoke` fetches `scripts/smoke-cloud-run.sh` from <!-- docs-check: ignore -->
[jay-withers/workflows](https://github.com/jay-withers/workflows) at the
commit `cd-publish.yml` pins `container-apps-deploy.yml` to, so CI and a local
run use the same version and Renovate's bump of that pin moves it. There is
no copy here: change it there. `make smoke`/`make deployed-tag` keep the same
shape in every app repo, and `container-apps-deploy.yml` (with `cloud: gcp`)
runs them around every deploy and rolls back on failure.

`browser-check: true` in `cd-publish.yml` adds a Chromium load of the app's
`/` on its `run.app` URL (the login page, unauthenticated): a broken template
or a CSP block in the deployed app rolls the release back. It never signs in,
so the passcode never reaches CI.

`/healthz` and `/readyz` come from `appkit.health`, served also as `/health`
and `/ready` (`api/main.py`'s `_alias_probes`; `_ready` is this app's readiness
read). The health path must keep reporting `version` from `IMAGE_TAG`: without
it, the smoke test can only infer the new revision is serving from
`latestReadyRevisionName`, a weaker check.

The same `IMAGE_TAG`, trimmed, shows beside the name in the header of every signed-in
page (the `app_version` template global and `base.html`'s `version` block),
and nothing when it is unset or blank. Not on the sign-in page (`login.html`
empties the block; a new public page should too). That is a choice about what
the page shows, not a secret: `/health` returns the same tag to anyone, and
the smoke test depends on it doing so.

`ci-container-build` checks checks the image's Python is the one `mise.toml` pins, which local runs and CI test on (workflows v1.35.0+, the image's `"python"` field); `mise.toml` is in its path filter, so a Python bump runs it.

Each job is also run once with `args = ["selfcheck"]` (`selfcheck.py`), which
keeps the job's env and secrets. **Keep `selfcheck` free of side effects** (no
email, no LLM, no Garmin login, no writes): it runs on every deploy. And add a
secret to `selfcheck.SECRETS` when a job starts reading one, or a release that
lacks it deploys green and fails at its first scheduled run.

## Testing

`pytest`, flat `tests/`, one file per module. `filterwarnings = ["error"]`, with
one ignore for a deprecation raised inside starlette's own `TestClient` import —
market-agent carries the identical ignore.

CI gates three more things, all in `test / Test`: `make typecheck` (mypy over
`src/` and `tests/`, config in `pyproject.toml`), ruff (`ruff check` and `ruff
format --check`, the same ruff `make lint` runs) and coverage. Total coverage
of `health` must be at least 90%, and so must the lines a PR changes; the
table is in the job summary, not a PR comment. Don't meet either floor with a
test that only asserts a mock.

Two things the fixtures exist to guarantee:

- `conftest.py` clears `GCP_PROJECT`, `STATE_BUCKET`, `SENTRY_DSN` and the failover, Key
  Vault and sign-in settings. Any one set would let a missing value fall through to a real network
  call, and the suite would pass or fail depending on whose machine it ran on.
- `TestClient` points at `https://testserver`. The session cookie is `Secure`, and
  an http client accepts it and then never sends it back — every gated request
  would 303 and the cause would look like a bug in the gate.

**The progression rule has Hypothesis property tests** (the `# --- properties`
block in `test_progression.py`, and the posted-rep-range one in `test_api.py`):
reps land in the range, load holds or rises by exactly one increment, a better
session never earns a worse suggestion, and following every suggestion always
reaches the next increment. Weights and increments are generated to the gram,
because the block form takes any typed number: that is how 7.6 + 0.1 showing
as 7.7 but being 7.699999… was caught, and why a suggestion is rounded to the
gram. A change to `progression.py` must keep them passing; a counter-example
Hypothesis finds becomes an `@example` (or a plain test) beside the property.
`conftest.py` loads the `dev` profile locally (100 random examples) and, under
`CI=true`, Hypothesis' own derandomized `ci` profile raised to 1000 examples,
so a required check never fails on one run's draw. Both have no deadline and
the function-scoped-fixture check off (`fake_secrets` is autouse), so **a
property test takes no fixtures**.

**Browser tests live in `tests/e2e/`** (Playwright, through
`appkit.testing`): the real app under uvicorn on a free port, against a log
`health seed` writes to a temp dir, driven by Chromium. They sign in, open
every screen in `PAGES`, log a set and add a goal, each checked after a
reload. An autouse fixture fails any journey that leaves a console error, and
a CSP block is one, so **an inline script without its nonce fails here**
even where `test_headers.py` can't see it. Add a new screen to `PAGES`.

- The server is session-scoped, so it starts before the per-test
  `fake_secrets`: its `env` sets `STATE_BUCKET`, `GCP_PROJECT` and
  the rest to empty itself (empty, not removed, or `Settings` would read a
  developer's `.env` instead). Keep that list in step with `fake_secrets`.
- Journeys share one log. Make what a test writes unique (the goal title is),
  rather than assuming an empty slate.
- Locally they skip without Chromium (`make e2e` installs it). Under CI they
  fail instead: ci-python's `playwright: true` installs it inside
  `test / Test`, so a broken install can't pass as skipped.

`pytest-cov` is deliberately not declared; the shared CI workflow injects it.
`extras: dev` matters in CI: pytest is an extra, not a dependency group, and
`uv run` installs groups but not extras.

## Docker

- **Build `--platform linux/amd64`.** Cloud Run is amd64-only and the dev
  host is arm64; a native build fails with an exec format error. The Makefile
  does it rather than leaving it to memory.
- **QEMU emulation swallows Python logging.** If an emulated container fails
  silently, rebuild natively before believing the code is at fault.
- Both stages come from `jay-withers/dev-containers`: `python-app-builder` for
  the builder, `python-app` for the runtime, pinned at the **same version**
  (Renovate raises them together). The builder is built FROM the runtime, so
  they share one interpreter. Naming the Python version twice once let a
  Renovate "non-major" bump move the runtime to 3.14 and leave the builder on
  3.12, producing an image with no site-packages on `sys.path`. OS patches,
  pip's removal and the uid 10001 user live there too, not here.
- `uv sync --no-editable`, or the runtime stage copies a venv whose `.pth` points
  at a build-stage path that does not exist.
- The `org.opencontainers.image.source` label is what links the package to this
  repository, and that link is what gives a workflow's `GITHUB_TOKEN` write
  access to it.
- **New GHCR packages default to private** regardless of repository visibility,
  and there is no pull secret. Flip it once after the first push.

## Heart rate zones are counted here, not taken from Garmin

The HR zone page and the insight prompt label zones as **heart rate reserve
(HRR)**, and the app makes that true itself: `garmin._zones` buckets each
activity's heart rate samples (`get_activity_details`, about one a second)
against Karvonen boundaries from Garmin Connect's DEFAULT `maxHeartRateUsed`
and that day's resting heart rate. Garmin's own `secsInZone` is not used: it is
bucketed on the watch against whatever zones the watch had, and the watch and
Garmin Connect disagreed about those (HRR on the watch, %max in Connect and in
every activity it recorded).

- Checked against Garmin's figures using Garmin's own boundaries: within
  seconds. Re-check that way before believing a change to the counting.
- **Ask for every sample** (`HR_SAMPLES` is a ceiling). Asked for fewer,
  Garmin thins them out rather than truncating; weighting by the gap to the
  next sample keeps that honest, but there is no reason to approximate.
- A gap over `HR_SAMPLE_MAX_GAP_SECONDS` is a pause and counts nowhere.
- The page shows every zone twice, **HR** (% of max) then **HRR**, both
  counted from the same samples and the same max. The HR set is
  `max_zone_seconds`/`max_zone_low_bpm`; `zone_seconds` stays HRR because the
  insight prompt reads it as HRR.
- Stored activities keep the zones they were counted with. Changing the
  maths or the max needs `health garmin-sync --days 90` to recount them.

## The backup job: keep these true

`health backup` (backup.py, main.cloud-run-job.backup.tf) copies the log
and chat to R2, encrypted with age, and proves each copy decrypts and parses.
README's Backups section covers setup and restoring (`health restore`, which
only ever writes local files).

- **Copy bytes, not the model.** `store.load_raw` returns the object exactly as
  stored. Round-tripping through `Log` would back up what *this* version
  writes, and a field it drops would be lost from every copy.
- **Never back up the Garmin session.** It is a login token, and the
  next sync makes a new one.
- **Never delete from the bucket here.** R2's lifecycle rules (cloudflare
  repo) are the only retention. The R2 token is Object Read & Write on that
  one bucket.
- **The owner's private key never goes near Google Cloud or CI.** The drill key
  is separate, and readable only by what can already read the log.
- The R2 keys and the drill key are in `selfcheck.BACKUP_SECRETS`, checked
  only in the job given `BACKUP_BUCKET`. Set them before the first release
  that has the job, or its selfcheck fails the smoke test and rolls back.
- A backup that never runs is caught by its own alert: no `backup: all
  documents copied and verified` line from `health-backup` in 25 hours. Not an
  execution count, which smoke's runs also reset. Rewording that line in appkit
  breaks the alert's filter (`tests/test_backup.py` catches it).

## Decisions not to re-litigate

The long-form ones have their own sections above; one line each here so a
review finds them all in one place.

- [The `command` decision](#the-command-decision--do-not-undo-this): the
  image's `ENTRYPOINT` plus `args`, never `command`.
- [The name that still says gymlog](#the-name-that-still-says-gymlog-leave-it):
  leave it.
- Monitoring has no uptime check: it would keep waking a service that scales
  to zero.
- `/mcp` (`mcp.py`) sends everything the app stores, health records, notes and
  chat included: the owner's call. Never secrets, the passcode, the token or the
  Garmin session. Records are sent by the names in `SENT`, so a new field or
  record type fails `tests/test_mcp_records.py` until it is listed there, or in
  that test's `WITHHELD`. Every record list in the JSON tools is paged (slots,
  notes and rope heights are sent whole), and no tool writes.
- `/mcp` opens with its own token only, never the passcode or a signed-in session.
- `/mcp` has the SDK's DNS-rebinding protection off: it guards an
  unauthenticated server on localhost, every request here needs a token no
  browser holds, and a host list would have to track both domains.
- `/mcp` is POST only, with no server stream: an open one would stop the service
  scaling to zero.

## Commit messages

Conventional Commits, enforced by commitlint at commit-msg time. The
`no-commit-to-branch` hook blocks direct commits to `main`.

## Repo settings

Branch protection and repository settings are **not** configured here. This repo
is managed by [jay-withers/github-repos](https://github.com/jay-withers/github-repos).
Applying a required check that nothing reports leaves every PR *pending* rather
than failing it — check contexts against `gh pr checks` before applying.

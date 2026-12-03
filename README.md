# health

A training log for two full-body sessions a week, running on the shared Azure
Container Apps environment. It replaces a spreadsheet, and it tells you what to
lift next.

## Why it exists

`Gym_3.xlsx` had two sheets, `Tues` and `Thur`, seven slots each — chest, back,
legs, shoulders, triceps, biceps and a finisher — with prescribed sets, a rep
range, a rest interval, and one achieved-reps and weight cell per exercise.

Two things were wrong with it:

- **It kept no history.** The achieved cells were overwritten every session.
  `Gym_3` implies a `Gym_1` and a `Gym_2`; whatever they held is gone. There was
  no way to ask whether the chest slot had moved in six months.
- **It did no work for you.** The `Rest` column was text that nothing counted
  down, and next session's load came out of memory.

So: every set is appended and never overwritten, the next load is derived from
the last session rather than recalled, and rotating the exercises every eight
weeks adds to the record instead of resetting it.

## How it decides what to suggest

Double progression, which is what the rep ranges in the sheet already implied
without acting on:

| Last session | Next |
| --- | --- |
| every set at or above the top of the range | add the exercise's increment, back to the bottom of the range |
| any set below the bottom of the range | hold the weight, and say so |
| anything else | hold the weight, one more rep |

The **weakest** set decides, not the average — a strong first set hiding two that
fell short is exactly the self-deception a single overwritten cell allowed. The
increment is per-exercise, because 7.5, 55, 24 and 5 all came off the same sheet
and a cable stack, a machine and a dumbbell rack do not share a step.

`src/health/progression.py` is pure, has no I/O, and is where to look.

## Slots, not exercises

A **slot** (chest, back, ...) is stable; the exercise filling it is not. Every
logged entry carries its slot, which is what lets a block rotate without
losing the thread. History, though, is read per exercise. On `/strength` the
**Exercise history** tile opens `/exercises`: a tile per muscle (slot), in the
log's slot order, plus **All exercises** (`/exercises?all=1`). A muscle tile
opens `/exercises?slot=<slot>`, that muscle's exercises A to Z ignoring case
and accents, with when each was last trained and in how many sessions (across
every slot). Names that differ only in case or surrounding spaces are one
exercise, shown as last typed. Each name opens `/exercise?name=<name>` (a
query, not a path segment, so a name like `..` or `a/b` still works): its
estimated 1RM chart across every block, then its top set per session, newest
first. ▲ marks its best top set (heaviest, then most reps), once, on the
session that first reached it:

```
Incline DB Press
  2026-10-28   11 × 20kg ▲
  2026-10-21   10 × 20kg
```

A finisher gets a Date/Time table instead, and a name or muscle never logged
is a 404. That is the one thing the spreadsheet could not do, and the reason
the model is shaped the way it is.

The other tiles on `/strength`:

- **The training days** (`/session/<day>`), the next one first and highlighted,
  then **Manual**. On a session's card, a stalled exercise says why, in the same
  words as Strength insights.
- **Recent sessions** (`/sessions`): the last eight sessions, newest first,
  with their day, muscles trained, exercises and sets. Each date opens
  `/sessions/view?date=<date>&day=<day>`: every exercise in the order logged,
  its muscle and every set (top set in bold), with ↑, = or ↓ against the
  previous time that exercise was done, and finishers' times.
- **Strength insights** (`/insights/strength`): estimated 1RM, weekly volume,
  stalled lifts and records.
- **Previous blocks** (`/blocks`): every block but the current one, newest
  first, with its dates (to the day before the next block started), length
  and sessions logged. Each opens `/blocks/view?id=<id>`: its days and
  prescribed exercises, then its sessions.
- **Edit block** (`/block/edit`) and **New block** (`/block`), which asks before
  replacing the current block and has to start after it.

A session's day is labelled by the block it was logged in, so renaming a day
in a later block doesn't relabel old sessions. The old per-slot history pages
are gone: `/history?slot=<slot>` and `/history/<slot>` redirect to that
muscle's list, and a bare `/history` to `/exercises`.

The current block can be edited in place at `/block/edit`: its name, start
date and length, and each exercise's name, sets, rep range, rest, increment
and starting weight. It keeps its id, which is what logged sessions reference,
so editing never touches what was lifted. Renaming a movement restarts its
weight suggestions, the same as swapping it in a new block, because
suggestions follow the exercise name. Adding or removing exercises or days is
not supported; that is still a new block.

Each session card also has a **note for next time**: "seat on 4", "blue
handle". It shows on that exercise's card every session until a save replaces
it, and clearing the box removes it. It's the one deliberately overwritten
thing in an otherwise append-only log (`Log.exercise_notes`), because it's a
reminder, not a record of what happened. It's keyed by exercise name, like
weight suggestions, so a renamed exercise starts without one. A note can be
saved on its own, before any sets, without starting a session.

Each set is a row of two boxes, reps then weight, and each box shows its
unit (`reps`, `kg`) inside it on the right, so a block's first session,
which has no placeholders, still says which is which. The placeholders, when
there are any, are the bare numbers done on that set last time in this block.

A set needs both numbers: reps with no weight, or a weight with no reps, is
refused with an error on the card. Nothing from that save is recorded, and what
was typed stays in the boxes. `0` is a weight, for bodyweight. To remove a
recorded set, clear its reps and save; an exercise's last set can't be removed
this way. A finisher's time is refused if it can't be read. A card says **saved** only while its boxes
match the log, and leaving by **Finish** or a link in the header warns about
anything not saved yet.

Every session page ends with **Add an exercise**, for anything the block
doesn't prescribe, and `/session/manual` is a day that is nothing but that
form, for training on any day. It starts with one set; **Add set** adds
another row, up to `MAX_EXTRA_SETS` (20). Weight is optional, since a blank is
bodyweight. Anything else missing is named on the form. After a save the form comes back empty for the next exercise.
Until then, what is typed is kept on the phone as a draft, like the cards.

## Beyond the lift log

The lift log itself — block/day, session logging, history, block rotation —
now lives under `/strength` rather than at the root. `/` is a light home page
linking to it and to the sections below, and it is where the
installed-to-home-screen phone icon opens.

Ten sections that are not derived from sets and reps. Running, Fitness &
recovery and Weekly summary sit right after Strength Training on the home
page; there is no Insights page any more, and `/insights` redirects to `/`.

- **Achievements** (`/achievements`) — a free-text, append-only list of
  milestones. Never edited, only added to.
- **Goals** (`/goals`) — free-form targets with an optional date, marked
  achieved by hand. Not tied to a specific exercise or weight.
- **Injuries & conditions** (`/conditions`) — structured records (body part,
  status, start/resolved dates, a note), marked resolved by hand. Read by the
  insight so it does not suggest anything that would aggravate an active one.
  One resolved in the last six weeks is still sent, with its date, so the
  advice builds back gradually rather than treating it as never having
  happened.
- **Diet** (`/diet`) — a typical week's food and drink: two lists, **Food**
  and **Drinks**, each item with how many days a week you have it (every day
  down to less than weekly), an optional amount and a note. Not a food diary:
  you set it up once and edit it when what you eat changes. Each item has an
  optional **Since** date (today for a new one, blank for one listed before
  it existed); changing how often or how much moves it to today unless you
  set it yourself. **Stopped having this** on the edit page moves an item to
  a **Stopped** list with the date, rather than deleting it, so the insight
  and Chat can see that you cut something out (for six weeks; the item stays
  listed until you delete it). **Still having this** undoes a stop. A date
  in the future, or a start after the stop, is refused. A description
  saved by v0.52.0, which recorded the diet as free text, is still shown
  under "Your earlier description" until you delete it, and the prompts
  still read it until then.
- **Medication** (`/medications`) — medication and supplements: name, dose,
  how often, start date and a note, marked stopped by hand like a condition.
  No daily ticks.

  The insight and Chat both read the diet and active medication, each with
  its start date, plus anything stopped in the last six weeks with the day
  it stopped (older ones are left out): a recent start or stop is the likely
  reason for a change in heart rate, sleep or performance. So medication
  names reach DeepSeek. Both prompts tell the
  model never to advise starting, stopping or changing a medication.
- **Weekly summary** (`/insights/ai`, its own home tile) — a DeepSeek-generated
  summary of the week, dated by when it was generated rather than the week it
  covers, written on a weekly schedule by
  `azurerm_container_app_job.insight` (`terraform/main.container-apps-job.tf`).
  The app scales to zero between workouts, so nothing in-process could fire a
  weekly timer; the job exists specifically to run on a schedule regardless of
  whether anyone has opened the app that week. There is no cooldown between
  runs, so the page also has a "Generate insight now" button that calls
  DeepSeek in-process and blocks the request for the few seconds that takes;
  `make insight` runs the same generation by hand against the real log, and
  `az containerapp job start` triggers it on the deployed job directly. Each
  entry can be deleted individually. When Garmin data has been synced, the
  prompt includes the last 7 days of cardio activity and recovery (steps,
  resting heart rate, sleep) alongside the lift log, so the summary can speak
  to the whole week rather than just the barbell work. It also gives your
  age, worked out from the birth date on your Garmin profile, so progress and
  recovery are judged for it; before a sync has read one, age is left out.
  The latest saved insight from the last two weeks goes in too, so the new
  one doesn't repeat what it said about a diet, medication or goal that
  hasn't changed (a lift still stalled or a condition still needing care is
  still flagged). That's the latest saved, button or schedule alike, so an
  emailed insight can skip a point one from the button made that week.
  Deleting an insight stops it steering the next. The scheduled run
  (Sundays at 20:00 UTC) also emails the insight through Resend to
  `INSIGHT-EMAIL-TO`; the button doesn't, since whoever pressed it is already
  looking at the result.
- **Running** (`/running`) — tiles for Running insights, HR zones and
  **Runs** (`/running/runs`): synced runs, treadmill included, newest first,
  with distance, time, pace and average heart rate.
  **HR Zone Insights** (`/insights/hr-zones`) is a read-only summary — a
  segmented bar plus minutes and percentage per zone, this week and over the
  last 30 days — computed from whatever Garmin sync (below) has synced; it
  has no button of its own. Scoped to running activities only
  (`Log.garmin_zone_seconds_since`): a strength session's heart rate tracks
  the rest between sets rather than effort, so it would misrepresent a "time
  in zone" figure. Zones are colored with a single-hue ordinal ramp (light =
  zone 1, dark = zone 5) rather than categorical colors, since the zones are
  an ordered tier, not independent identities. The zones are **heart rate
  reserve (HRR)** zones, counted by the app at sync rather than taken from
  Garmin: each activity's per-second heart rate is bucketed against
  resting + 50/60/70/80/90% × (max − resting), with max from Garmin Connect's
  default zone settings and resting from Garmin's figure for that day. So the
  watch's own zone setting doesn't matter, and the figures can differ from
  Garmin's. A change to the max in Garmin Connect applies to activities
  synced after it; `health garmin-sync --days 90` recounts the rest. Each
  zone is shown twice, **HR** (50/60/70/80/90% of max) then **HRR**, counted
  from the same samples.
  **Running Insights** (`/insights/running`) is the distance-focused
  counterpart — total km and run count this week and over the last 30 days,
  plus a 4-bar week-over-week chart (`Log.garmin_running_distance_between`).
  Scoped to running activities (`RUNNING_ACTIVITY_TYPES`, treadmill
  included), unlike the zone breakdown: a
  cycling or swimming session's metres would no longer mean anything folded
  into a running total the way its heart-rate zones still do.
- **Fitness & recovery** (`/fitness`) — the recovery card, then tiles for
  **Fitness insights** (`/insights/fitness`: Garmin's daily trends) and **Days** (`/fitness/days`): Garmin's daily summaries, newest
  first.
- **Garmin** (`/garmin`) — the sync button and a cut-down browser of the
  last 90 days of activities (not a full analysis surface; that's HR Zone
  Insights above). Activities and daily summaries are synced from a personal
  Garmin Connect account; the daily summaries show under Fitness &
  recovery's Days. Syncing goes via the unofficial `garminconnect` library since Garmin has
  no public API for one. Written on a daily schedule by
  `azurerm_container_app_job.garmin_sync`
  (`terraform/main.container-apps-job.garmin.tf`), same reasoning as the
  insight job, plus a "Sync Past 7 Days" button on the page. Retention
  (`GARMIN_RETENTION_DAYS`) is a fixed rolling 90 days, enforced at write time
  (`Log.with_garmin_sync`) rather than as a display filter, so the document
  this app is built around stays a size it can never outgrow — but each sync
  only re-fetches the trailing 7 days (`GARMIN_SYNC_DAYS`) from Garmin, since
  a day already synced doesn't change; older history survives because
  `with_garmin_sync` merges each sync's week on top of what's already there
  instead of replacing it. A cached login session is stored as a second small
  blob in the same container the log lives in, so the job re-authenticates
  with a password only when that cache is missing or rejected — not on every
  run, which is the kind of thing an unofficial API punishes. Each sync also
  reads the birth date from the Garmin profile (`Log.birth_date`); the page
  shows the age it gives, and the insight and Chat read it.
- **Chat** (`/chat`) — a conversation with DeepSeek about training, recovery
  and health. Every turn re-sends the same context the weekly insight is built
  from, bar the previous insight (age, last 7 days of sessions, active and
  recently resolved conditions, goals, typical diet and what was given up
  recently, current and recently stopped medication, Garmin recovery),
  plus the current block's full prescription and the last three results per
  slot — the insight lists those only when a block is ending, which left a
  week-one "what do you think of my new block?" unanswerable. All of it is
  rebuilt from the log at that moment rather than stored, followed by the last
  20 messages. The conversation itself lives in its own `chat.json` blob beside
  the log, not inside it: it is talk *about* the record, so it neither grows
  the one document that cannot be lost nor competes for its ETag. Capped at
  the last 200 messages, and cleared by hand. A failed reply is a 502 that
  saves nothing, so the message has to be retyped rather than half-recorded.

## Design

- **A single container app**, `min_replicas = 0`, on the shared environment from
  [jay-withers/azure-container-apps](https://github.com/jay-withers/azure-container-apps).
  It is resolved by name through a data source; this repo has no access to the
  platform's Terraform state.
- **One JSON blob** holds everything. Two sessions a week is about 2 KB, so a
  year is about 100 KB — there is no query to serve and nothing to justify a
  database. market-agent's PostgreSQL bills ~£13/month whether used or not, and
  was forced there by a policy blocking Azure SQL rather than chosen.
- **Server-rendered Jinja2**, no build step, no SPA, one image.
- **A passcode, then a signed cookie** valid for thirty days. Entra sign-in would
  need the `azapi` provider, which nothing in this estate uses, in exchange for a
  redirect on a phone between sets.

### Cost

| | Idle cost |
| --- | --- |
| Container app | £0 — `min_replicas = 0`, Consumption plan |
| Storage account | Pennies — about 100 KB a year |
| Key Vault | Effectively £0 — priced per operation |
| Log Analytics / App Insights | £0, inside the platform's shared free grant |
| Managed identity, resource group | Free |

**The cold start is paid once per workout, not once per set.** Open it before the
first exercise and wait; the replica stays warm for the hour it is being used.
Keeping a replica standing would cost roughly £11/month to avoid that, on a
platform whose entire design is that nothing bills while idle.

## Using it

The app is at `https://health.jaywithers.uk`, a custom domain with an
Azure-managed certificate (`custom_domain_name` in `environments/dev.tfvars`).
Its CNAME and `asuid` TXT records are the `health` entry in
[jay-withers/cloudflare](https://github.com/jay-withers/cloudflare), DNS only,
and both must resolve before an apply that binds it. `make url` prints the
default `*.azurecontainerapps.io` address, which keeps working. Add it to the
phone's home screen, where the manifest opens it without browser chrome.

Against the deployed app (`az login`):

```bash
make show          # the training log as JSON
make logs          # tail the app's logs
make insight       # generate a weekly insight against the real log
make garmin-sync   # sync the last 7 days from Garmin into the real log (DAYS=N to widen)
make secrets       # print the az commands that set the Key Vault secrets
```

## Local development

No Azure involved: with no `STATE_CONTAINER_URL` the log falls back to a local
file, and `settings.py` reads the passcode from the environment before Key Vault.

```bash
make install
make test
make typecheck    # mypy; CI runs it too
make e2e          # installs Chromium, then the browser tests in tests/e2e/
make seed         # a sample log, shaped exactly like the one in blob storage
make run          # http://localhost:8000 (PORT=8001 for another), passcode "local"
```

`make seed` matters more than it sounds: an empty local file leaves the app with
no block, and therefore no session screen, no suggestions and no history — the
one state with least to look at. The sample carries a block part-way through and
five sessions chosen to put every card into a different state (climbing inside
the range, ready to add weight, stalled below it, and never logged), so a change
to the session screen can be seen rather than imagined. The same sample also
seeds an achievement, a goal in each of active/achieved, a condition in each of
active/resolved, food and drinks at several frequencies (one with a start
date, one stopped), a medication in each of
active/stopped, and a weekly insight, so none of those sections is the one
blank thing in an otherwise-populated local run. `make seed FORCE=1`
replaces an existing one (make cannot take `--force` as a target argument).

It writes to the local file only, and **refuses outright when
`STATE_CONTAINER_URL` is set** — invented sessions must never reach the real log.

`make garmin-sync-local` does the same for Garmin, with `GARMIN_EMAIL` and
`GARMIN_PASSWORD` in the environment.

`make insight-local` regenerates the weekly insight against that same local
file — set `DEEPSEEK_API_KEY` in the environment first, since there is no Key
Vault to fall back to locally. Without a key it fails with the same
`secret()` error a missing `APP_PASSCODE` would.

Browsers treat `localhost` as a secure origin, so the `Secure` session cookie
works over plain http there. `httpx` does not, which is why the tests point
`TestClient` at `https://testserver`.

### Seeding a block

```bash
health import Gym_3.xlsx --name "Block 3"    # locally
make import FILE=/path/to/Gym_3.xlsx NAME="Block 3"   # against the real blob
```

It imports the **prescription** — exercise names, sets, rep range, rest — and the
recorded weight as a seed so the first suggestion is not blind. It deliberately
does not turn the achieved-reps cells into a logged session: they carry no date,
and inventing one would put a lie at the head of the history.

## Deploying

**Releases deploy themselves.** When a merge publishes a new image,
`cd-publish`'s `deploy` job runs this same `make deploy IMAGE_TAG=<release>`
against dev, through the shared `container-apps-deploy.yml` (OIDC in the `dev`
GitHub environment). To redeploy an existing tag — after a failed deploy, or an
apply that recreated a workload — run `cd-publish` from the Actions tab with
that tag. Running `make deploy` by hand is for anything else.

**Every deploy is smoke-tested, and a failed one rolls back.** Before deploying,
the workflow records `make deployed-tag` (the tag on the app now). After it,
`make smoke` (jay-withers/workflows' `scripts/smoke.sh`, fetched at the pinned
commit) checks that the app and every job are
configured with the new tag (the backup job included), that the app's `/healthz` reports it as `version`
on its default FQDN (allowing five minutes for a cold start), and that
`/readyz` answers 200. It then starts one run of each job with its args swapped
for `health selfcheck`, which loads the settings, resolves every secret the
jobs read and reads the log, sending and writing nothing, and waits for both
runs to succeed. Finally it loads the app's home page in Chromium and fails on
any console error, so a broken template or a CSP block can't go live. If the deploy or the smoke test fails, the workflow
redeploys the recorded tag, smoke-tests that, and fails the run, so a
`deploy-failed` issue says whether dev is back on the old version. Rolling back
moves the image only: a release must not change the blob's shape in a way the
previous version can't read.

```bash
make build IMAGE_TAG=v0.1.0
make push  IMAGE_TAG=v0.1.0
make deploy IMAGE_TAG=v0.1.0
make smoke IMAGE_TAG=v0.1.0   # what CI checks after a deploy
```

`terraform apply` creates the app and jobs on dev-containers' `placeholder`
image, which answers 200 on every path and exits 0 in a job, so the first apply
never depends on a release existing. After that the image and env sit
under `ignore_changes` and `make deploy` (az cli) owns them, so a plan reports no
change even when the running image has moved on.

**The tag must be immutable.** Container Apps creates a revision only when the
template changes, so re-pushing `latest` deploys nothing and reports success.

### The one rule about `command`

**The container sets no `command`.** The Dockerfile's `ENTRYPOINT` owns the
executable name and `args = ["serve"]` picks the subcommand.

market-agent took a full outage from the opposite arrangement in September 2026:
`command = ["marketagent"]` sat under `lifecycle { ignore_changes }`, went stale
when the console script was renamed, and every workload crash-looped on
`exec: "investagent": executable file not found`. The Terraform had already been
corrected; the ignore meant no apply ever pushed it.

## First-time setup

Ordering-sensitive:

1. In [jay-withers/github-repos](https://github.com/jay-withers/github-repos):
   add the repository and `state_consumers` entries to
   `terraform/terraform.tfvars` and apply. That creates the state container
   too.
2. Nothing to set by hand for CI: `github-repos` puts `AZURE_CLIENT_ID`,
   `AZURE_TENANT_ID` and `AZURE_SUBSCRIPTION_ID` on this repo's `dev`
   environment.
3. `make apply`. After this first apply, Terraform changes go through
   `cd-terraform`: it plans on merge and applies when you run it by hand.
4. `make secrets` and run what it prints to set `APP-PASSCODE`,
   `DEEPSEEK-API-KEY`, `GARMIN-EMAIL`, `GARMIN-PASSWORD`, `RESEND-API-KEY`,
   `INSIGHT-EMAIL-TO`, and the backup's `R2-ACCESS-KEY-ID`,
   `R2-SECRET-ACCESS-KEY` and `BACKUP-AGE-DRILL-KEY` (see
   [Backups](#backups)). The insight and
   Garmin sync jobs fail at their next scheduled run, rather than at apply
   time, if any of these are skipped — they resolve secrets the same way
   `APP-PASSCODE` is resolved, lazily and at runtime.
5. **Flip the GHCR package to public.** New packages default to private
   regardless of repository visibility, and there is no pull secret.
6. `make import FILE=Gym_3.xlsx NAME="Block 3"`.
7. Merge something that releases the app, or run `make deploy IMAGE_TAG=<first
   release>`: until then the app serves the placeholder and the jobs do
   nothing.

## Backups

The log is one blob in one LRS storage account. Versioning, soft delete and
the delete lock cover a bad write or a slip of the hand, but not losing the
subscription. So the **backup job** (`health backup`, 02:30 UTC daily) copies
`gymlog.json` and `chat.json` to the cloudflare repo's R2 bucket
`jw-app-backups`, encrypted with [age](https://age-encryption.org):

- `daily/gym-log/<UTC timestamp>/<name>.age`, kept 30 days. The timestamp
  is when the copy was taken, so the 02:30 copy holds the log as the day
  before ended.
- `monthly/gym-log/<yyyy-mm>/<name>.age`, written by the first successful run
  in the month, kept a year.

Nothing is overwritten: a rerun adds a copy beside the earlier ones.

Each copy is encrypted to two keys. One is **the owner's**, whose public half
is `backup_age_recipient` in `environments/dev.tfvars` and whose private half
lives only in a password manager. The other is a **drill key** in Key Vault
(`BACKUP-AGE-DRILL-KEY`). After every upload the job downloads the copy,
decrypts it with the drill key, checks it matches byte for byte and parses
it. Any failure fails the job, and the platform's job-failure alert fires.

**Setup (once):**
1. An R2 *Account API token* with **Object Read & Write** on `jw-app-backups`
   only. Put its two halves in Key Vault as `R2-ACCESS-KEY-ID` and
   `R2-SECRET-ACCESS-KEY` (`make secrets` prints the commands).
2. The drill key: `make secrets` prints a command that generates one
   straight into Key Vault. Nobody needs to see it.
3. All three must be in Key Vault **before** a release with the backup job
   deploys. `selfcheck` checks them in every job, so a missing one fails the
   smoke test and rolls the release back.

**Restoring.** Download the newest copy from the R2 dashboard (or any S3
client). Then decrypt it with the private key from the password manager,
saved for the moment to a file outside any repository (never `echo` it on a
command line, where shell history keeps it):

```bash
age -d -i ~/backup.key gymlog.json.age > gymlog.json && rm ~/backup.key
```

`mise exec age@latest -- age …` works where age isn't installed. Before
uploading the result over a live log, check it reads:
`LOCAL_STATE_PATH=gymlog.json uv run health show | head`. Then put it back
with `az storage blob upload --auth-mode login --overwrite` into the
container `make show` reads, or into a new storage account after a rebuild.

## CI

Every workflow is a thin caller of a reusable workflow in
[jay-withers/workflows](https://github.com/jay-withers/workflows), pinned by
commit SHA with the tag as a comment. Required checks are set in `github-repos`,
not here: `pre-commit / Pre-commit`, `test / Test`, `terraform / Terraform`,
`terraform-plan` and `container-build`. Read them off `gh pr checks` rather
than inferring them. `test / Test` includes mypy, ruff and two coverage floors (total coverage of
`health`, and the lines a PR changes, must each be at least 90%) and the browser
tests in `tests/e2e/`, against a Chromium the workflow installs. `ci-codeql` scans
the workflows, and code scanning is on, so a new high or critical alert blocks
the merge.

`cd-tag` → `cd-publish` releases on every merge and deploys when app files
changed (see [Deploying](#deploying)). `schedule-drift` plans dev nightly and
records drift in the platform's `OpsEvents_CL` table; `manual-terraform-unlock`
releases a stuck state lock.

`ci-container-build`'s **`container-build`** gate is a required check. The
workflow runs on every pull request; a `changes` job decides whether the image
build runs, and the gate passes when it was skipped and fails when it failed. It
used to be path-filtered on the trigger and so could not be required, which let
Renovate auto-merge a Python 3.15 base image that could not build.

`ci-terraform` plans dev on every pull request that touches Terraform and posts
the plan as a comment; `terraform-plan` is its always-reporting gate.
`cd-terraform` plans dev on merge with the same shared workflow, in the `dev`
GitHub environment holding the Azure login variables, and applies only when
run by hand (Actions → Run workflow). A merge whose plan has changes opens a
`terraform-pending` issue until then. The
pipeline identity is Contributor and conditioned RBAC Administrator on
`rg-gymlog-dev`, both granted by github-repos, which also owns the group, so a
role assignment inside the group applies through cd-terraform too. Key Vault and blob
access go to the object IDs in `environments/dev.tfvars`, not to whoever
applies.

Generated Terraform reference: [`terraform/README.md`](terraform/README.md).

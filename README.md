# health

A training log for two full-body sessions a week, running on Google Cloud Run.
It replaces a spreadsheet, and it tells you what to lift next.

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

So: every session is added to the record and never overwritten by the next, the
next load is derived from the last session rather than recalled, and rotating
the exercises every eight weeks adds to the record instead of resetting it.

## How it decides what to suggest

Double progression, which is what the rep ranges in the sheet already implied
without acting on:

| Last session | Next |
| --- | --- |
| every set at or above the top of the range | add the exercise's increment, back to the bottom of the range |
| any set below the bottom of the range | hold the weight, and say so |
| you ticked **Struggled with this** | hold the weight, no extra rep |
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
every slot). All exercises adds a Muscle column: every slot the exercise was
logged under. Tap the Exercise, Muscle or Last trained header to sort by it
(`&sort=name|muscle|date&dir=asc|desc`; a second tap flips it). Names that
differ only in case or surrounding spaces are one exercise, shown as last typed. Each name opens `/exercise?name=<name>` (a
query, not a path segment, so a name like `..` or `a/b` still works): its
estimated 1RM chart across every block, then its top set per session, newest
first until you tap the Date or Top set header (`&sort=date|weight&dir=asc|desc`;
a second tap flips it). ▲ marks its best top set (heaviest, then most reps), once, on the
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
  words as Strength insights, and one you struggled with last time says so.
- **Recent sessions** (`/sessions`): the last eight sessions, newest first,
  with their day, muscles trained, exercises and sets, and a link to all of the
  current block's when it has more. Each date opens
  `/sessions/view?date=<date>&day=<day>`: every exercise in the order logged,
  its muscle and every set (top set in bold), with ↑, = or ↓ against the
  previous time that exercise was done, and finishers' times. Each has a
  **Remove** button.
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
date and length, and each exercise's name, sets, rep range, rest, increment,
starting weight and Cable tick. It keeps its id, which is what logged sessions reference,
so editing never touches what was lifted. Renaming a movement restarts its
weight suggestions, the same as swapping it in a new block, because
suggestions follow the exercise name. Adding or removing exercises or days is
not supported; that is still a new block.

Each session card also has a **note for next time**: "seat on 4", "blue
handle". It shows on that exercise's card every session until a save replaces
it, and clearing the box removes it. It's overwritten on purpose
(`Log.exercise_notes`), because it's a reminder, not a record of what happened.
It's keyed by exercise name, like weight suggestions, so a renamed exercise
starts without one. A note can be saved on its own, before any sets, without
starting a session.

A cable exercise's card also has a **Rope height** box, a number of 0 or more
(decimals allowed), which works like the note: keyed by exercise name,
prefilled until a save changes it, removed when cleared, and savable before
any sets (`Log.cable_heights`). A height already saved as words is quoted
above the box and an empty box doesn't remove it: enter a number to replace
them. Which exercises are cable ones is the **Cable** tick in **Edit block**;
until you change it, a name containing "cable" or "rope" is ticked. **Edit
block** saves what the box shows, so a renamed exercise keeps the tick you can
see, and a tick you change also applies to that exercise on the other day.
**New block** shows no tick: the choice follows the exercise's name, and a
name not already chosen is ticked or not by the rule above.

**Struggled with this** marks that exercise in that session only. The next
card for it says to stay at that weight, even in a new block, and neither
weight nor reps go up. That session is marked in the past-session view and the
exercise history, and the weekly insight and Chat are told not to suggest
going heavier. It needs sets to go with it, and doesn't by itself make a lift
stalled in Strength insights.

Each set is a row of two boxes, reps then weight, and each box shows its
unit (`reps`, `kg`) inside it on the right, so a block's first session,
which has no placeholders, still says which is which. The placeholders, when
there are any, are the bare numbers done on that set last time in this block.

A set needs both numbers: reps with no weight, or a weight with no reps, is
refused with an error on the card. Nothing from that save is recorded, and what
was typed stays in the boxes. `0` is a weight, for bodyweight. To remove a
recorded set, clear its reps and save. A finisher's time is refused if it can't
be read. A card says **saved** only while its boxes match the log, and leaving
by **Finish** or a link in the header warns about anything not saved yet.

To take a whole exercise out, added ones included, use **Remove** on its card,
which asks first. It keeps the note and rope height. Removing a session's only
exercise removes the session, and a slot typed by hand goes with the last
exercise to use it. An earlier session's exercises have the same button on its
own page, opened from **Recent sessions** or its block. That is all that can be
changed once the day is over.

Every session page ends with **Add an exercise**, for anything the block
doesn't prescribe, and `/session/manual` is a day that is nothing but that
form, for training on any day. It starts with one set; **Add set** adds
another row, up to `MAX_EXTRA_SETS` (20). Weight is optional, since a blank is
bodyweight. Anything else missing is named on the form. After a save the form
comes back empty for the next exercise. Until then, what is typed is kept on the
phone as a draft, like the cards.

Adding an exercise already added today puts the new sets after its earlier ones
and keeps both notes, up to `MAX_EXTRA_SETS` in all. One of the day's planned
exercises is refused there: log it on its own card.

Opened again later the same day, `/session/manual` shows the empty form with
what was already logged folded under **Logged today** below it, newest first,
open only straight after adding or removing one. Another exercise still joins
the same session.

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
  names reach Gemini. Both prompts tell the
  model never to advise starting, stopping or changing a medication.
- **Weekly summary** (`/insights/ai`, its own home tile) — a Gemini-generated
  summary of the week, dated by when it was generated rather than the week it
  covers, written on a weekly schedule by
  the `health-insight` Cloud Run job
  (`terraform/main.cloud-run-job.insight.tf`), fired by Cloud Scheduler.
  The app scales to zero between workouts, so nothing in-process could fire a
  weekly timer; the job exists specifically to run on a schedule regardless of
  whether anyone has opened the app that week. There is no cooldown between
  runs, so the page also has a "Generate insight now" button that calls
  Gemini in-process and blocks the request for the few seconds that takes;
  `make insight` runs the same generation by hand against the real log, and
  `gcloud run jobs execute health-insight` triggers the deployed job directly. Each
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
  no public API for one. Written on a daily schedule by the `health-garmin`
  job (`terraform/main.cloud-run-job.garmin.tf`), same reasoning as the
  insight job, plus a "Sync Past 7 Days" button on the page. Retention
  (`GARMIN_RETENTION_DAYS`) is a fixed rolling 90 days, enforced at write time
  (`Log.with_garmin_sync`) rather than as a display filter, so the document
  this app is built around stays a size it can never outgrow — but each sync
  only re-fetches the trailing 7 days (`GARMIN_SYNC_DAYS`) from Garmin, since
  a day already synced doesn't change; older history survives because
  `with_garmin_sync` merges each sync's week on top of what's already there
  instead of replacing it. A cached login session is stored as a second small
  object in the same bucket the log lives in, so the job re-authenticates
  with a password only when that cache is missing or rejected — not on every
  run, which is the kind of thing an unofficial API punishes. Each sync also
  reads the birth date from the Garmin profile (`Log.birth_date`); the page
  shows the age it gives, and the insight and Chat read it.
- **Chat** (`/chat`) — a conversation with Gemini about training, recovery
  and health. Every turn re-sends the same context the weekly insight is built
  from, bar the previous insight (age, last 7 days of sessions, active and
  recently resolved conditions, goals, typical diet and what was given up
  recently, current and recently stopped medication, Garmin recovery),
  plus the current block's full prescription and the last three results per
  slot — the insight lists those only when a block is ending, which left a
  week-one "what do you think of my new block?" unanswerable. All of it is
  rebuilt from the log at that moment rather than stored, followed by the last
  20 messages. The conversation itself lives in its own `chat.json` object beside
  the log, not inside it: it is talk *about* the record, so it neither grows
  the one document that cannot be lost nor competes for its generation. Capped at
  the last 200 messages, and cleared by hand. A failed reply is a 502 that
  saves nothing, so the message has to be retyped rather than half-recorded.

## Design

Everything is in the `jaywithers-health-dev` project, in europe-west1:

- **A Cloud Run service, `health`**, from none to one instance. Anyone can reach
  it; [signing in](#signing-in) is the gate.
- **Three Cloud Run jobs** (`health-insight`, `health-garmin`,
  `health-backup`), each fired by Cloud Scheduler, and two for
  [failing over](#failing-over-to-azure) that do nothing yet.
- **One JSON object** in the `jaywithers-health-dev-log` bucket holds
  everything. Two sessions a week is about 2 KB, so a year is about 100 KB:
  there is no query to serve and nothing to justify a database. The bucket is
  versioned, keeps deleted objects for 30 days and has `prevent_destroy`.
- **Secret Manager** for the secrets, read by one runtime service account with
  access to each secret and to the log bucket, plus gcp-landingzone's grant to
  call models.
- **Gemini 3.5 Flash-Lite on Vertex AI** writes the insight and the Chat
  replies, at the EU endpoint: health data is processed in the EU, and Google
  doesn't train on it. It may cache a prompt for up to 24 hours, and keep one
  its abuse checks flag for up to 90 days. It needs no key: the runtime service
  account signs in.
- **Images stay on GHCR**, pulled through gcp-landingzone's Artifact Registry
  proxy.
- **Monitoring** is Cloud Logging and Cloud Monitoring: email alerts for a
  crashed container and no verified backup in 25 hours. Errors and page timings
  also go to [Sentry](#errors-and-slow-pages-in-sentry). A failed job run shows
  in gcp-observability, which the daily estate check reads each morning.
  Its request figures use a metric from here that leaves out the failover Worker's
  check every minute.
- **Server-rendered Jinja2**, no build step, no SPA, one image.
- **Google or a passcode, then a signed cookie** valid for thirty days.

The projects, the deploy identity, the state bucket and the image proxy come
from [jay-withers/gcp-landingzone](https://github.com/jay-withers/gcp-landingzone).

### Cost

Under $1 a month: Cloud Run, Cloud Scheduler (three free jobs), Logging and
Monitoring fit their free tiers, Secret Manager is about $0.36 (twelve
secrets against six free versions) and the buckets are pennies.

**The cold start is paid once per workout, not once per set.** Open it before the
first exercise and wait. Keeping an instance standing would cost more than
everything else together.

## Using it

The app is at `https://health.jaywithers.uk`, a Cloud Run domain mapping with a
Google-managed certificate. The mapping is [made by hand](#first-time-setup), and
`custom_domain_name` in `environments/dev.tfvars` is the name the emails link to.
Its CNAME to `ghs.googlehosted.com` is the `health` entry in
[jay-withers/cloudflare](https://github.com/jay-withers/cloudflare), proxied, with
the failover Worker in front: it passes people on to Google, or to the
[standby](#failing-over-to-azure) when Google is down.
`make url` prints the service's `run.app` address, which works whatever DNS
says. Add it to the phone's home screen, where the manifest opens it without
browser chrome.

Against the deployed app (`gcloud auth login`, and
`gcloud auth application-default login` for the ones that run here):

```bash
make show          # the training log as JSON
make logs          # tail the app's logs
make insight       # generate a weekly insight against the real log
make garmin-sync   # sync the last 7 days from Garmin into the real log (DAYS=N to widen)
make secrets       # print the commands that set the secrets
```

`make secrets` reads each value from the keyboard, so it is never part of a
command: type it, press Enter, then Ctrl-D. A running service reads a changed
secret on its next start.

## Signing in

The passcode always works. **Sign in with Google** appears above it once it is
set up, and lets in only the email addresses you list. The
[Azure standby](#signing-in-on-the-standby) shows **Sign in with Microsoft**
instead, as Google may be what is down.

One Google OAuth client, in the project `jaywithers-platform`, serves every app.
It stays in **Testing** on purpose, as publishing it needs a privacy policy. So
everyone allowed in must be in two places: Google's list of test users and this
app's `allowed_emails`.

To set it up:

1. Open the [Google Auth Platform](https://console.cloud.google.com/auth/overview?project=jaywithers-platform)
   and check the project is `jaywithers-platform`.
2. Under **Clients**, open the client that is there and add exactly this
   authorised redirect URI:

   ```text
   https://health.jaywithers.uk/login/google/callback
   ```

3. Under **Audience > Test users**, add the address of everyone to let in.
4. Take the line saved in your password manager when the client was made, and
   change `allowed_emails` to who may open this app. Save it as this app's, on
   one line:

   ```json
   {"client_id": "...", "client_secret": "...", "allowed_emails": ["...", "..."]}
   ```

5. Run `make secrets`, then the `GOOGLE-SIGN-IN` command it prints. The command
   waits without saying anything: paste the line, press Enter, then Ctrl-D.
6. Check it was stored whole. This prints how many people are allowed, and never
   the line itself:

   ```bash
   gcloud secrets versions access latest --secret GOOGLE-SIGN-IN --project jaywithers-health-dev \
     | python3 -c 'import json, sys; line = json.load(sys.stdin); line["client_id"], line["client_secret"]; print("OK, people allowed:", len(line["allowed_emails"]))'
   ```

7. Start a new revision, so the service reads it:

   ```bash
   gcloud run services update health --region europe-west1 \
     --project jaywithers-health-dev --update-env-vars "GOOGLE_SIGN_IN_CHANGED=$(date +%s)"
   ```

8. Open <https://health.jaywithers.uk/login>, choose **Sign in with Google**, and
   check you land on the home page.

List Gmail or Google Workspace addresses: for any other, Google can't promise
that the account is still its owner's.

**To add someone**, do step 3, add them to `allowed_emails` in the saved line,
then repeat steps 5 to 7.

**To remove someone**, take them out of `allowed_emails` and repeat steps 5 to 7:
step 7 signs them out. If they know the passcode they can still use it, so change
`APP-PASSCODE` too, before step 7, which then signs everyone out. Take them out of
the test users as well, unless they use another app.

Either way, then destroy the previous versions, which are billed until you do.

**To turn it off**, destroy every `GOOGLE-SIGN-IN` version and repeat step 7. The
button goes, and everyone who used it is signed out.

If the button is missing, look for a `GOOGLE-SIGN-IN` warning in the service's
logs: the app writes one when the line is malformed or can't be read. If Google
itself says access is blocked, the address isn't a test user, or the redirect URI
in step 2 doesn't match.

### Signing in on the standby

It takes the same passcode, so a browser signed in that way stays signed in when
health moves. Someone signed in with Google has to sign in again, and the other
way round. Microsoft lets in the Azure accounts in
`key_vault_administrator_object_ids`. To set it up:

1. Run `make microsoft-sign-in` once `cd-terraform-standby` has applied. It prints
   the commands that register the app, for you to paste into a shell signed in to
   Azure as the owner. They register two addresses to return to: the standby's own
   and `https://health.jaywithers.uk`.
2. Put the `microsoft_client_id` line they print in
   `terraform/standby/terraform.tfvars` and merge it.
3. Run `cd-publish` with the live release's tag, so the app is told. It redeploys Google
   first; `make deploy-standby` does the standby alone.

To turn it off, empty `microsoft_client_id`, merge and deploy. If the button is
missing, look for `microsoft sign-in is off` in the standby's logs.

## Asking Claude about your training

`/mcp` is a read-only [MCP](https://modelcontextprotocol.io) server, so a Claude
app can answer "how's my squat progressing?" from the log. It is off until you
give it a token.

| Tool | Returns |
|---|---|
| `training_summary` | The current block, its week and prescription, sessions in the last N days (7 unless asked) and active goals |
| `exercise_history` | One exercise's sets and notes by date, your reminder note and rope height, and what to try next time |
| `list_exercises` | The exercise names |
| `activity_and_recovery` | Garmin activities, and average steps, resting heart rate and sleep, over N days |
| `training_plan` | Every block, past and current, the slots, exercise notes and rope heights |
| `training_sessions` | Every session in full, optionally between two dates |
| `goals_and_achievements` | Goals in every status, and achievements |
| `medical_history` | Injuries and conditions, medications current and stopped, birth date and age |
| `diet` | Food and drink, including what was stopped, and the old free-text descriptions |
| `garmin_records` | Activities with heart rate zones, days and fitness readings, optionally between two dates, and the last sync time |
| `saved_insights` | The saved AI summaries |
| `chat_history` | The conversation on the chat page |

**Everything stored is readable**, medication, injuries, diet, notes and chat
included, and what a tool returns goes to Claude. Never sent: secrets, the
passcode, this token and the Garmin login session. Long record lists come a page
at a time, and a cut answer says how to get the rest. Dated records are newest
first (by start date where there is one, stopped and resolved ones included),
with active goals, conditions and medications and current diet items ahead of
the others. Goals have no start date, so within each group they are in no date
order.

To set it up:

1. Make a long random token (`openssl rand -hex 32`) and keep it in your
   password manager.
2. Store it with the `MCP-TOKEN` command `make secrets` prints.
3. Start a new revision, so the service reads it:

   ```bash
   gcloud run services update health --region europe-west1 \
     --project jaywithers-health-dev --update-env-vars "MCP_TOKEN_CHANGED=$(date +%s)"
   ```
4. In claude.ai, add a custom connector with the URL
   `https://health.jaywithers.uk/mcp` and the request header
   `Authorization: Bearer <token>`.

The token opens `/mcp` only, never the pages, and neither the passcode nor
any other sign-in opens `/mcp`. Without the right one it answers 401; with none set
up, 404; and 503 when the secret can't be read.

**The service keeps what it read** until its instance stops, the finding that
there was no token included, which is why step 3 doesn't wait for it to scale to
zero.

To change the token, store a new one as in step 2, disable or destroy the
previous version (only a destroyed one stops being billed), repeat step 3, then
remove the connector in claude.ai and add it again with the new header. To turn
`/mcp` off, disable every `MCP-TOKEN` version and repeat step 3: it then answers
503.

## Errors and slow pages in Sentry

The service and the jobs on Google send their own errors to
[Sentry](https://sentry.io) (EU), as the service `health`, and the service sends how long
its pages took. Nothing here depends on
Sentry: without its address (the DSN), or when it is down, the app and the jobs work as
before. A page that fails
waits up to 2 seconds for its report to go.

- **Sent:** each crashed page, `/mcp` tool or job, and each line logged at ERROR, with
  the version, environment, job (`insight`, `garmin-sync`, `backup`, `replicate` or
  `failback`), logger, the line's fixed text, a page's method and route
  (`/goals/{goal_id}`, never the address asked for), and the exception's type and where
  in the code it happened. Each process sends at most 20 an hour, 10 of them from one
  log line and 5 with one cause.
- **Each page's timing:** its method, route, status and how long it took, and the same for
  each outside call it waited on, by host name only. Not health checks, icons,
  the failover Worker's check or the sign-in callbacks. Signing in to Garmin shows as a
  slow page with no call. Each process sends at most 1,500 pages and calls an hour.
- **Not sent:** exercises, loads, dates, health records or anything else the log and the
  chat hold or anyone types, the values put into a log line, exception messages, query
  strings, headers, bodies, cookies, IP addresses, who signed in, and warnings.
- **Sends nothing:** the Azure standby, anything on a laptop (`make run`,
  `make insight`, tests), and every other command, `selfcheck` included. One reading
  Garmin wouldn't give is a warning, so it is only in Google's logs. So is a job stopped
  for running too long, and a copy to Azure that fails once but not on its retry.

**The lines the app writes to the clouds' own logs leave out the same things.** Cloud
Run's request log is Google's, not the app's: it still records each full address, whose
query string can name an exercise or a date, and the visitor's IP address. In the app's
lines a traceback shows each exception's type and lines but not its message, and a log
that breaks a rule is reported only as how many problems are in which lists. To see
those problems in full, restore a backup onto a laptop:
[`make restore-local`](#backups) prints each one.

To set it up:

1. In Sentry, open the project's **Settings**, then **Client Keys (DSN)**, and copy the
   DSN. This repo is public, so never put it in a file here.
2. Store it with the `SENTRY-DSN` command `make secrets` prints. The jobs read it on
   their next run.
3. Start a new revision, as the service reads it only when it starts:

   ```bash
   gcloud run services update health --region europe-west1 \
     --project jaywithers-health-dev --update-env-vars "SENTRY_DSN_CHANGED=$(date +%s)"
   ```

4. Look in the service's logs for a `Sentry is off` warning, which means the DSN
   couldn't be read or is malformed. With none stored, or one Sentry itself refuses, the
   app says nothing.

To turn it off, disable every `SENTRY-DSN` version and repeat step 3. The service and
jobs then log one `Sentry is off` warning each time they start.

## Local development

No Google Cloud involved: with no `STATE_BUCKET` the log falls back to a local
file, and `settings.py` reads the passcode from the environment before Secret
Manager.

```bash
make install
make test
make typecheck    # mypy; CI runs it too
make e2e          # installs Chromium, then the browser tests in tests/e2e/
make seed         # a sample log, shaped exactly like the one in the bucket
make run          # http://localhost:8000 (PORT=8001 for another), passcode "local"
```

`make run` answers only this machine, because that passcode is public. To open
it on a phone, set your own: `APP_PASSCODE=... make run BIND=0.0.0.0`.

The sign-in page shows only the passcode. To try Google sign-in locally, fill in
`PUBLIC_URL` and `GOOGLE_SIGN_IN` in a `.env` copied from `.env.example`.

`make seed` matters more than it sounds: an empty local file leaves the app with
no block, and therefore no session screen, no suggestions and no history — the
one state with least to look at. The sample carries a block part-way through and
five sessions chosen to put every card into a different state (climbing inside
the range, ready to add weight, stalled below it, struggled with, and never logged), so a change
to the session screen can be seen rather than imagined. The same sample also
seeds an achievement, a goal in each of active/achieved, a condition in each of
active/resolved, food and drinks at several frequencies (one with a start
date, one stopped), a medication in each of
active/stopped, and a weekly insight, so none of those sections is the one
blank thing in an otherwise-populated local run. `make seed FORCE=1`
replaces an existing one (make cannot take `--force` as a target argument).

It writes to the local file only, and **refuses outright when
`STATE_BUCKET` is set** — invented sessions must never reach the real log.

`make garmin-sync-local` does the same for Garmin, with `GARMIN_EMAIL` and
`GARMIN_PASSWORD` in the environment.

`make insight-local` regenerates the weekly insight against that same local
file. It calls Gemini as you, so run `gcloud auth application-default login`
first, then `GCP_PROJECT=jaywithers-health-dev make insight-local`.

Browsers treat `localhost` as a secure origin, so the `Secure` session cookie
works over plain http there. `httpx` does not, which is why the tests point
`TestClient` at `https://testserver`.

### Seeding a block

```bash
health import Gym_3.xlsx --name "Block 3"    # locally
make import FILE=/path/to/Gym_3.xlsx NAME="Block 3"   # against the real log
```

It imports the **prescription** — exercise names, sets, rep range, rest — and the
recorded weight as a seed so the first suggestion is not blind. It deliberately
does not turn the achieved-reps cells into a logged session: they carry no date,
and inventing one would put a lie at the head of the history.

## Deploying

**Releases deploy themselves**, except one with a major dependency update, or
while Terraform is waiting to be applied or failed: those open a
`deploy-pending` issue and wait for `cd-publish` to be run with the tag. When a
merge publishes a new image,
`cd-publish`'s `deploy` job runs this same `make deploy IMAGE_TAG=<release>`
against dev, through the shared `container-apps-deploy.yml` with `cloud: gcp`
(Workload Identity Federation in the `dev` GitHub environment). To redeploy an existing tag — after a failed deploy, or an
apply that recreated a workload — run `cd-publish` from the Actions tab with
that tag. Running `make deploy` by hand is for anything else.

**Every deploy is smoke-tested, and a failed one rolls back.** Before deploying,
the workflow records `make deployed-tag` (the tag on the service now). After it,
`make smoke` (jay-withers/workflows' `scripts/smoke-cloud-run.sh`, fetched at <!-- docs-check: ignore -->
the pinned commit) checks that the service and every job are configured with the
new tag, that `/health` on the `run.app` URL reports it as `version` (allowing
five minutes) and that `/ready` answers 200. It then starts one run of each job
with its args swapped for `health selfcheck`, which loads the settings, resolves
every secret the jobs read and reads the log, sending and writing nothing, and
waits for the runs to succeed. Finally it loads the app's home page in Chromium
and fails on any console error, so a broken template or a CSP block can't go
live. If the deploy or the smoke test fails, the workflow redeploys the recorded
tag, smoke-tests that, and fails the run, so a `deploy-failed` issue says
whether dev is back on the old version. Rolling back moves the image only: a
release must not change the log's shape in a way the previous version can't
read. The first release deployed to Cloud Run is the oldest one that can run
there, so there is no rolling back past it.

`/health` and `/ready` are `/healthz` and `/readyz` under other names, because
Cloud Run's front end may answer a path ending in `z` itself.

```bash
make build IMAGE_TAG=v0.1.0
make push  IMAGE_TAG=v0.1.0
make deploy IMAGE_TAG=v0.1.0
make smoke IMAGE_TAG=v0.1.0   # what CI checks after a deploy
```

`terraform apply` creates the service and jobs on dev-containers' `placeholder`
image, which answers 200 on every path and exits at once in a job, so the first
apply never depends on a release existing. After that the image and env sit
under `ignore_changes` and `make deploy` (gcloud) owns them, so a plan reports
no change even when the running image has moved on.

### The one rule about `command`

**The containers set no `command`.** The Dockerfile's `ENTRYPOINT` owns the
executable name and `args = ["serve"]` picks the subcommand.

market-agent took a full outage from the opposite arrangement in September 2026:
`command = ["marketagent"]` sat under `lifecycle { ignore_changes }`, went stale
when the console script was renamed, and every workload crash-looped on
`exec: "investagent": executable file not found`. The Terraform had already been
corrected; the ignore meant no apply ever pushed it.

## First-time setup

Ordering-sensitive:

1. gcp-landingzone's bootstrap and foundation, and this repo's `gcp` block in
   [jay-withers/github-repos](https://github.com/jay-withers/github-repos),
   which puts `GCP_WORKLOAD_IDENTITY_PROVIDER` and `GCP_SERVICE_ACCOUNT` on the
   `dev` environment.
2. Run `cd-terraform` from the Actions tab.
3. Create the domain mapping once, signed into `gcloud` as an owner of
   `jaywithers.uk` in Search Console. Terraform doesn't manage it, because the
   pipeline identity isn't an owner.

   ```bash
   gcloud beta run domain-mappings create --service=health --domain=health.jaywithers.uk \
     --region=europe-west1 --project=jaywithers-health-dev
   ```
4. Set the secrets: `make secrets` prints the commands for `APP-PASSCODE`,
   `GARMIN-EMAIL`, `GARMIN-PASSWORD`, `RESEND-API-KEY`,
   `INSIGHT-EMAIL-TO`, `MCP-TOKEN` (optional, see
   [Asking Claude](#asking-claude-about-your-training)), `GOOGLE-SIGN-IN` (optional,
   see [Signing in](#signing-in)), `SENTRY-DSN` (optional, see
   [Errors and slow pages in Sentry](#errors-and-slow-pages-in-sentry)), and the
   backup's `R2-ACCESS-KEY-ID`,
   `R2-SECRET-ACCESS-KEY` and `BACKUP-AGE-DRILL-KEY` (see
   [Backups](#backups)).
5. **The GHCR package must be public**: there is no pull secret.
6. Run `cd-publish` with a release tag. Until then the service serves the
   placeholder and the jobs do nothing.
7. Point the `health` DNS record at `ghs.googlehosted.com`. TLS errors for up to
   an hour are expected while Google issues the certificate.

## Backups

The log is one object in one regional bucket. Versioning, soft delete and
gcp-landingzone's deny policy on deleting buckets cover a bad write or a slip of
the hand, but not losing the project. So the **backup job** (`health backup`, 02:30 UTC daily) copies
`gymlog.json` and `chat.json` to the cloudflare repo's R2 bucket
`jw-app-backups`, encrypted with [age](https://age-encryption.org):

- `daily/health/<UTC timestamp>/<name>.age`, kept 30 days. The timestamp
  is when the copy was taken, so the 02:30 copy holds the log as the day
  before ended.
- `monthly/health/<yyyy-mm>/<name>.age`, written by the first successful run
  in the month, kept a year.

Nothing is overwritten: a rerun adds a copy beside the earlier ones.

Each copy is encrypted to two keys. One is **the owner's**, whose public half
is `backup_age_recipient` in `environments/dev.tfvars` and whose private half
lives only in a password manager. The other is a **drill key** in Secret Manager
(`BACKUP-AGE-DRILL-KEY`). After every upload the job downloads the copy,
decrypts it with the drill key, checks it matches byte for byte and parses
it. Any failure fails the job, which gcp-observability shows, and the
missing-backup alert fires once 25 hours pass without a verified copy.

**Setup (once):**
1. An R2 *Account API token* with **Object Read & Write** on `jw-app-backups`
   only. Put its two halves in Secret Manager as `R2-ACCESS-KEY-ID` and
   `R2-SECRET-ACCESS-KEY` (`make secrets` prints the commands).
2. The drill key: `make secrets` prints a command that generates one
   straight into Secret Manager. Nobody needs to see it.
3. All three must be set **before** a release with the backup job
   deploys. `selfcheck` checks them in every job, so a missing one fails the
   smoke test and rolls the release back.

**Restoring.** Download the newest copy from the R2 dashboard (or any S3
client). Then decrypt it, pasting the private key from the password manager when
asked:

```bash
make restore-local FILE=~/Downloads/gymlog.json.age CHAT=~/Downloads/chat.json.age
make run
```

`CHAT` is optional, and `FORCE=1` replaces a local log that's already there. It
checks the files first and writes nothing if one is bad, and the key is never
saved or shown. This needs no cloud, so it is also how to use health while Google
Cloud is down. What you log then stays on the laptop.

To put it back once the cloud is:

1. If the live log still exists, look for sessions newer than the backup
   (`make show`) and add them on the laptop first. Copying replaces the whole
   log, so they would vanish from the app.
2. Copy the log, and the chat if you restored or used it. The versions they
   replace are kept:

   ```bash
   gcloud storage cp .health.json gs://jaywithers-health-dev-log/gymlog.json
   gcloud storage cp .health.chat.json gs://jaywithers-health-dev-log/chat.json
   ```

3. Delete `.health.json` and `.health.chat.json`, and any file whose name starts the
   same, which an interrupted restore can leave: they are your health records,
   unencrypted.

## Failing over to Azure

**Something wrong now? Use the [runbook](docs/failover-runbook.md).** It also has the
quarterly game day, which `schedule-game-day` opens an issue for.

`failover_url` in `terraform/environments/dev.tfvars` turns this on. It names the
[Cloudflare Worker](https://github.com/jay-withers/cloudflare#healths-failover-worker) that
checks Google and decides which side is active
([the plan](https://github.com/jay-withers/factory/blob/main/docs/plans/health-failover.md)).
With it set, Google copies the log and the chat to the
[Azure standby](#the-azure-standbys-terraform) after each save, and the standby can
take over saving. The rule throughout: a save reported as successful is never
silently lost.

That one setting turns on the copying, the hourly `health-replicate` job and the alert
that emails when the copy has been behind for 3 hours. `make deploy` gives the settings
to the service and the jobs, and `make import`, `make insight` and `make garmin-sync`
pass them too, so those also check who may save. From a laptop they can't sign in to
Azure, so they ask the Worker instead, and `health-replicate` makes the copy.

To switch it on, once the Worker answers:

1. Store `FAILOVER-ADMIN-TOKEN` (`make secrets` prints the command). Without it every
   job's selfcheck fails.
2. Set `failover_url` in a `feat:` or `fix:` PR and merge. That applies it and makes a
   tag, but deploys nothing.
3. Within the hour, run `cd-publish` with that new tag, or the alert emails. An older tag
   deploys the standby without the setting, as `deploy-standby` reads it from the tag's
   own `dev.tfvars`. A failed deploy doesn't switch it off again: only the steps below do.
4. Run `health-replicate`, then check the standby's `/takeover` answers `{"ready":true}`.

To switch it off, while Google is the writer:

1. Stop the Worker failing over. The standby still has an old log, and would take
   saves on top of it.
2. Empty `failover_url` in a `feat:` or `fix:` PR, merge, and run `cd-publish` with the
   new tag.

Only one cloud may save at a time. `writer.json`, beside the copies, names it: `gcp`
(or never written), `azure`, or `failback` while the data moves back, when neither
may. A refused save shows "saving is paused" (a 503) and writes nothing.

| Setting | Where | What |
| --- | --- | --- |
| `REPLICA_CONTAINER_URL`, `REPLICA_TENANT_ID`, `REPLICA_CLIENT_ID` | Google | The container to copy to, and the identity to do it as. There is no key |
| `FAILOVER_URL` | both | The Cloudflare Worker that knows which side is active. It must be `https://`. Without it the standby is read-only |
| `FAILOVER-ADMIN-TOKEN` | Google, `failback` only | The secret the Worker's `freeze` and `activate` need |
| `LOG_CONTAINER_URL` | the standby | The container that is its only store |
| `KEY_VAULT_URI`, `AZURE_CLIENT_ID` | the standby | The vault its secrets are in, and the identity it reads them as |

Google needs all four of its settings or none. If Azure is down, a save still
succeeds while the Worker says Google is active, and logs `replica: behind`.

- `health replicate` (`health-replicate`, hourly) catches the copies up. It logs `replica: all documents current`,
  or exits 1. `ChangedOnAzureError` means a save was stranded on Azure: run
  `health failback`, even though Google is active.
- `make failback` runs `health failback` as the `health-failback` job. It freezes saves, brings the standby's data to Google and makes
  Google active. If it stops part-way, run it again. Where both sides hold saves the
  other lacks it moves nothing, reactivates the side that was saving and names both versions:
  choose with `make failback KEEP=azure` or `KEEP=google`. The other version stays in its
  bucket's or container's older versions. `KEEP=google` also settles a log on Azure
  that doesn't parse.

**`/takeover` says whether the standby may take over**: 200 and `{"ready": true}` once
the log has been copied to it and can be read and it has a `FAILOVER_URL`, otherwise 503 and `{"ready": false}`, with
the reason in its logs. The Worker has to check for that exact answer. `/readyz` doesn't
tell it: the standby is ready to be deployed as soon as its container can be read, even
empty.

On the standby the chat, new insights and Garmin syncing are unavailable, and say so.
What is already saved still shows, and training can be logged as usual.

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
warns on drift; `manual-terraform-unlock` releases a stuck state lock.

`ci-container-build`'s **`container-build`** gate is a required check. The
workflow runs on every pull request; a `changes` job decides whether the image
build runs, and the gate passes when it was skipped and fails when it failed. It
used to be path-filtered on the trigger and so could not be required, which let
Renovate auto-merge a Python 3.15 base image that could not build.

`ci-terraform` plans dev on every pull request that touches Terraform and posts
the plan as a comment; `terraform-plan` is its always-reporting gate.
`cd-terraform` applies dev on merge with the same shared workflow, in the `dev`
GitHub environment holding the `GCP_*` variables, so read the plan on the pull
request. A plan that deletes or replaces anything applies nothing: it opens a
`terraform-pending` issue and waits for a run by hand (Actions → Run workflow).
A merge that changes both applies before it deploys. The pipeline identity is
`health-deploy@jaywithers-health-dev`, granted by gcp-landingzone: it manages
the service, jobs, schedules, secrets, buckets and monitoring and creates
service accounts, but has no project IAM and can't change a service account's
policy. State is `health/dev` in the `jaywithers-tfstate` bucket.

### The Azure standby's Terraform

[`terraform/standby/`](terraform/standby/README.md) is a second root: a container
app on the shared Azure environment that takes over when Google Cloud is down
([failing over](#failing-over-to-azure)), with its own copy of the log and its own secrets.

`cd-publish` deploys each release to it once that release is live on Google and has
passed its smoke test there. A failure on the standby rolls back only the standby, and
opens its own `deploy-failed` issue. These do it by hand, signed in with `az login`, and
none of them needs Google:

```bash
make secrets-standby                     # print the commands that set its secrets
make deploy-standby IMAGE_TAG=v0.1.0     # after its Terraform is applied
make smoke-standby IMAGE_TAG=v0.1.0
make deployed-tag-standby
```

It won't start without `APP-PASSCODE`, so set that before the first deploy, to the same
passcode as Google's. A running standby reads a changed secret on its next start.

`ci-terraform` plans whichever root a pull request changes, and
`cd-terraform-standby` applies this one, signed in to Azure with the `AZURE_*`
variables github-repos sets. Its state is in Azure, so a Google outage can't block
it. An Azure failure doesn't hold Google's releases, but an open
`terraform-pending` issue for either root does. A local plan needs `az login` and
`TF_VAR_key_vault_administrator_object_ids`, then `terraform init` and
`terraform plan` in that directory.

Generated Terraform reference: [`terraform/README.md`](terraform/README.md).

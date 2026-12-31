# health: failover runbook

health runs on Google Cloud. If Google fails, a Cloudflare Worker moves
`health.jaywithers.uk` to a standby on Azure, usually within 5 minutes, and emails you.
It never moves back by itself. How it works is in the
[README](../README.md#failing-over-to-azure).

## Which side is active?

```bash
curl -s https://health-failover.jaywithers.uk/status
```

`{"active":"google","frozen":false}` is normal.

## You got the "moved to its standby" email

1. Carry on. Open `health.jaywithers.uk` and sign in with the passcode or Microsoft.
   Logging training works. Chat, new insights and Garmin syncing don't.
2. **Check before entering anything again.** A save just before the move may be missing
   until you move back.
3. Wait until Google is well: its own address answers
   `200`, not an error.

   ```bash
   curl -si https://health-yiafuzvs7q-ew.a.run.app/ready | head -1
   ```

4. [Move back](#moving-back-to-google).

## Moving back to Google

Run the `health-failback` job, either way:

- **Google Cloud console:** project `jaywithers-health-dev` → Cloud Run → Jobs →
  `health-failback` → **Execute**.
- **Signed in with `gcloud`:**

  ```bash
  gcloud run jobs execute health-failback --project jaywithers-health-dev --region europe-west1 --wait
  ```

It pauses saving, copies what Azure saved to Google and makes Google active. Last time it
took 23 seconds. If it stops part-way, run it again.

If both sides hold saves the other lacks, it moves nothing and names both versions. Choose
by running it again with `--args failback,--keep,azure` (or `google`) added. The other version
is kept as an older version.

**Don't use the Worker's `activate` after saving anything on Azure.** It moves people
without their data, and Google then refuses to save.

## You got the "standby isn't ready" email

Google is down and Azure can't take over. The Worker asks again each minute. If it goes on:

- Look for a `deploy-failed` issue in this repo, and at `ca-health-dev` in the Azure portal.
- Use health on a laptop with the last backup:
  [restoring](../README.md#backups).

## You got the "Azure copy has been behind" email

Saving usually still works, but a failover now would lose the newest saves.

1. Read the newest `health-replicate` run in Cloud Run → Jobs.
2. `ChangedOnAzureError` (a save was stranded on Azure) or `neither side may save` (a move back
   stopped part-way, so saving is paused): [move back](#moving-back-to-google), even if Google
   is active.
3. Anything else is usually Azure being down. Run the job again once it's back.

## Cloudflare is the problem

Use the side that was active directly, with the passcode. Other sign-ins return to the usual
address, so they won't work there.

- **Google**, unless you had the "moved" email and haven't moved back:
  `https://health-yiafuzvs7q-ew.a.run.app`
- **Azure**, if you had:
  `https://ca-health-dev.grayglacier-a8990ed5.northeurope.azurecontainerapps.io`. Google would
  show an old log and refuse saves. Moving back needs the Worker, so wait for Cloudflare.

If it's only the Worker that's broken and Google was active, take it out of the way: Cloudflare →
DNS → `health` → **DNS only**. The [cloudflare README](https://github.com/jay-withers/cloudflare#how-healthjaywithersuk-reaches-it)
has the steps, and the check that Google's certificate is still valid.

## Game day

One exercise a quarter. `schedule-game-day` opens an issue on the 1st of March, June,
September and December naming the one that's due. Allow half an hour, and don't start one just
before you train.

Before each:

- `status` says Google is active and not frozen.
- The newest `health-replicate` run in Cloud Run → Jobs succeeded.
- Run `health-backup` there, for a fresh backup.

Afterwards, add a line to [the record](#record).

### March: fail over and back

1. Set up the [`failover` command](https://github.com/jay-withers/cloudflare#drilling-and-moving-by-hand),
   then run `failover drill -X POST` and note the time.
2. The page says "health is having trouble" until it moves: 3 to 5 minutes. The email starts
   with "Drill:".
3. **Check that `status` says `azure`**, then log a set you'll recognise and press **Save**.
   Finish on its own doesn't save.
4. Leave it 20 minutes and open it again. It should be quick: a page that takes a minute means
   Azure went to sleep.
5. [Move back](#moving-back-to-google), and find the set on Google. Remove it with its
   **Remove** button.

To stop early: move back as in step 5. If you saved nothing on Azure,
`failover activate --json '{"side": "google"}'` is enough.

### June: restore every app's backup on a laptop

This proves your own key still opens the backups. The usual checks before a game day don't
matter here, as nothing live is touched.

1. In the Cloudflare dashboard, open the R2 bucket `jw-app-backups` and download the newest
   files: `gymlog.json.age` and `chat.json.age` from `daily/health/<time>/`, `finances.json.age` from
   `daily/finances/<time>/` and `profile.json.age` from `daily/career/<time>/`.
2. Note the time. In a checkout of each repo, run its command and paste your key when asked:

   ```bash
   # health
   make restore-local FILE=~/Downloads/gymlog.json.age CHAT=~/Downloads/chat.json.age
   # finances
   make restore-local FILE=~/Downloads/finances.json.age
   # career
   make restore-local FILE=~/Downloads/profile.json.age
   ```

3. After each, `make run`, sign in with the passcode `local`, and look for something recent: the
   newest session, this month's figures, your current role.
4. Delete the unencrypted files: `.health.json` and `.health.chat.json`, `.finances.json`, and
   `.career-profile.json`, plus any file whose name starts the same, which an interrupted
   restore can leave. Then delete the downloads.

If one fails, its README's Backups section has the detail:
[health](../README.md#backups), [finances](https://github.com/jay-withers/finances#backups),
[career](https://github.com/jay-withers/career#backups).

### September: break the Azure copy

This proves that saves still work and the alert arrives. Signed in with `gcloud`:

```bash
gcloud scheduler jobs pause health-replicate --location europe-west1 --project jaywithers-health-dev
gcloud run services update health --region europe-west1 --project jaywithers-health-dev \
  --update-env-vars REPLICA_CLIENT_ID=00000000-0000-0000-0000-000000000000
```

1. Save something. It should succeed.
2. Wait for the "Azure copy has been behind" email, about 3 hours.
3. Put it back: run `cd-publish` with the version that is live, then:

   ```bash
   gcloud scheduler jobs resume health-replicate --location europe-west1 --project jaywithers-health-dev
   gcloud run jobs execute health-replicate --region europe-west1 --project jaywithers-health-dev --wait
   ```

4. The job says `replica: all documents current`.

### December: a bad release

Ask Claude for a release that fails its smoke test. It should roll back on Google, never reach
Azure, open a `deploy-failed` issue, and not cause a failover. Revert it afterwards.

## Record

| Date | Exercise | Result |
| --- | --- | --- |
| 30 December 2026 | Fail over and back, on a temporary address | Moved in 3 min 20 s, back in 23 s. The Azure save reached Google. The first save went to Google by mistake, so check `status` first |

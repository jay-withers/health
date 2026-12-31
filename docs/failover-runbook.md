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
- **Signed in with `gcloud`:** `make failback`.

It pauses saving, copies what Azure saved to Google and makes Google active. Last time it
took 23 seconds. If it stops part-way, run it again.

If both sides hold saves the other lacks, it moves nothing and names both versions. Choose
with `make failback KEEP=azure` or `KEEP=google`. The other version is kept as an older
version.

**Don't use the Worker's `activate` after saving anything on Azure.** It moves people
without their data, and Google then refuses to save.

## You got the "standby isn't ready" email

Google is down and Azure can't take over. The Worker asks again each minute. If it goes on:

- Look for a `deploy-failed` issue in this repo, and at `health-standby` in the Azure portal.
- Use health on a laptop with the last backup:
  [restoring](../README.md#backups).

## You got the "Azure copy has been behind" email

Saving still works, but a failover now would lose the newest saves.

1. Read the newest `health-replicate` run in Cloud Run → Jobs.
2. `ChangedOnAzureError` means a save was stranded on Azure: [move back](#moving-back-to-google),
   even though Google is active.
3. Anything else is usually Azure being down. Run the job again once it's back.

## Cloudflare is the problem

- **Use Google directly**, at `https://health-yiafuzvs7q-ew.a.run.app`, with the passcode.
  Google sign-in returns to the usual address, so it won't work there.
- **Take the Worker out of the way:** Cloudflare → DNS → `health` → **DNS only**. Make Google
  active first. The [cloudflare README](https://github.com/jay-withers/cloudflare#how-healthjaywithersuk-reaches-it)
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

### June: restore a backup on a laptop

Time how long it takes to get from nothing to a working health, using the newest files in the
R2 bucket and your own key. The steps are in
[the README](../README.md#backups). Check the newest session is there, then
delete the unencrypted files.

### September: break the Azure copy

This proves that saves still work and the alert arrives. Signed in with `gcloud`:

```bash
P="--project jaywithers-health-dev"
gcloud scheduler jobs pause health-replicate --location europe-west1 $P
gcloud run services update health --region europe-west1 $P \
  --update-env-vars REPLICA_CLIENT_ID=00000000-0000-0000-0000-000000000000
```

1. Save something. It should succeed.
2. Wait for the "Azure copy has been behind" email, about 3 hours.
3. Put it back: run `cd-publish` with the version that is live, then:

   ```bash
   gcloud scheduler jobs resume health-replicate --location europe-west1 $P
   gcloud run jobs execute health-replicate --region europe-west1 $P --wait
   ```

4. The job says `replica: all documents current`.

### December: a bad release

Ask Claude for a release that fails its smoke test. It should roll back on Google, never reach
Azure, open a `deploy-failed` issue, and not cause a failover. Revert it afterwards.

## Record

| Date | Exercise | Result |
| --- | --- | --- |
| 30 December 2026 | Fail over and back, on a temporary address | Moved in 3 min 20 s, back in 23 s. The Azure save reached Google. The first save went to Google by mistake, so check `status` first |

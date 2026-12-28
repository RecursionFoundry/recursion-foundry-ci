# Linear Webhook Bridge (`deploy/linear-webhook-bridge/`)

A small Cloudflare Worker that starts W1 (`issue-to-pr.yml`) as soon as a Linear issue gets the ready-for-work label. It is optional. The scheduled poller (`tracker-intake-poll.yml`) works without it, but GitHub may delay or drop scheduled runs. In this repository, the 15-minute schedule ran about every 8 hours on average (71 runs, 2–25 December 2026).

Keep the poller running as a fallback. It picks up whatever the bridge misses.

| File | Purpose |
| --- | --- |
| `src/index.mjs` | The Worker. No npm dependencies and no build step. |
| `test/index.test.mjs` | Offline tests. Run `node --test` in this directory. |
| `wrangler.toml.example` | Configuration template. |

## What it does

1. Checks the `Linear-Signature` HMAC over the raw body, before parsing it.
2. Rejects a `webhookTimestamp` more than 60 seconds from now.
3. Ignores everything except an `Issue` of your team that was created with the ready label or just received it. It also ignores issues with a blocking label or in a state W1 does not accept.
4. Ignores a change that is more than 5 minutes old, and one that was already dispatched.
5. Creates a GitHub App token limited to one repository and `contents: write`.
6. Sends this, and nothing else from Linear:

   ```json
   { "event_type": "linear-issue-ready", "client_payload": { "issue_id": "REC-42" } }
   ```

W1 reads the issue again from Linear and repeats the label and state checks. The bridge only tells it where to look.

| Response | Meaning | GitHub called | Linear retries |
| --- | --- | --- | --- |
| `200 dispatched` | W1 was started. | yes | no |
| `200 ignored` / `200 duplicate` | Nothing to do. | no | no |
| `200 too_old` | The change is more than 5 minutes old. Left to the poller. | no | no |
| `400`, `401`, `405`, `413` | Bad request, signature, timestamp or delivery data. | no | yes |
| `409 in_progress` | Another copy of this event is being dispatched. | no | yes |
| `500 misconfigured` | A setting is missing or malformed. The log names it. | no | yes |
| `500 error` | Unexpected error, such as unavailable storage. | no | yes |
| `502 dispatch_failed` | GitHub refused or did not answer within 4 seconds. | yes | yes |

Linear [retries](https://linear.app/developers/webhooks) any answer other than 200 after 1 minute, 1 hour and 6 hours, and may disable a webhook that keeps failing. Only the 1-minute retry can still start W1; by the later ones the change is too old.

## Deploy

You need a Cloudflare account (the free plan is enough), a Linear workspace admin and permission to create a GitHub App. Run the commands in this directory.

### 1. Create a GitHub App

Create an App for the bridge only. Do not reuse the Worker App: whoever holds an App's private key can use all of its permissions.

- Repository permissions: **Contents: Read and write**. GitHub requires it for `repository_dispatch`. Add nothing else.
- Webhook: off.
- Install it on the target repository only.

Note the client ID and the installation ID (the number at the end of the installation's settings URL). Generate a private key.

This key can also push to branches that are not protected. Protect your default branch.

### 2. Configure and deploy the Worker

```bash
cp wrangler.toml.example wrangler.toml   # then edit [vars]
npx wrangler@4 login
npx wrangler@4 deploy
```

The labels, team key and state types must match `.agentic-ci.toml` in the target repository. The Worker answers `500 misconfigured` until the secrets are set.

### 3. Create the Linear webhook

In Linear, open **Settings → API → New webhook**. Enter the Worker URL, choose your one team, and select only **Issues**. Copy the signing secret.

### 4. Set the secrets

```bash
npx wrangler@4 secret put LINEAR_WEBHOOK_SECRET    # paste the signing secret
openssl pkcs8 -topk8 -nocrypt -in downloaded-key.pem | npx wrangler@4 secret put GITHUB_APP_PRIVATE_KEY
```

GitHub's key file is PKCS#1. Web Crypto only reads PKCS#8, hence the `openssl` step. Delete the downloaded file afterwards.

### 5. Check it

Run `npx wrangler@4 tail`, then add the ready label to a test issue. You should see `"outcome":"dispatched"`, and a W1 run in the repository's Actions tab. Change the issue's title: the log should say `ignored`.

### 6. Slow the poller down

Once the bridge works, run the poller less often, for example hourly (`cron: '37 * * * *'`). Do not remove it. A poll that lands between a dispatch and W1 claiming the issue starts W1 a second time (see below), and fewer polls make that less likely.

## Good to know

- **A second dispatch is not harmless.** W1 runs one job per issue and cancels the older one. If the older run had already removed the ready label, the newer one finds nothing to do and the issue is stuck until someone adds the label again. This is why duplicates are tracked in a [Durable Object](https://developers.cloudflare.com/durable-objects/), which handles one claim at a time. [Workers KV](https://developers.cloudflare.com/kv/concepts/how-kv-works/) can take 60 seconds or more to show a write elsewhere, and the [Cache API](https://developers.cloudflare.com/workers/runtime-apis/cache/) is separate in each data center.
- **What counts as a duplicate.** The same `Linear-Delivery` ID, or the same issue, action and `updatedAt`. The second check matters because the delivery ID is a header, which the signature does not cover. Records are deleted after a day.
- **A timeout is retried.** If GitHub accepts a dispatch but its answer is lost, the retry starts W1 twice.
- **Late retries are ignored.** A retry carries the issue as it was when it changed. An hour later the poller may have started W1, and a dispatch would cancel that run. This has two costs. After an outage of more than a few minutes, the issue waits for the poller. And if a poll starts W1 between the first failure and the 1-minute retry, that retry can still start W1 a second time.
- **The 1-minute retry may be rejected too.** Linear does not document whether a retry gets a new `webhookTimestamp`. If it does not, the retry fails the 60-second check and the poller picks the issue up.
- **Left to the poller:** removing a blocking label from an issue that is already ready, moving a ready issue into an accepted state or into your team, renaming a label to the ready label, and issues that W6 puts back in the queue.
- **Logs** contain the outcome, the issue identifier and GitHub's status code. They never contain secrets or issue text.
- **Rotating the Linear secret** takes effect at once. Update `LINEAR_WEBHOOK_SECRET` right after.

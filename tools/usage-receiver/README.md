# Host GFormBot reporting and feedback

This receiver accepts HTTPS POST requests at `/v1/usage`. It keeps one row per reporting installation and the highest confirmed-response total that installation has sent. It also accepts user-submitted text at `/v1/feedback`. Read both sets of records in the private D1 console.

1. Sign in to Cloudflare. From this directory, run `npx wrangler login` and `npx wrangler d1 create gformbot-usage`.
2. Copy `wrangler.jsonc` to `wrangler.local.jsonc` and replace the placeholder `database_id` with the new database ID. Git ignores the local config.
3. Run `npx wrangler d1 execute gformbot-usage --remote --file=schema.sql --config wrangler.local.jsonc`, then `npx wrangler deploy --config wrangler.local.jsonc`.
4. Set `ENDPOINT` in `gformbot/usage_reporting.py` to the deployed HTTPS URL ending in `/v1/usage`. Keep the value empty for builds that should stay disconnected.

For an existing receiver, reapply `schema.sql` before redeploying. It keeps existing rows and can run more than once. The Worker uses separate Wrangler rate limit bindings for usage and feedback. If either namespace ID is already in use in your account, assign an unused namespace in `wrangler.jsonc`.

Open **Cloudflare → D1 → gformbot-usage → Console** to view your totals.

~~~sql
SELECT * FROM usage_totals;
~~~

The figures measure reporting installations and self-reported responses. A wipe of local app data can register a new installation. Copying local app data to a second machine can share the same installation ID.

A single jump above 25,000 responses is saved and flagged. The displayed total keeps the previous count for that installation until review. Inspect pending rows with this private query.

~~~sql
SELECT installation_id, baseline_responses, confirmed_responses
FROM installation_usage_review JOIN installation_usage USING (installation_id);
~~~

To approve a row after reviewing it, delete that ID's row from `installation_usage_review`. The full count remains in `installation_usage` and becomes part of the displayed total.

Cloudflare applies an approximate limit per source address and edge location. The application only uses the address for this check and keeps it out of logs and D1. Use the totals for trends. The endpoint accepts reports without authenticating users.

## Read feedback

Open the same private D1 console and run this query.

~~~sql
SELECT created_at, message
FROM user_feedback
ORDER BY created_at DESC, request_id DESC
LIMIT 50;
~~~

The inbox stores the message, server timestamp, and a per-message request ID. The Worker accepts one new message per installation in a rolling hour. It keeps a hash of the installation ID and the latest acceptance in a separate cooldown table. An identical retry acknowledges the original message without adding a row or restarting the cooldown.

The CLI checks availability before opening the feedback prompt. `POST /v1/feedback/status` takes only the installation ID and returns `204` when feedback is available or `429` with the remaining seconds in `Retry-After`. This check leaves the cooldown unchanged. The send still enforces the limit when it stores the message.

Run `node --test worker.test.mjs` with Node.js 24 or newer to check the receiver against SQLite without deploying.

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { DatabaseSync } from "node:sqlite";
import test from "node:test";

import worker from "./worker.mjs";

const ADDRESS = "https://usage.example.test/v1/usage";
const FEEDBACK = "https://usage.example.test/v1/feedback";
const FEEDBACK_STATUS = FEEDBACK + "/status";
const ID = "12345678-1234-4abc-9def-123456789abc";
const OTHER_ID = "02345678-1234-4abc-9def-123456789abc";
const SCHEMA = readFileSync(new URL("./schema.sql", import.meta.url), "utf8");

function post(body, init, address = ADDRESS) {
  return new Request(address, {
    method: "POST",
    body,
    headers: { "Content-Type": "application/json" },
    ...init,
  });
}

function report(count, id = ID, source) {
  const request = post(JSON.stringify({ installation_id: id, confirmed_responses: count }));
  if (source) request.headers.set("CF-Connecting-IP", source);
  return request;
}

function feedback(message, id = ID, headers, installation = ID) {
  return post(JSON.stringify({ request_id: id, message, installation_id: installation }), { headers: {
    "Content-Type": "application/json", ...headers,
  } }, FEEDBACK);
}

function checkFeedback(installation = ID, source) {
  const request = post(JSON.stringify({ installation_id: installation }), undefined, FEEDBACK_STATUS);
  if (source) request.headers.set("CF-Connecting-IP", source);
  return request;
}

function database(t) {
  const sqlite = new DatabaseSync(":memory:");
  t.after(() => sqlite.close());
  sqlite.exec(SCHEMA);
  const env = {
    USAGE_INGRESS_LIMIT: { limit: async () => ({ success: true }) },
    FEEDBACK_INGRESS_LIMIT: { limit: async () => ({ success: true }) },
    USAGE_DB: {
      prepare(sql) {
        return {
          bind(...args) {
            const statement = sqlite.prepare(sql);
            return {
              execute() {
                if (statement.columns().length) return { results: statement.all(...args), success: true };
                statement.run(...args);
                return { results: [], success: true };
              },
              async run() {
                statement.run(...args);
                return { success: true };
              },
              async first(column) {
                return statement.get(...args)?.[column] ?? null;
              },
            };
          },
        };
      },
      async batch(statements) {
        sqlite.exec("BEGIN");
        try {
          const results = statements.map((statement) => statement.execute());
          sqlite.exec("COMMIT");
          return results;
        } catch (error) {
          sqlite.exec("ROLLBACK");
          throw error;
        }
      },
    },
  };
  return [sqlite, env];
}

async function rejects(request, expected) {
  const response = await worker.fetch(request, {
    USAGE_INGRESS_LIMIT: {
      limit() {
        assert.fail("Invalid traffic touched the rate limiter");
      },
    },
    FEEDBACK_INGRESS_LIMIT: {
      limit() {
        assert.fail("Invalid feedback touched the rate limiter");
      },
    },
    USAGE_DB: {
      prepare() {
        assert.fail("Invalid traffic touched the database");
      },
    },
  });
  assert.equal(response.status, expected);
  assert.equal(await response.text(), "");
}

test("stores each installation once and only raises its running total", async (t) => {
  const [sqlite, env] = database(t);
  for (const request of [report(0), report(18), report(18), report(3), report(2, OTHER_ID)]) {
    const response = await worker.fetch(request, env);
    assert.equal(response.status, 204);
    assert.equal(response.headers.get("Cache-Control"), "no-store");
    assert.equal(await response.text(), "");
  }
  const totals = sqlite.prepare(
    "SELECT count(*) AS installations, sum(confirmed_responses) AS responses FROM installation_usage",
  ).get();
  assert.deepEqual({ ...totals }, { installations: 2, responses: 20 });
});

test("rejects public reads and unrelated paths", async () => {
  await rejects(new Request(ADDRESS), 405);
  await rejects(new Request(`${ADDRESS}?x=1`), 404);
  await rejects(new Request(new URL("/stats", ADDRESS)), 404);
  await rejects(post("{}", { headers: { "Content-Type": "text/plain" } }), 415);
});

test("rejects invalid JSON, encoding, fields and counters", async () => {
  for (const request of [
    post("{"),
    post(Uint8Array.of(0xff)),
    post("null"),
    post("[]"),
    post("{}"),
    report(-1),
    report(1.5),
    report(2 ** 53),
    report("4"),
    report(4, ID.toUpperCase()),
    report(4, ID.replace("-4abc-", "-5abc-")),
    post(JSON.stringify({ installation_id: ID, confirmed_responses: 4, version: "4.7" })),
  ]) {
    await rejects(request, 400);
  }
});

test("rejects oversized bodies with or without a declared length", async () => {
  await rejects(post("{}", { headers: { "Content-Type": "application/json", "Content-Length": "161" } }), 413);
  await rejects(post(" ".repeat(161)), 413);
  let pulled = 0;
  let cancelled = false;
  const body = new ReadableStream({
    pull(controller) {
      pulled += 1;
      controller.enqueue(new Uint8Array(80));
    },
    cancel() {
      cancelled = true;
    },
  });
  await rejects(post(body, { duplex: "half" }), 413);
  assert.ok(pulled < 5);
  assert.equal(cancelled, true);
});

test("returns a retryable status for database failures", async () => {
  const result = await worker.fetch(report(9), {
    USAGE_INGRESS_LIMIT: { limit: async () => ({ success: true }) },
    USAGE_DB: {
      prepare() {
        throw Error("private database failure details");
      },
    },
  });
  assert.equal(result.status, 503);
  assert.equal(await result.text(), "");
});


test("limits bursts from the same source even when installation IDs differ", async (t) => {
  const [sqlite, env] = database(t);
  const keys = [];
  env.USAGE_INGRESS_LIMIT.limit = async ({ key }) => {
    keys.push(key);
    return { success: keys.length < 2 };
  };
  const source = "192.0.2.1";

  assert.equal((await worker.fetch(report(5, ID, source), env)).status, 204);
  const blocked = await worker.fetch(report(8, OTHER_ID, source), env);
  assert.equal(blocked.status, 429);
  assert.equal(blocked.headers.get("Retry-After"), "60");
  assert.equal(await blocked.text(), "");
  assert.deepEqual(keys, [`source:${source}`, `source:${source}`]);
  const rows = sqlite.prepare("SELECT * FROM installation_usage").all();
  assert.deepEqual(rows.map((row) => ({ ...row })), [{ installation_id: ID, confirmed_responses: 5 }]);
});

test("falls back to the installation ID when an edge source is unavailable", async (t) => {
  const [, env] = database(t);
  env.USAGE_INGRESS_LIMIT.limit = async ({ key }) => {
    assert.equal(key, `installation:${ID}`);
    return { success: true };
  };
  assert.equal((await worker.fetch(report(0), env)).status, 204);
});

test("a rate limiter failure does not bypass protection or expose details", async () => {
  const response = await worker.fetch(report(0), {
    USAGE_INGRESS_LIMIT: { limit: async () => { throw Error("private"); } },
    USAGE_DB: { prepare() { assert.fail("Rate limiter failure touched the database"); } },
  });
  assert.equal(response.status, 503);
  assert.equal(await response.text(), "");
});

test("large jumps can be reviewed without losing queued or stale reports", async (t) => {
  const [sqlite, env] = database(t);
  for (const request of [report(25_000), report(60_000), report(60_010), report(65_000, OTHER_ID), report(30_000)]) {
    assert.equal((await worker.fetch(request, env)).status, 204);
  }
  const readTotals = () => ({ ...sqlite.prepare("SELECT * FROM usage_totals").get() });
  assert.deepEqual(readTotals(), {
    reporting_installations: 2, confirmed_responses: 25_000, installations_to_review: 2,
  });
  sqlite.prepare("DELETE FROM installation_usage_review WHERE installation_id = ?").run(ID);
  assert.equal((await worker.fetch(report(60_011), env)).status, 204);
  assert.deepEqual(readTotals(), {
    reporting_installations: 2, confirmed_responses: 60_011, installations_to_review: 1,
  });
});

test("migration preserves rows from the deployed schema and can be applied again", (t) => {
  const before = new DatabaseSync(":memory:");
  t.after(() => before.close());
  before.exec(SCHEMA.slice(0, SCHEMA.indexOf("CREATE TABLE IF NOT EXISTS feedback_cooldowns")));
  before.prepare("INSERT INTO installation_usage VALUES (?, ?)").run(ID, 21);
  before.prepare("INSERT INTO user_feedback (request_id, message) VALUES (?, ?)").run(ID, "Existing feedback");
  before.exec(SCHEMA);
  before.exec(SCHEMA);
  assert.deepEqual({ ...before.prepare("SELECT * FROM usage_totals").get() }, {
    reporting_installations: 1, confirmed_responses: 21, installations_to_review: 0,
  });
  assert.equal(before.prepare("SELECT message FROM user_feedback").get().message, "Existing feedback");
  assert.equal(before.prepare("SELECT count(*) AS count FROM feedback_cooldowns").get().count, 0);
});


test("feedback stores only the volunteered text, request ID and timestamp", async (t) => {
  const [sqlite, env] = database(t);
  assert.equal((await worker.fetch(report(7), env)).status, 204);
  const response = await worker.fetch(feedback("  Great tool! 😀\nOne suggestion.  ", ID), env);
  assert.equal(response.status, 204);
  assert.equal(response.headers.get("Cache-Control"), "no-store");
  assert.equal(await response.text(), "");
  const stored = sqlite.prepare("SELECT * FROM user_feedback").get();
  assert.deepEqual(Object.keys(stored).sort(), ["created_at", "message", "request_id"]);
  assert.equal(stored.request_id, ID);
  assert.equal(stored.message, "Great tool! 😀\nOne suggestion.");
  assert.ok(Number.isFinite(Date.parse(stored.created_at)));
  const cooldown = sqlite.prepare("SELECT * FROM feedback_cooldowns").get();
  assert.match(cooldown.sender_key, /^[0-9a-f]{64}$/);
  assert.equal(cooldown.request_id, ID);
  assert.equal(sqlite.prepare("SELECT confirmed_responses FROM usage_totals").get().confirmed_responses, 7);
});

test("identical feedback retries are acknowledged and conflicting retries preserve the first message", async (t) => {
  const [sqlite, env] = database(t);
  assert.equal((await worker.fetch(feedback("Original feedback"), env)).status, 204);
  const select = sqlite.prepare("SELECT * FROM user_feedback");
  const first = select.get();
  sqlite.exec("UPDATE feedback_cooldowns SET accepted_at = unixepoch() - 1800");
  const gate = sqlite.prepare("SELECT * FROM feedback_cooldowns").get();
  assert.equal((await worker.fetch(feedback("  Original feedback  "), env)).status, 204);
  assert.equal((await worker.fetch(feedback("Different text"), env)).status, 409);
  assert.deepEqual(select.all(), [first]);
  assert.deepEqual(sqlite.prepare("SELECT * FROM feedback_cooldowns").get(), gate);
  const blocked = await worker.fetch(feedback("Another message", OTHER_ID), env);
  assert.equal(blocked.status, 429);
  assert.ok(Number(blocked.headers.get("Retry-After")) > 0 && Number(blocked.headers.get("Retry-After")) <= 1800);
  sqlite.exec("UPDATE feedback_cooldowns SET accepted_at = unixepoch() - 3600");
  assert.equal((await worker.fetch(feedback("Another message", OTHER_ID), env)).status, 204);
  assert.equal(select.all().length, 2);
});

test("simultaneous messages share a cooldown, while another installation has its own", async (t) => {
  const [sqlite, env] = database(t);
  const responses = await Promise.all([
    worker.fetch(feedback("First", ID), env),
    worker.fetch(feedback("Second", OTHER_ID), env),
  ]);
  assert.deepEqual(responses.map((response) => response.status).sort(), [204, 429]);
  const anotherRequest = "32345678-1234-4abc-9def-123456789abc";
  assert.equal((await worker.fetch(feedback("Separate user", anotherRequest, undefined, OTHER_ID), env)).status, 204);
  assert.equal(sqlite.prepare("SELECT count(*) AS count FROM user_feedback").get().count, 2);
});

test("feedback status reports the remaining time without reserving or extending a slot", async (t) => {
  const [sqlite, env] = database(t);
  const changes = sqlite.prepare("SELECT total_changes() AS count");
  const beforeFirstCheck = changes.get().count;
  assert.equal((await worker.fetch(checkFeedback(), env)).status, 204);
  assert.equal(changes.get().count, beforeFirstCheck);
  assert.equal((await worker.fetch(feedback("First"), env)).status, 204);

  sqlite.exec("UPDATE feedback_cooldowns SET accepted_at = unixepoch() - 1800");
  const beforeCooldownCheck = changes.get().count;
  const response = await worker.fetch(checkFeedback(), env);
  assert.equal(response.status, 429);
  assert.match(response.headers.get("Retry-After"), /^\d+$/);
  assert.ok(+response.headers.get("Retry-After") > 0 && +response.headers.get("Retry-After") <= 1800);
  assert.equal(response.headers.get("Cache-Control"), "no-store");
  assert.equal(await response.text(), "");
  assert.equal((await worker.fetch(checkFeedback(OTHER_ID), env)).status, 204);
  assert.equal(changes.get().count, beforeCooldownCheck);

  sqlite.exec("UPDATE feedback_cooldowns SET accepted_at = unixepoch() - 3600");
  assert.equal((await worker.fetch(checkFeedback(), env)).status, 204);
});

test("feedback status accepts only an installation ID", async () => {
  await rejects(new Request(FEEDBACK_STATUS), 405);
  await rejects(new Request(FEEDBACK_STATUS + "?test"), 404);
  await rejects(checkFeedback("bad-id"), 400);
  await rejects(post(JSON.stringify({ installation_id: ID, message: "private" }), undefined, FEEDBACK_STATUS), 400);
});

test("feedback status checks use a separate ingress bucket from sends", async (t) => {
  const [, env] = database(t);
  const keys = [];
  env.FEEDBACK_INGRESS_LIMIT.limit = async ({ key }) => {
    keys.push(key);
    return { success: !key.startsWith("status:") };
  };
  const source = "192.0.2.1";
  const response = await worker.fetch(checkFeedback(ID, source), env);
  assert.equal(response.status, 429);
  assert.equal(response.headers.get("Retry-After"), "60");
  assert.equal((await worker.fetch(feedback("First", ID, { "CF-Connecting-IP": source }), env)).status, 204);
  assert.deepEqual(keys, [`status:source:${source}`, `source:${source}`]);
});

test("a failed inbox write rolls back the cooldown", async (t) => {
  const [sqlite, env] = database(t);
  sqlite.exec("CREATE TRIGGER blocked_feedback BEFORE INSERT ON user_feedback BEGIN SELECT RAISE(ABORT, 'blocked'); END");
  assert.equal((await worker.fetch(feedback("Try again"), env)).status, 503);
  assert.equal(sqlite.prepare("SELECT count(*) AS count FROM feedback_cooldowns").get().count, 0);
  sqlite.exec("DROP TRIGGER blocked_feedback");
  assert.equal((await worker.fetch(feedback("Try again"), env)).status, 204);
});

test("feedback remains write-only and rejects invalid payloads", async () => {
  await rejects(new Request(FEEDBACK), 405);
  await rejects(new Request(FEEDBACK + "?anything"), 404);
  for (const request of [
    feedback(" \n\t "),
    feedback("A".repeat(2001)),
    feedback("Invisible\u001bcontrol"),
    feedback("\ud800"),
    feedback(1),
    feedback("Valid text", ID.toUpperCase()),
    feedback("Valid text", ID, undefined, "bad-id"),
    post(JSON.stringify({ request_id: ID, message: "Valid text" }), undefined, FEEDBACK),
  ]) {
    await rejects(request, 400);
  }
});

test("feedback accepts 2,000 escaped astral characters and enforces a separate byte limit", async (t) => {
  const [sqlite, env] = database(t);
  const escaped = "\\ud83d\\ude00".repeat(2000);
  const body = '{"request_id":"' + ID + '","installation_id":"' + ID + '","message":"' + escaped + '"}';
  assert.ok(Buffer.byteLength(body) > 24_000);
  assert.equal((await worker.fetch(post(body, undefined, FEEDBACK), env)).status, 204);
  assert.equal(sqlite.prepare("SELECT length(message) AS size FROM user_feedback").get().size, 2000);
  await rejects(post(" ".repeat(24_577), undefined, FEEDBACK), 413);
});

test("feedback rate limiting is independent from usage reporting", async (t) => {
  const [sqlite, env] = database(t);
  const keys = [];
  env.FEEDBACK_INGRESS_LIMIT.limit = async ({ key }) => {
    keys.push(key);
    return { success: false };
  };
  const response = await worker.fetch(feedback("Hello", ID, { "CF-Connecting-IP": "192.0.2.1" }), env);
  assert.equal(response.status, 429);
  assert.equal(response.headers.get("Retry-After"), "60");
  assert.equal(await response.text(), "");
  assert.deepEqual(keys, ["source:192.0.2.1"]);
  assert.equal((await worker.fetch(report(0), env)).status, 204);
  assert.equal(sqlite.prepare("SELECT count(*) AS count FROM user_feedback").get().count, 0);
});

const USAGE_BODY_BYTES = 160;
// Leave room for 2,000 characters encoded as JSON surrogate pairs.
const FEEDBACK_BODY_BYTES = 24_576;
const FEEDBACK_LENGTH = 2_000;
const FEEDBACK_COOLDOWN = 3600;
const INVALID_FEEDBACK = /[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f-\u009f\uD800-\uDFFF]/u;
const UUID_V4 = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
const STORE = `
  INSERT INTO installation_usage (installation_id, confirmed_responses)
  VALUES (?, ?)
  ON CONFLICT (installation_id) DO UPDATE
    SET confirmed_responses = excluded.confirmed_responses
    WHERE excluded.confirmed_responses > installation_usage.confirmed_responses
`;

const CLAIM_FEEDBACK = `
  INSERT INTO feedback_cooldowns (sender_key, request_id, accepted_at)
  SELECT ?, ?, unixepoch()
  WHERE NOT EXISTS (SELECT 1 FROM user_feedback WHERE request_id = ?)
  ON CONFLICT (sender_key) DO UPDATE
    SET request_id = excluded.request_id, accepted_at = excluded.accepted_at
    WHERE excluded.accepted_at - feedback_cooldowns.accepted_at >= ${FEEDBACK_COOLDOWN}
`;

const STORE_FEEDBACK = `
  INSERT INTO user_feedback (request_id, message)
  SELECT ?, ?
  WHERE EXISTS (SELECT 1 FROM feedback_cooldowns WHERE sender_key = ? AND request_id = ?)
  ON CONFLICT (request_id) DO NOTHING
`;

const FEEDBACK_WAIT = `
  SELECT accepted_at + ${FEEDBACK_COOLDOWN} - unixepoch() AS wait_seconds
  FROM feedback_cooldowns WHERE sender_key = ?
`;

const FEEDBACK_RECEIPT = `
  SELECT
    (SELECT message = ? FROM user_feedback WHERE request_id = ?) AS matched,
    (${FEEDBACK_WAIT}) AS wait_seconds
`;

async function readReport(body, maxBytes) {
  const reader = body.getReader();
  const bytes = new Uint8Array(maxBytes);
  let length = 0;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      if (length + value.byteLength > maxBytes) {
        await reader.cancel();
        return { status: 413 };
      }
      bytes.set(value, length);
      length += value.byteLength;
    }
    const report = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes.subarray(0, length)));
    return { report };
  } catch {
    return { status: 400 };
  } finally {
    reader.releaseLock();
  }
}

function hasInstallationId(report, fields) {
  return (
    report !== null &&
    typeof report === "object" &&
    !Array.isArray(report) &&
    Object.keys(report).length === fields &&
    typeof report.installation_id === "string" &&
    report.installation_id.length === 36 &&
    UUID_V4.test(report.installation_id)
  );
}

function isReport(report) {
  return (
    hasInstallationId(report, 2) &&
    Number.isSafeInteger(report.confirmed_responses) &&
    report.confirmed_responses >= 0
  );
}

function feedbackMessage(report) {
  if (
    !hasInstallationId(report, 3) ||
    typeof report.request_id !== "string" ||
    report.request_id.length !== 36 ||
    !UUID_V4.test(report.request_id) ||
    typeof report.message !== "string"
  ) return "";
  const message = report.message.trim();
  if (INVALID_FEEDBACK.test(message)) return "";
  let length = 0;
  for (const _ of message) {
    if (++length > FEEDBACK_LENGTH) return "";
  }
  return message;
}

function empty(status, headers) {
  return new Response(null, { status, headers: { "Cache-Control": "no-store", ...headers } });
}

async function feedbackKey(installationId) {
  const hash = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(`feedback:${installationId}`));
  return Array.from(new Uint8Array(hash), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

async function checkFeedback(db, installationId) {
  const sender = await feedbackKey(installationId);
  const wait = await db.prepare(FEEDBACK_WAIT).bind(sender).first("wait_seconds");
  return wait > 0 ? empty(429, { "Retry-After": String(wait) }) : empty(204);
}

async function storeFeedback(db, { installation_id, request_id }, message) {
  const sender = await feedbackKey(installation_id);
  // Commit the cooldown and the message together, including competing requests.
  const [, , receipt] = await db.batch([
    db.prepare(CLAIM_FEEDBACK).bind(sender, request_id, request_id),
    db.prepare(STORE_FEEDBACK).bind(request_id, message, sender, request_id),
    db.prepare(FEEDBACK_RECEIPT).bind(message, request_id, sender),
  ]);
  const { matched, wait_seconds } = receipt.results[0];
  if (matched !== null) return empty(matched ? 204 : 409);
  return empty(429, { "Retry-After": String(Math.max(1, wait_seconds)) });
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const sendsFeedback = url.pathname === "/v1/feedback";
    const checksFeedback = url.pathname === "/v1/feedback/status";
    const feedback = sendsFeedback || checksFeedback;
    if ((!feedback && url.pathname !== "/v1/usage") || url.search) return empty(404);
    if (request.method !== "POST") return empty(405, { Allow: "POST" });
    const contentType = request.headers.get("Content-Type")?.split(";", 1)[0].trim().toLowerCase();
    if (contentType !== "application/json") return empty(415);
    const maxBytes = sendsFeedback ? FEEDBACK_BODY_BYTES : USAGE_BODY_BYTES;
    if (Number(request.headers.get("Content-Length")) > maxBytes) return empty(413);
    if (!request.body) return empty(400);
    const { report, status } = await readReport(request.body, maxBytes);
    if (status) return empty(status);
    const message = sendsFeedback ? feedbackMessage(report) : "";
    if (sendsFeedback ? !message : checksFeedback ? !hasInstallationId(report, 1) : !isReport(report)) {
      return empty(400);
    }
    try {
      const source = request.headers.get("CF-Connecting-IP");
      const limiter = feedback ? env.FEEDBACK_INGRESS_LIMIT : env.USAGE_INGRESS_LIMIT;
      const fallback = feedback ? "source:unknown" : `installation:${report.installation_id}`;
      const bucket = source ? `source:${source}` : fallback;
      const { success } = await limiter.limit({ key: checksFeedback ? `status:${bucket}` : bucket });
      if (!success) return empty(429, { "Retry-After": "60" });
      if (checksFeedback) return await checkFeedback(env.USAGE_DB, report.installation_id);
      if (sendsFeedback) return await storeFeedback(env.USAGE_DB, report, message);
      const result = await env.USAGE_DB.prepare(STORE)
        .bind(report.installation_id, report.confirmed_responses)
        .run();
      return empty(result.success ? 204 : 503);
    } catch {
      return empty(503);
    }
  },
};

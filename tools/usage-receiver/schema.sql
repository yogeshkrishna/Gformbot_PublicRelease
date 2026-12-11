CREATE TABLE IF NOT EXISTS installation_usage (
    installation_id TEXT PRIMARY KEY NOT NULL,
    confirmed_responses INTEGER NOT NULL CHECK (confirmed_responses >= 0)
) STRICT;

CREATE TABLE IF NOT EXISTS installation_usage_review (
    installation_id TEXT PRIMARY KEY NOT NULL REFERENCES installation_usage(installation_id) ON DELETE CASCADE,
    baseline_responses INTEGER NOT NULL CHECK (baseline_responses >= 0)
) STRICT;

-- A single jump exceeding fifty full 500-response batches warrants a look.
-- Keep the original baseline until the owner reviews the installation.
CREATE TRIGGER IF NOT EXISTS review_first_usage
AFTER INSERT ON installation_usage
WHEN NEW.confirmed_responses > 25000
BEGIN
    INSERT OR IGNORE INTO installation_usage_review VALUES (NEW.installation_id, 0);
END;

CREATE TRIGGER IF NOT EXISTS review_usage_increase
AFTER UPDATE OF confirmed_responses ON installation_usage
WHEN NEW.confirmed_responses - OLD.confirmed_responses > 25000
BEGIN
    INSERT OR IGNORE INTO installation_usage_review VALUES (NEW.installation_id, OLD.confirmed_responses);
END;

CREATE VIEW IF NOT EXISTS usage_totals AS
SELECT COUNT(*) AS reporting_installations,
       COALESCE(SUM(COALESCE(review.baseline_responses, usage.confirmed_responses)), 0) AS confirmed_responses,
       COUNT(review.installation_id) AS installations_to_review
FROM installation_usage AS usage
LEFT JOIN installation_usage_review AS review USING (installation_id);

CREATE TABLE IF NOT EXISTS user_feedback (
    request_id TEXT PRIMARY KEY NOT NULL,
    message TEXT NOT NULL CHECK (length(message) BETWEEN 1 AND 2000),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
) STRICT;

CREATE TABLE IF NOT EXISTS feedback_cooldowns (
    sender_key TEXT PRIMARY KEY NOT NULL,
    request_id TEXT NOT NULL,
    accepted_at INTEGER NOT NULL
) STRICT;

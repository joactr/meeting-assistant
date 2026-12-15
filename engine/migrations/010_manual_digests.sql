-- Only scheduled runs own a weekly boundary. Manual reports can share their exact timestamp.
DROP INDEX scheduled_digest_boundary;
CREATE UNIQUE INDEX scheduled_digest_boundary ON digest_runs(schedule_id, period_end)
WHERE preview = 0 AND COALESCE(json_extract(extensions_json, '$.manual'), 0) = 0;
PRAGMA user_version=10;

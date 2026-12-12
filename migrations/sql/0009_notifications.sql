-- Email notifications (outbox). A row is written in the same transaction as the event it reports
-- (an approval requested, a budget threshold crossed), so nothing is announced that did not happen
-- and nothing that happened is lost. A sender in the gateway worker delivers them.
--
-- Payloads carry identifiers and short, platform-written facts only (workflow title, tool name,
-- amounts): never agent-written text, prompts or secrets.
CREATE TABLE notifications (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id         uuid NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
    kind           text NOT NULL CHECK (kind IN ('approval_requested', 'budget_warning', 'budget_exhausted')),
    workflow_id    uuid,
    dedupe_key     text NOT NULL CHECK (length(dedupe_key) <= 200),
    payload        jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (pg_column_size(payload) <= 8192),
    created_at     timestamptz NOT NULL DEFAULT now(),
    claimed_until  timestamptz,
    attempts       integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    sent_at        timestamptz,
    failed_at      timestamptz,
    last_error     text CHECK (last_error IS NULL OR length(last_error) <= 500),
    UNIQUE (org_id, kind, dedupe_key),
    FOREIGN KEY (org_id, workflow_id) REFERENCES workflows (org_id, id) ON DELETE CASCADE
);
CREATE INDEX notifications_pending_idx ON notifications (created_at)
    WHERE sent_at IS NULL AND failed_at IS NULL;

ALTER TABLE notifications ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON notifications TO aieos_app
    USING (org_id = app_current_org()) WITH CHECK (org_id = app_current_org());
GRANT SELECT, INSERT ON notifications TO aieos_app;

-- The sender works across tenants, so it goes through these two functions and nothing else.
-- Claim: lease up to p_limit pending notifications for 5 minutes (skipping rows another sender holds)
-- and return each with its recipients: active members with an email whose role should hear about it.
CREATE FUNCTION app_claim_notifications(p_limit integer)
    RETURNS TABLE (id uuid, org_id uuid, org_name text, kind text, workflow_id uuid, payload jsonb,
                   attempts integer, recipients text[])
    LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    WITH claimed AS (
        UPDATE notifications n
        SET claimed_until = now() + interval '5 minutes', attempts = n.attempts + 1
        WHERE n.id IN (
            SELECT p.id FROM notifications p
            WHERE p.sent_at IS NULL AND p.failed_at IS NULL
              AND (p.claimed_until IS NULL OR p.claimed_until < now())
            ORDER BY p.created_at
            LIMIT least(greatest(p_limit, 1), 100)
            FOR UPDATE SKIP LOCKED
        )
        RETURNING n.*
    )
    SELECT c.id, c.org_id, o.name, c.kind, c.workflow_id, c.payload, c.attempts,
           coalesce((
               SELECT array_agg(DISTINCT u.email ORDER BY u.email)
               FROM memberships m JOIN users u ON u.id = m.user_id
               WHERE m.org_id = c.org_id AND u.status = 'active'
                 AND m.role = ANY (CASE c.kind
                                     WHEN 'approval_requested' THEN ARRAY['owner', 'approver']
                                     ELSE ARRAY['owner', 'admin'] END)
           ), ARRAY[]::text[])
    FROM claimed c JOIN organizations o ON o.id = c.org_id
    WHERE o.status = 'active'
$$;

-- Finish: sent (p_error NULL), or failed for now (retried after the lease) until p_final.
CREATE FUNCTION app_finish_notification(p_id uuid, p_error text, p_final boolean)
    RETURNS void
    LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    UPDATE notifications
    SET sent_at = CASE WHEN p_error IS NULL THEN now() END,
        failed_at = CASE WHEN p_error IS NOT NULL AND p_final THEN now() END,
        last_error = left(p_error, 500),
        claimed_until = CASE WHEN p_error IS NULL OR p_final THEN NULL
                             ELSE now() + make_interval(mins => least(60, 2 ^ attempts)::int) END
    WHERE id = p_id AND sent_at IS NULL AND failed_at IS NULL
$$;

REVOKE ALL ON FUNCTION app_claim_notifications(integer) FROM PUBLIC;
REVOKE ALL ON FUNCTION app_finish_notification(uuid, text, boolean) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app_claim_notifications(integer) TO aieos_app;
GRANT EXECUTE ON FUNCTION app_finish_notification(uuid, text, boolean) TO aieos_app;

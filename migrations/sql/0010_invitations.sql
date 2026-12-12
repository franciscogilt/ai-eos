-- Member management from the dashboard.
--
-- Invitations: an admin invites an email address with a role. With Amazon Cognito the API creates the
-- user directly and no invitation is stored; with another identity provider the invitation waits until
-- someone signs in whose token carries that email as verified, and becomes a membership then.
CREATE TABLE invitations (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id       uuid NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
    email        text NOT NULL CHECK (email = lower(email) AND length(email) <= 320 AND email LIKE '%_@_%'),
    role         text NOT NULL CHECK (role IN ('owner', 'admin', 'approver', 'member', 'viewer')),
    invited_by   uuid REFERENCES users (id) ON DELETE SET NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    expires_at   timestamptz NOT NULL DEFAULT now() + interval '14 days',
    accepted_at  timestamptz,
    revoked_at   timestamptz
);
CREATE UNIQUE INDEX invitations_one_open_per_email
    ON invitations (org_id, email) WHERE accepted_at IS NULL AND revoked_at IS NULL;
CREATE INDEX invitations_open_by_email ON invitations (email) WHERE accepted_at IS NULL AND revoked_at IS NULL;

ALTER TABLE invitations ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON invitations TO aieos_app
    USING (org_id = app_current_org()) WITH CHECK (org_id = app_current_org());
GRANT SELECT, INSERT, UPDATE ON invitations TO aieos_app;

-- At sign-in, before any organization is chosen: turn the open, unexpired invitations for this
-- verified email into memberships (an existing membership keeps its role). Crosses tenants, so it
-- is a narrow SECURITY DEFINER function; the API calls it only with a verified email claim.
CREATE FUNCTION app_accept_invitations(p_user_id uuid, p_email text)
    RETURNS integer
    LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    accepted integer := 0;
    inv record;
BEGIN
    FOR inv IN
        SELECT i.id, i.org_id, i.role FROM invitations i JOIN organizations o ON o.id = i.org_id
        WHERE i.email = lower(p_email) AND i.accepted_at IS NULL AND i.revoked_at IS NULL
          AND i.expires_at > now() AND o.status = 'active'
        FOR UPDATE OF i
    LOOP
        INSERT INTO memberships (org_id, user_id, role) VALUES (inv.org_id, p_user_id, inv.role)
        ON CONFLICT (org_id, user_id) DO NOTHING;
        UPDATE invitations SET accepted_at = now() WHERE id = inv.id;
        INSERT INTO audit_events (org_id, actor_type, actor_id, action, target_type, target_id, payload)
        VALUES (inv.org_id, 'user', p_user_id::text, 'member.invitation_accepted', 'invitation', inv.id::text,
                jsonb_build_object('role', inv.role));
        accepted := accepted + 1;
    END LOOP;
    RETURN accepted;
END;
$$;

REVOKE ALL ON FUNCTION app_accept_invitations(uuid, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app_accept_invitations(uuid, text) TO aieos_app;

-- Notifications: never to the placeholder address given to users whose token carried no email.
CREATE OR REPLACE FUNCTION app_claim_notifications(p_limit integer)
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
                 AND u.email NOT LIKE '%@users.invalid'
                 AND m.role = ANY (CASE c.kind
                                     WHEN 'approval_requested' THEN ARRAY['owner', 'approver']
                                     ELSE ARRAY['owner', 'admin'] END)
           ), ARRAY[]::text[])
    FROM claimed c JOIN organizations o ON o.id = c.org_id
    WHERE o.status = 'active'
$$;

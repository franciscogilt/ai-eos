"""Member management API (migration 0010) against real PostgreSQL: roles, owner rules, invitations
accepted at sign-in only for verified emails, and the Cognito path that adds users directly."""

from __future__ import annotations

import io
import uuid
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient

from aieos.api.app import create_app
from aieos.cli import admin
from aieos.core.settings import Settings
from tests.integration.conftest import seed_workflow

ISS, AUD = "https://issuer.test", "aieos-api"


class FakeDirectory:
    def __init__(self) -> None:
        self.users: dict[str, str] = {}

    async def ensure_user(self, email: str) -> str:
        return self.users.setdefault(email, f"cognito-{uuid.uuid4()}")


def make_env(provisioned_db, keys, jwks, **settings_over: Any):
    settings = Settings(
        environment="test",
        database_url=provisioned_db.app_async_url,
        oidc_issuer=ISS,
        oidc_audience=AUD,
        oidc_jwks_path=jwks,
        _env_file=None,
        **settings_over,
    )
    return create_app(settings, log_stream=io.StringIO(), orchestrator=None)


@pytest.fixture(scope="module")
def env(provisioned_db, published_agents, tmp_path_factory):
    keys = tmp_path_factory.mktemp("mem-keys")
    jwks = admin.dev_keys(keys)
    owner = provisioned_db.owner_conninfo
    org = admin.create_org(owner, slug="mem", name="Mem", owner_sub="m-owner", owner_email="owner@m.test")
    for role in ("admin", "approver", "member", "viewer"):
        admin.add_member(owner, org_slug="mem", sub=f"m-{role}", email=f"{role}@m.test", role=role)
    other = admin.create_org(owner, slug="mem2", name="Other", owner_sub="m2-owner", owner_email="o@m2.test")
    app = make_env(provisioned_db, keys, jwks)

    def auth(sub: str, **claims: Any) -> dict[str, str]:
        token = admin.dev_token(keys, issuer=ISS, audience=AUD, sub=sub, extra_claims=claims or None)
        return {"Authorization": f"Bearer {token}"}

    with TestClient(app) as client:
        yield SimpleNamespace(client=client, org=org, other=other, auth=auth, keys=keys, jwks=jwks, owner=owner)


def url(env, path: str = "") -> str:
    return f"/v1/orgs/{env.org}{path}"


def members(env, sub="m-viewer") -> dict[str, Any]:
    r = env.client.get(url(env, "/members"), headers=env.auth(sub))
    assert r.status_code == 200, r.text
    return {m["email"]: m for m in r.json()["members"]} | {"_inv": r.json()["invitations"]}


def user_id(env, email: str) -> str:
    return members(env)[email]["user_id"]


def test_any_member_lists_members_and_placeholder_emails_are_hidden(env):
    env.client.get("/v1/me", headers=env.auth("m-noemail"))  # a sign-in without an email claim
    with psycopg.connect(env.owner) as c:
        uid = c.execute("SELECT id FROM users WHERE idp_subject = 'm-noemail'").fetchone()[0]
        c.execute("INSERT INTO memberships (org_id, user_id, role) VALUES (%s, %s, 'viewer')", (env.org, uid))
    got = members(env)
    assert got["owner@m.test"]["role"] == "owner" and got["viewer@m.test"]["role"] == "viewer"
    assert None in got  # the placeholder address is not shown
    assert env.client.get(url(env, "/members")).status_code == 401
    assert env.client.get(f"/v1/orgs/{env.other}/members", headers=env.auth("m-viewer")).status_code == 404


def test_invitation_becomes_a_membership_only_for_a_verified_email(env):
    r = env.client.post(
        url(env, "/members"), json={"email": "New@M.test", "role": "approver"}, headers=env.auth("m-admin")
    )
    assert r.status_code == 202 and r.json() == {"status": "invited"}
    assert [i["email"] for i in members(env)["_inv"]] == ["new@m.test"]
    dup = env.client.post(
        url(env, "/members"), json={"email": "new@m.test", "role": "member"}, headers=env.auth("m-admin")
    )
    assert dup.status_code == 409

    # Same email, but the identity provider does not vouch for it: no membership.
    env.client.get("/v1/me/orgs", headers=env.auth("intruder", email="new@m.test", email_verified=False))
    assert "new@m.test" not in members(env)
    # Verified: the invitation is accepted on the first request.
    resp = env.client.get("/v1/me/orgs", headers=env.auth("newcomer", email="new@m.test", email_verified=True))
    assert resp.status_code == 200, resp.text
    orgs = resp.json()
    assert [(o["slug"], o["role"]) for o in orgs] == [("mem", "approver")]
    assert members(env)["_inv"] == []


def test_expired_and_revoked_invitations_are_not_accepted(env):
    for email in ("late@m.test", "revoked@m.test"):
        assert (
            env.client.post(
                url(env, "/members"), json={"email": email, "role": "member"}, headers=env.auth("m-owner")
            ).status_code
            == 202
        )
    with psycopg.connect(env.owner) as c:
        c.execute("UPDATE invitations SET expires_at = now() - interval '1 minute' WHERE email = 'late@m.test'")
    inv = next(i for i in members(env)["_inv"] if i["email"] == "revoked@m.test")
    assert env.client.delete(url(env, f"/invitations/{inv['id']}"), headers=env.auth("m-admin")).status_code == 204
    for sub, email in (("late", "late@m.test"), ("rev", "revoked@m.test")):
        assert env.client.get("/v1/me/orgs", headers=env.auth(sub, email=email, email_verified=True)).json() == []


def test_who_may_manage_members(env):
    body = {"email": "x@m.test", "role": "member"}
    for sub in ("m-member", "m-viewer", "m-approver"):
        assert env.client.post(url(env, "/members"), json=body, headers=env.auth(sub)).status_code == 403
    # Admins manage members but not owners.
    r = env.client.post(
        url(env, "/members"), json={"email": "boss@m.test", "role": "owner"}, headers=env.auth("m-admin")
    )
    assert r.status_code == 403
    owner_id = user_id(env, "owner@m.test")
    assert (
        env.client.patch(
            url(env, f"/members/{owner_id}"), json={"role": "member"}, headers=env.auth("m-admin")
        ).status_code
        == 403
    )
    assert env.client.delete(url(env, f"/members/{owner_id}"), headers=env.auth("m-admin")).status_code == 403


def test_role_changes_and_removal(env):
    member_id = user_id(env, "member@m.test")
    r = env.client.patch(url(env, f"/members/{member_id}"), json={"role": "approver"}, headers=env.auth("m-admin"))
    assert r.status_code == 200 and members(env)["member@m.test"]["role"] == "approver"
    assert env.client.delete(url(env, f"/members/{member_id}"), headers=env.auth("m-admin")).status_code == 204
    assert "member@m.test" not in members(env)
    other_users_id = str(uuid.uuid4())
    assert env.client.delete(url(env, f"/members/{other_users_id}"), headers=env.auth("m-admin")).status_code == 404
    actions = [
        a
        for (a,) in psycopg.connect(env.owner).execute(
            "SELECT action FROM audit_events WHERE org_id = %s AND action LIKE 'member.%%' ORDER BY chain_seq",
            (env.org,),
        )
    ]
    assert {"member.invited", "member.invitation_accepted", "member.role_changed", "member.removed"} <= set(actions)


def test_the_last_owner_stays(env):
    owner_id = user_id(env, "owner@m.test")
    assert (
        env.client.patch(
            url(env, f"/members/{owner_id}"), json={"role": "admin"}, headers=env.auth("m-owner")
        ).status_code
        == 409
    )
    assert env.client.delete(url(env, f"/members/{owner_id}"), headers=env.auth("m-owner")).status_code == 409
    # With a second owner, the first may step down.
    admin_id = user_id(env, "admin@m.test")
    assert (
        env.client.patch(
            url(env, f"/members/{admin_id}"), json={"role": "owner"}, headers=env.auth("m-owner")
        ).status_code
        == 200
    )
    assert (
        env.client.patch(
            url(env, f"/members/{owner_id}"), json={"role": "admin"}, headers=env.auth("m-owner")
        ).status_code
        == 200
    )
    assert members(env)["owner@m.test"]["role"] == "admin"


def test_with_cognito_the_user_is_created_and_added_directly(env, provisioned_db):
    app = make_env(provisioned_db, env.keys, env.jwks, cognito_user_pool_id="us-east-1_TEST")
    directory = FakeDirectory()
    with TestClient(app) as client:
        app.state.directory = directory
        r = client.post(
            url(env, "/members"),
            json={"email": "cog@m.test", "role": "viewer"},
            headers=env.auth("admin-sub-not-member"),
        )
        assert r.status_code == 404  # not a member of this org
        r = client.post(
            url(env, "/members"), json={"email": "Cog@M.test", "role": "viewer"}, headers=env.auth("m-viewer")
        )
        assert r.status_code == 403
        # admin@m.test was promoted to owner above; any manager will do here.
        r = client.post(
            url(env, "/members"), json={"email": "Cog@M.test", "role": "viewer"}, headers=env.auth("m-admin")
        )
        assert r.status_code == 201 and r.json() == {"status": "added"}
        again = client.post(
            url(env, "/members"), json={"email": "cog@m.test", "role": "viewer"}, headers=env.auth("m-admin")
        )
        assert again.status_code == 409
    sub = directory.users["cog@m.test"]
    assert members(env)["cog@m.test"]["role"] == "viewer"
    orgs = env.client.get("/v1/me/orgs", headers=env.auth(sub)).json()  # Cognito tokens carry no email
    assert [o["slug"] for o in orgs] == ["mem"]


def test_notifications_skip_placeholder_addresses(env):
    with psycopg.connect(env.owner) as c:
        uid = c.execute("SELECT id FROM users WHERE idp_subject = 'm-noemail'").fetchone()[0]
        c.execute("UPDATE memberships SET role = 'owner' WHERE user_id = %s", (uid,))
        wf = seed_workflow(env.owner, env.org)["workflow"]
        c.execute("DELETE FROM notifications")
        c.execute(
            "INSERT INTO notifications (org_id, kind, workflow_id, dedupe_key) VALUES (%s, 'budget_warning', %s, 'ph')",
            (env.org, wf),
        )
        ((recipients,),) = c.execute("SELECT recipients FROM app_claim_notifications(10)").fetchall()
    assert recipients and not [r for r in recipients if r.endswith("@users.invalid")]


def test_an_email_cannot_be_taken_over_at_sign_in(env):
    # Unverified claim: not stored at all.
    env.client.get("/v1/me", headers=env.auth("squatter", email="victim@m.test", email_verified=False))
    # A second identity with a verified address someone already holds: signs in, keeps a placeholder.
    first = env.client.get("/v1/me", headers=env.auth("real-1", email="dup@m.test", email_verified=True))
    second = env.client.get("/v1/me", headers=env.auth("real-2", email="dup@m.test", email_verified=True))
    assert first.status_code == second.status_code == 200
    assert first.json()["email"] == "dup@m.test"
    assert second.json()["email"].endswith("@users.invalid")
    with psycopg.connect(env.owner) as c:
        (email,) = c.execute("SELECT email FROM users WHERE idp_subject = 'squatter'").fetchone()
    assert email.endswith("@users.invalid")

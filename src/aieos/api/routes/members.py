"""Organization members: list, invite, change role, remove (from the dashboard).

Rules: admins and owners manage members, but only an owner may grant, change or remove the owner
role, and the last owner can neither be demoted nor removed. Every change is audited.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from fastapi import APIRouter, Request, Response, status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from aieos.api.deps import CurrentPrincipal, OrgContext, authorize_org, get_db
from aieos.api.rbac import Permission
from aieos.api.schemas import (
    InvitationOut,
    InviteResult,
    MemberInvite,
    MemberOut,
    MembersOut,
    MemberUpdate,
)
from aieos.core.errors import ConflictError, ForbiddenError, NotFoundError, ServiceUnavailableError
from aieos.core.ids import uuid7
from aieos.integrations.cognito import CognitoDirectory, DirectoryError
from aieos.persistence import repositories as repo

router = APIRouter(prefix="/v1/orgs/{org_id}", tags=["members"])

PLACEHOLDER_DOMAIN = "@users.invalid"


def _require_owner_for(ctx: OrgContext, *roles: str) -> None:
    if "owner" in roles and ctx.role != "owner":
        raise ForbiddenError("only an owner can grant, change or remove the owner role")


async def _member_role(conn: AsyncConnection, user_id: UUID) -> str:
    role = (
        await conn.execute(text("SELECT role FROM memberships WHERE user_id = :u"), {"u": user_id})
    ).scalar_one_or_none()
    if role is None:
        raise NotFoundError("member not found")
    return str(role)


async def _ensure_not_last_owner(conn: AsyncConnection, role: str) -> None:
    if role != "owner":
        return
    # Locks the owners' rows so two concurrent demotions cannot both pass.
    owners = (await conn.execute(text("SELECT user_id FROM memberships WHERE role = 'owner' FOR UPDATE"))).all()
    if len(owners) <= 1:
        raise ConflictError("an organization needs at least one owner")


async def _audit(
    conn: AsyncConnection,
    ctx: OrgContext,
    principal: CurrentPrincipal,
    action: str,
    target: str,
    payload: dict[str, Any],
) -> None:
    await repo.record_audit(
        conn,
        org_id=ctx.org.id,
        actor_type="user",
        actor_id=str(principal.user_id),
        action=action,
        target_type="member",
        target_id=target,
        payload=payload,
    )


@router.get("/members")
async def list_members(org_id: UUID, request: Request, principal: CurrentPrincipal) -> MembersOut:
    async with get_db(request).tenant(org_id) as conn:
        await authorize_org(conn, principal, Permission.ORG_READ)
        members = (
            await conn.execute(
                text(
                    """SELECT m.user_id, u.email, m.role, m.created_at FROM memberships m
                       JOIN users u ON u.id = m.user_id ORDER BY m.role = 'owner' DESC, lower(u.email)"""
                )
            )
        ).all()
        invitations = (
            await conn.execute(
                text(
                    """SELECT id, email, role, expires_at FROM invitations
                       WHERE accepted_at IS NULL AND revoked_at IS NULL AND expires_at > now()
                       ORDER BY created_at"""
                )
            )
        ).all()
    return MembersOut(
        members=[
            MemberOut(
                user_id=r.user_id,
                email=None if r.email.endswith(PLACEHOLDER_DOMAIN) else r.email,
                role=r.role,
                since=r.created_at,
            )
            for r in members
        ],
        invitations=[InvitationOut(id=r.id, email=r.email, role=r.role, expires_at=r.expires_at) for r in invitations],
    )


@router.post("/members", status_code=status.HTTP_201_CREATED)
async def invite_member(
    org_id: UUID, body: MemberInvite, request: Request, response: Response, principal: CurrentPrincipal
) -> InviteResult:
    email = body.email.strip().lower()
    db = get_db(request)
    async with db.tenant(org_id) as conn:
        ctx = await authorize_org(conn, principal, Permission.MEMBER_MANAGE)
        _require_owner_for(ctx, body.role)
        already = (
            await conn.execute(
                text("SELECT 1 FROM memberships m JOIN users u ON u.id = m.user_id WHERE lower(u.email) = :e"),
                {"e": email},
            )
        ).first()
        if already:
            raise ConflictError("this person is already a member; change their role instead")

    pool_id = request.app.state.settings.cognito_user_pool_id
    if pool_id:
        # Cognito: create (or find) the user now, so they can sign in with the emailed temporary password.
        directory: CognitoDirectory = getattr(request.app.state, "directory", None) or CognitoDirectory(pool_id)
        try:
            sub = await directory.ensure_user(email)
        except DirectoryError as exc:
            raise ServiceUnavailableError(str(exc)) from None
        async with db.global_tx() as conn:
            user_id = (
                await conn.execute(
                    text(
                        """INSERT INTO users (id, idp_subject, email) VALUES (:id, :sub, :email)
                           ON CONFLICT (idp_subject) DO UPDATE SET email = EXCLUDED.email, updated_at = now()
                           RETURNING id"""
                    ),
                    {"id": uuid7(), "sub": sub, "email": email},
                )
            ).scalar_one()
        async with db.tenant(org_id) as conn:
            ctx = await authorize_org(conn, principal, Permission.MEMBER_MANAGE)
            inserted = (
                await conn.execute(
                    text(
                        """INSERT INTO memberships (org_id, user_id, role) VALUES (:org, :u, :role)
                           ON CONFLICT (org_id, user_id) DO NOTHING RETURNING 1"""
                    ),
                    {"org": ctx.org.id, "u": user_id, "role": body.role},
                )
            ).first()
            if inserted is None:
                raise ConflictError("this person is already a member; change their role instead")
            await _audit(conn, ctx, principal, "member.added", str(user_id), {"role": body.role})
        return InviteResult(status="added")

    async with db.tenant(org_id) as conn:
        ctx = await authorize_org(conn, principal, Permission.MEMBER_MANAGE)
        row = (
            await conn.execute(
                text(
                    """INSERT INTO invitations (org_id, email, role, invited_by) VALUES (:org, :e, :role, :by)
                       ON CONFLICT DO NOTHING RETURNING id"""
                ),
                {"org": ctx.org.id, "e": email, "role": body.role, "by": principal.user_id},
            )
        ).first()
        if row is None:
            raise ConflictError("this email already has an open invitation")
        await _audit(conn, ctx, principal, "member.invited", str(row.id), {"role": body.role})
    response.status_code = status.HTTP_202_ACCEPTED
    return InviteResult(status="invited")


@router.patch("/members/{user_id}")
async def change_role(
    org_id: UUID, user_id: UUID, body: MemberUpdate, request: Request, principal: CurrentPrincipal
) -> dict[str, str]:
    async with get_db(request).tenant(org_id) as conn:
        ctx = await authorize_org(conn, principal, Permission.MEMBER_MANAGE)
        current = await _member_role(conn, user_id)
        if current == body.role:
            return {"role": current}
        _require_owner_for(ctx, current, body.role)
        await _ensure_not_last_owner(conn, current)
        await conn.execute(text("UPDATE memberships SET role = :r WHERE user_id = :u"), {"r": body.role, "u": user_id})
        await _audit(conn, ctx, principal, "member.role_changed", str(user_id), {"from": current, "to": body.role})
    return {"role": body.role}


@router.delete("/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_member(org_id: UUID, user_id: UUID, request: Request, principal: CurrentPrincipal) -> None:
    async with get_db(request).tenant(org_id) as conn:
        ctx = await authorize_org(conn, principal, Permission.MEMBER_MANAGE)
        current = await _member_role(conn, user_id)
        _require_owner_for(ctx, current)
        await _ensure_not_last_owner(conn, current)
        await conn.execute(text("DELETE FROM memberships WHERE user_id = :u"), {"u": user_id})
        await _audit(conn, ctx, principal, "member.removed", str(user_id), {"role": current})


@router.delete("/invitations/{invitation_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_invitation(org_id: UUID, invitation_id: UUID, request: Request, principal: CurrentPrincipal) -> None:
    async with get_db(request).tenant(org_id) as conn:
        ctx = await authorize_org(conn, principal, Permission.MEMBER_MANAGE)
        role = (
            await conn.execute(
                text(
                    """UPDATE invitations SET revoked_at = now()
                       WHERE id = :id AND accepted_at IS NULL AND revoked_at IS NULL RETURNING role"""
                ),
                {"id": invitation_id},
            )
        ).scalar_one_or_none()
        if role is None:
            raise NotFoundError("invitation not found")
        await _audit(conn, ctx, principal, "member.invitation_revoked", str(invitation_id), {"role": role})

import uuid
from typing import Annotated, Optional

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.middleware.auth import decode_token
from app.models.case import CaseMember
from app.models.user import User
from app.models.organization import OrgMember, MemberRole

bearer_scheme = HTTPBearer(auto_error=False)


async def get_current_user(
    credentials: Annotated[Optional[HTTPAuthorizationCredentials], Depends(bearer_scheme)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> User:
    unauthorized = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid access token", headers={"WWW-Authenticate": "Bearer"},
    )
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise unauthorized
    payload = decode_token(credentials.credentials)
    if payload.get("type") != "access" or not payload.get("exp"):
        raise unauthorized
    try:
        user_id = uuid.UUID(payload["sub"])
    except (ValueError, TypeError, AttributeError, KeyError):
        raise unauthorized

    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user or not user.is_active:
        raise unauthorized
    return user


async def require_system_admin(
    current_user: Annotated[User, Depends(get_current_user)],
) -> User:
    if not current_user.is_system_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="System admin required")
    return current_user


async def get_current_org_member(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    org_id: Optional[uuid.UUID] = None,
) -> OrgMember:
    """Get the current user's membership in the org (from token or query param)."""
    # Explicit org_id is checked against current database membership.
    if not org_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="org_id required")

    result = await db.execute(
        select(OrgMember).where(
            OrgMember.user_id == current_user.id,
            OrgMember.org_id == org_id,
        )
    )
    member = result.scalar_one_or_none()
    if not member:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not a member of this organization")
    return member


async def ensure_case_member(db: AsyncSession, case_id: uuid.UUID, user_id: uuid.UUID) -> CaseMember:
    """Require the user to be a member of the case before reading or mutating case data."""
    result = await db.execute(
        select(CaseMember).where(
            CaseMember.case_id == case_id,
            CaseMember.user_id == user_id,
        )
    )
    member = result.scalar_one_or_none()
    if not member:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Case not found")
    return member


def require_role(*roles: MemberRole):
    """Dependency factory: requires user to have one of the specified roles in their org."""
    async def _check(
        member: Annotated[OrgMember, Depends(get_current_org_member)],
    ) -> OrgMember:
        if member.role not in roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Requires one of roles: {[r.value for r in roles]}",
            )
        return member
    return _check


# Convenience type aliases
CurrentUser = Annotated[User, Depends(get_current_user)]
SystemAdminUser = Annotated[User, Depends(require_system_admin)]
DB = Annotated[AsyncSession, Depends(get_db)]

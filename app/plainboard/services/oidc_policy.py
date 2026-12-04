"""Admission and installation-admin policy for verified OIDC claims."""

from dataclasses import dataclass

from sqlalchemy.orm.attributes import set_committed_value

from ..config import Config
from ..models import User


@dataclass(frozen=True)
class Admission:
    admitted: bool
    admin: bool


def evaluate(config: Config, subject: str, claims: dict) -> Admission:
    raw_groups = claims.get(config.oidc_group_claim)
    groups = set(raw_groups) if isinstance(raw_groups, list) and all(isinstance(group, str) for group in raw_groups) else set()
    admin_group = bool(groups.intersection(config.oidc_admin_groups))
    admitted = (
        not config.oidc_login_groups
        or bool(groups.intersection(config.oidc_login_groups))
        or (admin_group and config.oidc_admin_group_satisfies_login_requirement)
    )
    return Admission(admitted=admitted, admin=admitted and (admin_group or subject in config.oidc_admin_subjects))


def apply_admin(user: User, admin: bool) -> None:
    """Installation-admin rights follow the provider's groups, but never take away those granted here."""
    if admin and not user.is_admin:
        user.is_admin, user.admin_from_oidc = True, True
    elif not admin and user.admin_from_oidc:
        user.is_admin, user.admin_from_oidc = False, False


def masked(user: User) -> None:
    """Outside an OIDC browser session (a password session, a personal token), admin rights that only
    the provider's groups granted do not hold: nothing would notice when the groups change."""
    if user.admin_from_oidc and user.is_admin:
        set_committed_value(user, "is_admin", False)

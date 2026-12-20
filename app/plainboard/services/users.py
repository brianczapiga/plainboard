"""The people who sign in, and their part in projects.

An admin runs the installation: settings, subscriptions, users. Admins see every project. Everyone
else sees the projects they are a member of, with one of three roles (``models.ProjectRole``).
What a role may do is decided in one place, ``services/access.py``.

An installation without users is not set up yet: the first person to open it creates the first
admin in the browser (``setup``). On a server, ``PLAINBOARD_PASSWORD`` is the setup password that
person must know, so nobody else can claim a fresh installation.
"""

from __future__ import annotations

import asyncio
import ipaddress
import math
import re
import time
from collections import OrderedDict, deque

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_config
from ..models import Project, ProjectMember, ProjectRole, User
from ..security import hash_password, password_matches, verify_password
from . import permissions
from .errors import NotFound, ServiceError

USERNAME = re.compile(r"^[a-z0-9][a-z0-9._-]{1,58}$")
MIN_PASSWORD = 8
_NOBODY = hash_password("nobody signs in with this")
# Wrong passwords for a name from one address: a few are free, then each try waits twice as long as
# the one before. Only that address waits: whoever guesses from elsewhere never locks the person out.
FREE_FAILURES, MAX_WAIT_SECONDS, FAILURE_MEMORY_SECONDS = 5, 300, 3600
# Passwords checked per address (an IPv6 address by its /64), and hashes for names nobody has in all:
# guessing and the cost of the hash (scrypt, 16 MB) stay bounded however many names are tried.
ADDRESS_TRIES, UNKNOWN_HASHES, TRIES_WINDOW_SECONDS = 30, 300, 300
TRACKED = 10_000  # names and addresses kept; beyond that the one used longest ago is forgotten


class SignInBrake:
    def __init__(self) -> None:
        self.failures: OrderedDict[tuple[str, str], tuple[int, float]] = OrderedDict()  # (name, address): count, last
        self.tries: OrderedDict[str, deque[float]] = OrderedDict()
        self.unknown: deque[float] = deque()
        self.hash_seconds = 0.05  # how long a check took last: an unknown name over the limit waits as long

    @staticmethod
    def network(address: str) -> str:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return address
        return str(ipaddress.ip_network(f"{ip}/64", strict=False)) if ip.version == 6 else str(ip)

    def wait(self, username: str, address: str, now: float) -> int:
        """Seconds until this address may try this name again."""
        count, last = self.failures.get((username, address), (0, 0.0))
        if not count or now - last > FAILURE_MEMORY_SECONDS or count < FREE_FAILURES:
            return 0
        return max(0, math.ceil(last + min(2 ** (count - FREE_FAILURES), MAX_WAIT_SECONDS) - now))

    def try_from(self, address: str, now: float) -> bool:
        """Counts a try of this address; False: it has had its tries of the window."""
        tries = self.tries.pop(address, None) or deque()
        while tries and now - tries[0] > TRIES_WINDOW_SECONDS:
            tries.popleft()
        self._keep(self.tries, address, tries)
        if len(tries) >= ADDRESS_TRIES:
            return False
        tries.append(now)
        return True

    def succeeded(self, username: str, address: str) -> None:
        self.failures.pop((username, address), None)
        if tries := self.tries.get(address):
            tries.pop()

    def failed(self, username: str, address: str, now: float) -> None:
        count, last = self.failures.pop((username, address), (0, 0.0))
        self._keep(self.failures, (username, address), (1 if now - last > FAILURE_MEMORY_SECONDS else count + 1, now))

    def may_hash_unknown(self, now: float) -> bool:
        while self.unknown and now - self.unknown[0] > TRIES_WINDOW_SECONDS:
            self.unknown.popleft()
        if len(self.unknown) >= UNKNOWN_HASHES:
            return False
        self.unknown.append(now)
        return True

    @staticmethod
    def _keep(table: OrderedDict, key, value) -> None:
        table[key] = value  # newest last
        while len(table) > TRACKED:
            table.popitem(last=False)


_brake = SignInBrake()


def clean_username(value: str) -> str:
    username = value.strip().lower()
    if not USERNAME.match(username):
        raise ServiceError("A user name has 2 to 60 characters: letters, digits, dot, dash or underscore.")
    return username


def _check_password(password: str) -> None:
    if len(password) < MIN_PASSWORD:
        raise ServiceError(f"A password has at least {MIN_PASSWORD} characters.")


async def count(session: AsyncSession) -> int:
    return int(await session.scalar(select(func.count(User.id))) or 0)


def setup_password_required() -> bool:
    return bool(get_config().password)


async def get(session: AsyncSession, user_id: int) -> User:
    user = await session.get(User, user_id)
    if user is None:
        raise NotFound("User not found")
    return user


async def list_all(session: AsyncSession) -> list[User]:
    return list(await session.scalars(select(User).order_by(func.lower(User.name), User.id)))


async def create(
    session: AsyncSession, username: str, name: str, password: str, *, is_admin: bool = False, may_create_projects: bool = False
) -> User:
    username = clean_username(username)
    _check_password(password)
    if await session.scalar(select(User.id).where(User.username == username)):
        raise ServiceError(f"The user name {username} is taken.")
    user = User(
        username=username,
        name=name.strip() or username,
        password_hash=await asyncio.to_thread(hash_password, password),
        is_admin=is_admin,
        may_create_projects=may_create_projects,
    )
    session.add(user)
    await session.commit()
    return user


async def setup(session: AsyncSession, username: str, name: str, password: str, setup_password: str | None) -> User:
    """The first admin of an installation that has no users yet."""
    if await count(session):
        raise ServiceError("This PlainBoard is already set up. Sign in.", 409)
    expected = get_config().password
    if expected and not password_matches(setup_password or "", expected):
        raise ServiceError("Wrong setup password. It is the value of PLAINBOARD_PASSWORD in the .env file next to your docker-compose.yml.", 403)
    user = await create(session, username, name, password, is_admin=True, may_create_projects=True)
    # Two people at the same moment: only the first account stays.
    if await session.scalar(select(func.min(User.id))) != user.id:
        await session.delete(user)
        await session.commit()
        raise ServiceError("This PlainBoard is already set up. Sign in.", 409)
    return user


async def authenticate(session: AsyncSession, username: str, password: str, address: str = "?") -> User:
    """The user for a name and password, tried from ``address`` (api/clients.py). The answer is the same
    for a wrong name and a wrong password."""
    username = username.strip().lower()
    address = _brake.network(address)
    now = time.monotonic()
    if wait := _brake.wait(username, address, now):
        raise ServiceError(f"Too many wrong passwords. Try again in {wait} seconds.", 429, {"Retry-After": str(wait)})
    if not _brake.try_from(address, now):
        raise ServiceError("Too many sign-in attempts. Try again in a few minutes.", 429, {"Retry-After": str(TRIES_WINDOW_SECONDS)})
    user = await session.scalar(select(User).where(User.username == username))
    # A hash is checked also when the name is unknown: the answer takes as long either way. Beyond the
    # limit for unknown names it only waits as long as a check takes.
    started = time.monotonic()
    if user is not None or _brake.may_hash_unknown(now):
        ok = await asyncio.to_thread(verify_password, password, user.password_hash if user else _NOBODY)
        _brake.hash_seconds = time.monotonic() - started
    else:
        ok = False
        await asyncio.sleep(_brake.hash_seconds)
    if user is None or not ok or not user.enabled:
        _brake.failed(username, address, time.monotonic())
        raise ServiceError("Wrong user name or password.", 401)
    _brake.succeeded(username, address)
    return user


async def _keeps_an_admin(session: AsyncSession, user: User) -> None:
    others = await session.scalar(select(func.count(User.id)).where(User.is_admin, User.enabled, User.id != user.id))
    if not others:
        raise ServiceError("This is the only admin. Make someone else an admin first.")


async def update(
    session: AsyncSession,
    user: User,
    *,
    name: str | None = None,
    username: str | None = None,
    password: str | None = None,
    is_admin: bool | None = None,
    may_create_projects: bool | None = None,
    may_use_shared: bool | None = None,
    enabled: bool | None = None,
    show_mentions: bool | None = None,
    limits: dict | None = None,
) -> User:
    """``limits``: what this person's projects may use (``permissions.FIELDS``); None in it: no limit."""
    if (is_admin is False or enabled is False) and user.is_admin and user.enabled:
        await _keeps_an_admin(session, user)
    if username is not None:
        username = clean_username(username)
        if username != user.username:
            if await session.scalar(select(User.id).where(User.username == username, User.id != user.id)):
                raise ServiceError(f"The user name {username} is taken.")
            user.username = username
    if name is not None:
        user.name = name.strip() or user.username
    if password is not None:
        _check_password(password)
        user.password_hash = await asyncio.to_thread(hash_password, password)
        user.session_version += 1  # every browser signs in again
    if is_admin is not None:
        user.is_admin = is_admin
        user.admin_from_oidc = False  # decided here now; the provider's groups only ever add to it
    if may_create_projects is not None:
        user.may_create_projects = may_create_projects
    if may_use_shared is not None:
        user.may_use_shared = may_use_shared
    if show_mentions is not None:
        user.show_mentions = show_mentions
    if enabled is not None and enabled != user.enabled:
        user.enabled = enabled
        user.session_version += 1
    for key, value in (await permissions.clean(session, limits or {}, user)).items():
        setattr(user, key, value)
    await session.commit()
    return user


async def change_own_password(session: AsyncSession, user: User, current: str, new: str) -> User:
    if not await asyncio.to_thread(verify_password, current, user.password_hash):
        raise ServiceError("The current password is wrong.", 403)
    return await update(session, user, password=new)


async def delete(session: AsyncSession, user: User) -> None:
    if user.is_admin and user.enabled:
        await _keeps_an_admin(session, user)
    from . import accounts as account_service  # it imports this module

    await account_service.delete_owned(session, user)
    await session.delete(user)
    await session.commit()


# --- projects --------------------------------------------------------------------------------


async def role_in(session: AsyncSession, user: User, project_id: int) -> ProjectRole | None:
    """The user's role in a project; an admin owns every project."""
    if user.is_admin:
        return ProjectRole.OWNER
    role = await session.scalar(select(ProjectMember.role).where(ProjectMember.project_id == project_id, ProjectMember.user_id == user.id))
    return ProjectRole(role) if role else None


async def roles(session: AsyncSession, user: User) -> dict[int, ProjectRole]:
    """The projects a user sees, with the role in each."""
    if user.is_admin:
        return {project_id: ProjectRole.OWNER for project_id in await session.scalars(select(Project.id))}
    rows = await session.execute(select(ProjectMember.project_id, ProjectMember.role).where(ProjectMember.user_id == user.id))
    return {project_id: ProjectRole(role) for project_id, role in rows.all()}


async def members(session: AsyncSession, project_id: int) -> list[tuple[User, ProjectRole]]:
    rows = await session.execute(
        select(User, ProjectMember.role).join(ProjectMember, ProjectMember.user_id == User.id).where(ProjectMember.project_id == project_id).order_by(func.lower(User.name))
    )
    return [(user, ProjectRole(role)) for user, role in rows.all()]


async def humans(session: AsyncSession, project_id: int) -> int:
    """How many people work in a project (members who can write, and the admins)."""
    writers = select(ProjectMember.user_id).where(ProjectMember.project_id == project_id, ProjectMember.role != ProjectRole.VIEWER)
    return int(await session.scalar(select(func.count(User.id)).where(User.enabled, User.is_admin | User.id.in_(writers))) or 0)


AVATAR_TYPES = {"image/webp": b"RIFF", "image/jpeg": b"\xff\xd8\xff", "image/png": b"\x89PNG"}  # and how such a file begins
AVATAR_MAX_BYTES = 300_000  # the browser sends a small square; this is far above one


async def set_avatar(session: AsyncSession, user: User, data: bytes | None, content_type: str = "") -> User:
    """A new profile picture, or none (``data`` None). Only pictures a browser shows as a picture."""
    if data is not None:
        start = AVATAR_TYPES.get(content_type)
        if start is None or not data.startswith(start):
            raise ServiceError("A profile picture is a PNG, JPEG or WebP image.")
        if len(data) > AVATAR_MAX_BYTES:
            raise ServiceError("The picture is too large.")
    user.avatar, user.avatar_type = data, content_type if data is not None else None
    user.avatar_version = int(time.time()) if data is not None else 0  # a new address every time
    await session.commit()
    await session.refresh(user)
    return user


async def avatar(session: AsyncSession, user_id: int) -> tuple[bytes, str] | None:
    row = (await session.execute(select(User.avatar, User.avatar_type).where(User.id == user_id))).first()
    return (row[0], row[1] or "image/png") if row and row[0] else None


async def author(session: AsyncSession, user: User | None, project_id: int) -> str | None:
    """The name to put on what a person writes in a project: only where several people work, so
    agents and people can tell them apart. Alone, "the user" says it all and costs no tokens."""
    if user is None or await humans(session, project_id) < 2:
        return None
    return user.name


async def _keeps_its_owner(session: AsyncSession, project_id: int, user_id: int) -> None:
    if await session.scalar(select(Project.owner_id).where(Project.id == project_id)) == user_id:
        raise ServiceError("This is the person whose project it is: they stay its owner.")


async def set_member(session: AsyncSession, project_id: int, user_id: int, role: ProjectRole) -> None:
    await get(session, user_id)
    if role != ProjectRole.OWNER:
        await _keeps_its_owner(session, project_id, user_id)
    member = await session.scalar(select(ProjectMember).where(ProjectMember.project_id == project_id, ProjectMember.user_id == user_id))
    if member is None:
        session.add(ProjectMember(project_id=project_id, user_id=user_id, role=role))
    else:
        member.role = role
    await session.commit()


async def remove_member(session: AsyncSession, project_id: int, user_id: int) -> None:
    await _keeps_its_owner(session, project_id, user_id)
    member = await session.scalar(select(ProjectMember).where(ProjectMember.project_id == project_id, ProjectMember.user_id == user_id))
    if member is not None:
        await session.delete(member)
        await session.commit()

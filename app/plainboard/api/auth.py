from __future__ import annotations

import secrets
from typing import Literal
from urllib.parse import quote, urlencode

from fastapi import APIRouter, File, Request, Response, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from ..config import get_config
from ..models import OidcSession, User
from ..schemas import UserOut
from ..security import SESSION_COOKIE, SESSION_MAX_AGE, read_session_cookie
from ..services import mcp_oauth, oidc
from ..services import sessions as session_service
from ..services import users as user_service
from ..services.errors import ServiceError
from ..services.oidc_policy import masked
from .clients import client_address
from .deps import Session, Who
from .guard import secure_cookies

router = APIRouter(prefix="/api/auth", tags=["auth"])


class AuthStatus(BaseModel):
    setup_required: bool  # no user yet: the first admin is created in the browser
    setup_password_required: bool  # ... and that takes PLAINBOARD_PASSWORD
    oidc_mode: Literal["linked", "native"] | None = None
    local_admin_fallback: bool = False
    oidc_auto_redirect: bool = False
    oidc_signed_in: bool = False
    user: UserOut | None  # who is signed in


class LoginIn(BaseModel):
    username: str
    password: str


class SetupIn(BaseModel):
    username: str
    name: str = ""
    password: str
    setup_password: str | None = None


class MeUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=100)
    current_password: str | None = None
    new_password: str | None = None
    show_mentions: bool | None = None


async def _sign_in(session: Session, request: Request, response: Response, user: User) -> None:
    cookie = await session_service.start(session, user)
    response.set_cookie(SESSION_COOKIE, cookie, max_age=SESSION_MAX_AGE, httponly=True, samesite="lax", secure=secure_cookies(request))


async def _user_out(session: Session, user: User, admin: bool | None = None) -> UserOut:
    """``admin``: the rights of the session asking (services/oidc_policy.masked), where ``user`` was read anew."""
    out = UserOut.model_validate(user)
    if admin is not None:
        out.is_admin = admin
    out.oidc_linked = user.id in await oidc.linked_ids(session, get_config(), [user.id])
    return out


@router.get("/status", response_model=AuthStatus, response_model_exclude_unset=True)
async def status(request: Request, session: Session) -> AuthStatus:
    who = getattr(request.state, "principal", None)
    config = get_config()
    mode = config.oidc_mode
    oidc_signed_in = bool(mode != "local" and who and who.session_id and await session.get(OidcSession, who.session_id))
    return AuthStatus(
        **({"oidc_mode": mode} if mode != "local" else {}),
        **({"oidc_signed_in": True} if oidc_signed_in else {}),
        **({"oidc_auto_redirect": True} if mode != "local" and config.oidc_auto_redirect and not (who and who.user) else {}),
        **({"local_admin_fallback": True} if mode == "native" and config.oidc_local_admin_fallback_users else {}),
        setup_required=mode != "native" and not await user_service.count(session),
        setup_password_required=user_service.setup_password_required(),
        user=await _user_out(session, who.user) if who and who.user else None,
    )


@router.post("/setup", response_model=UserOut, status_code=201)
async def setup(body: SetupIn, session: Session, request: Request, response: Response) -> UserOut:
    """The first admin, once: an installation without users is not set up yet."""
    if get_config().oidc_mode == "native":
        raise ServiceError("Password sign-in is disabled.", 403)
    user = await user_service.setup(session, body.username, body.name, body.password, body.setup_password)
    await _sign_in(session, request, response, user)
    return UserOut.model_validate(user)


@router.post("/login", response_model=UserOut)
async def login(body: LoginIn, session: Session, request: Request, response: Response) -> UserOut:
    config = get_config()
    native = config.oidc_mode == "native"
    if native and not config.oidc_local_admin_fallback_users:
        raise ServiceError("Password sign-in is disabled.", 403)
    user = await user_service.authenticate(session, body.username, body.password, client_address(request))
    if native and not session_service.can_use_local_admin_fallback(config, user):
        raise ServiceError("This account cannot use local admin sign-in.", 403)
    await _sign_in(session, request, response, user)
    masked(user)  # a password session: admin rights from the provider's groups do not hold in it
    return await _user_out(session, user)


def _signed_in_elsewhere(key: str) -> RedirectResponse:
    """A browser navigation ends on a page, never on a JSON error: the app shows the message for ``key``."""
    return RedirectResponse("/?" + urlencode({"oidc_error": key}), status_code=303,
                            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


async def _oidc_start(session: Session, request: Request, link_session: str | None = None, *, mcp_request: str | None = None) -> RedirectResponse:
    config = get_config()
    if config.oidc_mode == "local" or (link_session and config.oidc_mode != "linked"):
        raise ServiceError("OIDC sign-in is disabled.", 404)
    browser = request.cookies.get(oidc.BROWSER_COOKIE) or secrets.token_urlsafe(32)
    try:
        location = await oidc.begin(session, config, browser, link_session, mcp_request)
    except ServiceError as error:
        return _signed_in_elsewhere(oidc.error_key(error))
    redirect = RedirectResponse(location, status_code=303)
    # The __Host- prefix needs Secure; browsers accept it on https and on localhost.
    redirect.set_cookie(oidc.BROWSER_COOKIE, browser, max_age=oidc.TRANSACTION_AGE, secure=True,
                        httponly=True, samesite="lax", path="/")
    return redirect


@router.get("/oidc/start")
async def oidc_start(session: Session, request: Request) -> RedirectResponse:
    return await _oidc_start(session, request)


@router.post("/oidc/link")
async def oidc_link(session: Session, request: Request, who: Who) -> RedirectResponse:
    if not who.session_id:
        raise ServiceError("Sign in using your browser to link an identity.", 403)
    return await _oidc_start(session, request, who.session_id)


@router.delete("/oidc/link", status_code=204)
async def oidc_unlink(session: Session, who: Who) -> None:
    """Forgets one's own link to the provider. Not in native mode: there it is the only way in."""
    config = get_config()
    if who.user is None or config.oidc_mode != "linked":
        raise ServiceError("Unlinking is possible in linked mode only.", 403)
    await oidc.unlink(session, config, await user_service.get(session, who.user.id))


@router.get("/oidc/callback")
async def oidc_callback(
    session: Session, request: Request, state: str = "", code: str = "", error: str = "",
) -> RedirectResponse:
    config = get_config()
    if config.oidc_mode == "local":
        raise ServiceError("OIDC sign-in is disabled.", 404)
    if error or not state or not code:  # the provider sends ?error=... when sign-in was cancelled or refused
        failed = _signed_in_elsewhere("cancelled" if error == "access_denied" else "failed")
        failed.delete_cookie(oidc.BROWSER_COOKIE, path="/", secure=True, httponly=True)
        return failed
    who = getattr(request.state, "principal", None)
    try:
        user, subject, token, id_token, linking, mcp_request = await oidc.exchange(
            session, config, state, request.cookies.get(oidc.BROWSER_COOKIE, ""), code,
            who.session_id if who else "", who.user if who else None,
        )
    except ServiceError as failure:
        redirect = _signed_in_elsewhere(oidc.error_key(failure))
    else:
        redirect = RedirectResponse("/", status_code=303, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
        if mcp_request and not linking:
            # The MCP connection gets an OIDC session of its own, not the browser's login: signing out
            # in the browser does not end it, and the browser stays signed in as it was. Until consent
            # it lasts as long as the request (mcp_oauth.decide extends it); only the consent page sees it.
            cookie = await session_service.start_oidc(session, user, config, subject, token, id_token,
                                                      max_age=mcp_oauth.REQUEST_SECONDS, mcp=True)
            identity = read_session_cookie(cookie)
            if identity and await mcp_oauth.bind(session, mcp_request, *identity):
                redirect.headers["Location"] = mcp_oauth.CONSENT_PAGE + quote(mcp_request)
                redirect.set_cookie(mcp_oauth.CONSENT_COOKIE, mcp_oauth.consent_cookie(*identity), max_age=mcp_oauth.REQUEST_SECONDS,
                                    secure=True, httponly=True, samesite="lax", path="/")
            else:
                redirect = _signed_in_elsewhere("mcp_expired")
        elif not linking:
            cookie = await session_service.start_oidc(session, user, config, subject, token, id_token)
            redirect.set_cookie(SESSION_COOKIE, cookie, max_age=config.oidc_session_max_age_seconds,
                                httponly=True, samesite="lax", secure=secure_cookies(request))
    redirect.delete_cookie(oidc.BROWSER_COOKIE, path="/", secure=True, httponly=True)
    return redirect


class LogoutOut(BaseModel):
    end_session_url: str  # where the browser goes next to sign out at the identity provider too


@router.post("/logout", status_code=204, responses={200: {"model": LogoutOut}})
async def logout(session: Session, request: Request) -> Response:
    """Ends this browser's session for good: a copy of its cookie is of no use afterwards. An OIDC
    session also ends at the provider: 200 says where the browser signs out there."""
    cookie = request.cookies.get(SESSION_COOKIE)
    end_session_url = await session_service.oidc_logout(session, cookie)
    await session_service.end(session, cookie)
    response = JSONResponse(LogoutOut(end_session_url=end_session_url).model_dump()) if end_session_url else Response(status_code=204)
    response.delete_cookie(SESSION_COOKIE, httponly=True, samesite="lax", secure=secure_cookies(request))
    return response


@router.patch("/me", response_model=UserOut)
async def update_me(body: MeUpdate, who: Who, session: Session, request: Request, response: Response) -> UserOut:
    """One's own name and password. A new password signs every other browser out."""
    if who.user is None:
        raise ServiceError("Only a signed-in user has an account.", 403)
    user = await user_service.get(session, who.user.id)
    if body.name is not None:
        user = await user_service.update(session, user, name=body.name)
    if body.show_mentions is not None:
        user = await user_service.update(session, user, show_mentions=body.show_mentions)
    if body.new_password is not None:
        if get_config().oidc_mode == "native":
            raise ServiceError("Password sign-in is disabled.", 403)
        user = await user_service.change_own_password(session, user, body.current_password or "", body.new_password)
        await session_service.end(session, request.cookies.get(SESSION_COOKIE))
        await _sign_in(session, request, response, user)
    return await _user_out(session, user, who.user.is_admin)


@router.put("/me/avatar", response_model=UserOut)
async def set_avatar(who: Who, session: Session, file: UploadFile = File(...)) -> UserOut:
    """One's own profile picture: a small square image, which the browser makes from what was chosen."""
    if who.user is None:
        raise ServiceError("Only a signed-in user has an account.", 403)
    user = await user_service.get(session, who.user.id)
    data = await file.read(user_service.AVATAR_MAX_BYTES + 1)
    return UserOut.model_validate(await user_service.set_avatar(session, user, data, file.content_type or ""))


@router.delete("/me/avatar", response_model=UserOut)
async def remove_avatar(who: Who, session: Session) -> UserOut:
    if who.user is None:
        raise ServiceError("Only a signed-in user has an account.", 403)
    return UserOut.model_validate(await user_service.set_avatar(session, await user_service.get(session, who.user.id), None))

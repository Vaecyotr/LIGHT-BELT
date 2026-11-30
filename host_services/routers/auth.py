from fastapi import APIRouter, Request
from ..schemas import RegisterRequest, LoginRequest, PasswordChangeRequest
from ..response import ok, error
from .. import accounts

router = APIRouter(prefix="/api/v1/auth", tags=["Auth"])

_STATUS = {"USERNAME_EXISTS": 409, "USER_LIMIT_EXCEEDED": 409, "LOGIN_FAILED": 401}
_MESSAGE = {
    "USERNAME_EXISTS": "Username already exists",
    "USER_LIMIT_EXCEEDED": f"User limit reached (max {accounts.USER_LIMIT})",
    "LOGIN_FAILED": "Wrong username or password",
}


def _failed(request, exc):
    return error(request, exc.code, _MESSAGE[exc.code], _STATUS[exc.code])


@router.post("/register")
def register(body: RegisterRequest, request: Request):
    try:
        user = accounts.store().register(body.username, body.password, body.display_name)
    except accounts.AccountError as exc:
        return _failed(request, exc)
    return ok(request, {**user, "created": True})


@router.post("/login")
def login(body: LoginRequest, request: Request):
    try:
        return ok(request, accounts.store().login(body.username, body.password))
    except accounts.AccountError as exc:
        return _failed(request, exc)


@router.post("/logout")
def logout(request: Request):
    accounts.store().logout()
    return ok(request, {"logged_out": True})


@router.put("/password")
def change_password(body: PasswordChangeRequest, request: Request):
    try:
        accounts.store().change_password(body.username, body.old_password, body.new_password)
    except accounts.AccountError as exc:
        return _failed(request, exc)
    return ok(request, {"updated": True})


@router.get("/current")
def current(request: Request):
    return ok(request, {"current_user": accounts.current_user()})

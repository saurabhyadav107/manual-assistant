"""Passwords, signed session cookies and login throttling."""
import time

import bcrypt
import jwt
from fastapi import Depends, HTTPException, Request, Response

from . import db
from .config import settings

COOKIE = "session"
_DUMMY = bcrypt.hashpw(b"not a real password", bcrypt.gensalt(12))


def hash_password(password):
    if len(password) < 12:
        raise ValueError("Use at least 12 characters for the password")
    if len(password.encode()) > 72:
        raise ValueError("The password is too long")
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt(12)).decode()


def create_user(email, password, role="user"):
    email = email.strip().lower()
    if db.one("SELECT id FROM users WHERE email = :e", e=email):
        raise ValueError("This email already has an account")
    db.run("INSERT INTO users (email, password_hash, role) VALUES (:e, :p, :r)", e=email, p=hash_password(password), r=role)


def login(email, password, request: Request, response: Response):
    email, ip = email.strip().lower()[:254], request.client.host if request.client else "?"
    failed = db.one("""SELECT COUNT(CASE WHEN email = :e AND ip = :ip THEN 1 END) AS pair, COUNT(CASE WHEN ip = :ip THEN 1 END) AS ip,
        COUNT(CASE WHEN email = :e THEN 1 END) AS email FROM login_failures WHERE at > DATEADD(minute, -15, SYSUTCDATETIME())""",
                    e=email, ip=ip)
    if failed["pair"] >= 5 or failed["ip"] >= 30 or failed["email"] >= 50:
        raise HTTPException(429, "Too many attempts. Try again in 15 minutes.")
    user = db.one("SELECT * FROM users WHERE email = :e", e=email)
    good = bcrypt.checkpw(password.encode()[:72], user["password_hash"].encode() if user else _DUMMY)
    if not (user and good and user["active"]):
        db.run("INSERT INTO login_failures (email, ip) VALUES (:e, :ip)", e=email, ip=ip)
        raise HTTPException(401, "Wrong email or password")
    with db.tx() as c:
        db.run("DELETE FROM login_failures WHERE (email = :e AND ip = :ip) OR at < DATEADD(day, -7, SYSUTCDATETIME())", c, e=email, ip=ip)
    start_session(user, response)
    return user


def start_session(user, response: Response):
    s = settings()
    token = jwt.encode({"sub": str(user["id"]), "v": user["token_version"], "exp": int(time.time()) + s.session_hours * 3600},
                       s.secret_key, algorithm="HS256")
    response.set_cookie(COOKIE, token, max_age=s.session_hours * 3600, httponly=True, secure=s.production, samesite="lax", path="/")


def current_user(request: Request):
    try:
        claims = jwt.decode(request.cookies.get(COOKIE, ""), settings().secret_key, algorithms=["HS256"], options={"require": ["exp", "sub"]})
    except jwt.InvalidTokenError:
        raise HTTPException(401, "Please sign in")
    user = db.one("SELECT id, email, role, active, token_version FROM users WHERE id = :i", i=int(claims["sub"]))
    if not user or not user["active"] or user["token_version"] != claims.get("v"):
        raise HTTPException(401, "Please sign in")
    return user


def admin(user=Depends(current_user)):
    if user["role"] != "admin":
        raise HTTPException(403, "Only an administrator can do this")
    return user

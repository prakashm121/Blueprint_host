"""
real_auth.py — Live Supabase Auth integration (zero stubbing).

Supports:
  1. Probing `/auth/v1/settings` to report enabled providers & email autoconfirm state.
  2. Verifying user JWTs directly against `{SUPABASE_URL}/auth/v1/user`.
  3. Acquiring real JWTs via:
     - Pre-acquired Google OAuth / Supabase JWTs (`tokens_file` or `jwt_tokens`, with optional refresh_token exchange)
     - Email + password login (`POST /auth/v1/token?grant_type=password`)
     - Auto-confirmed email signup (`POST /auth/v1/signup`, when `mailer_autoconfirm` is enabled)
     - Ephemeral admin users (`POST /auth/v1/admin/users` when `service_role_key` is provided) with cleanup
"""
import json
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import requests


@dataclass
class VerifiedSession:
    access_token: str
    supabase_id: str
    email: str
    full_name: str
    refresh_token: Optional[str] = None
    created_ephemeral: bool = False
    verify_ms: float = 0.0

    def to_stub_compatible_dict(self, db_user_id: int) -> dict[str, Any]:
        return {
            "id": self.supabase_id,
            "email": self.email,
            "email_confirmed_at": "2026-01-01T00:00:00Z",
            "user_metadata": {"full_name": self.full_name},
            "access_token": self.access_token,
            "_user_id": db_user_id,
        }


def probe_auth_settings(supabase_url: str, anon_key: str, timeout: float = 10.0) -> dict[str, Any]:
    resp = requests.get(
        f"{supabase_url.rstrip('/')}/auth/v1/settings",
        headers={"apikey": anon_key},
        timeout=timeout,
    )
    resp.raise_for_status()
    return resp.json()


def verify_token_live(
    supabase_url: str,
    anon_key: str,
    access_token: str,
    timeout: float = 10.0,
) -> tuple[int, Optional[dict[str, Any]], float]:
    t0 = time.perf_counter()
    resp = requests.get(
        f"{supabase_url.rstrip('/')}/auth/v1/user",
        headers={"apikey": anon_key, "Authorization": f"Bearer {access_token}"},
        timeout=timeout,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    data = resp.json() if resp.status_code == 200 else None
    return resp.status_code, data, elapsed_ms


def refresh_session_token(
    supabase_url: str,
    anon_key: str,
    refresh_token: str,
    timeout: float = 10.0,
) -> dict[str, Any]:
    resp = requests.post(
        f"{supabase_url.rstrip('/')}/auth/v1/token?grant_type=refresh_token",
        headers={"apikey": anon_key, "Content-Type": "application/json"},
        json={"refresh_token": refresh_token},
        timeout=timeout,
    )
    resp.raise_for_status()
    return resp.json()


def sign_in_with_password(
    supabase_url: str,
    anon_key: str,
    email: str,
    password: str,
    timeout: float = 10.0,
) -> VerifiedSession:
    resp = requests.post(
        f"{supabase_url.rstrip('/')}/auth/v1/token?grant_type=password",
        headers={"apikey": anon_key, "Content-Type": "application/json"},
        json={"email": email, "password": password},
        timeout=timeout,
    )
    resp.raise_for_status()
    payload = resp.json()
    token = payload["access_token"]
    status, user_data, vms = verify_token_live(supabase_url, anon_key, token, timeout=timeout)
    if status != 200 or not user_data:
        raise RuntimeError(f"Live /auth/v1/user check failed right after sign-in (status={status})")
    meta = user_data.get("user_metadata") or {}
    return VerifiedSession(
        access_token=token,
        refresh_token=payload.get("refresh_token"),
        supabase_id=user_data["id"],
        email=user_data["email"],
        full_name=(meta.get("full_name") or meta.get("name") or email.split("@")[0])[:120],
        verify_ms=vms,
    )


def create_ephemeral_admin_users(
    supabase_url: str,
    anon_key: str,
    service_role_key: str,
    count: int = 5,
    timeout: float = 10.0,
) -> list[VerifiedSession]:
    """Create temporary confirmed users via official Admin API and mint real JWTs."""
    base = supabase_url.rstrip("/")
    admin_headers = {
        "apikey": service_role_key,
        "Authorization": f"Bearer {service_role_key}",
        "Content-Type": "application/json",
    }
    sessions: list[VerifiedSession] = []
    suffix = secrets.token_hex(4)
    for i in range(1, count + 1):
        email = f"stress.{suffix}.{i}@example.com"
        pw = f"Stress#{secrets.token_hex(8)}!9"
        create_resp = requests.post(
            f"{base}/auth/v1/admin/users",
            headers=admin_headers,
            json={
                "email": email,
                "password": pw,
                "email_confirm": True,
                "user_metadata": {"full_name": f"Real Stress User {i}"},
            },
            timeout=timeout,
        )
        create_resp.raise_for_status()
        sess = sign_in_with_password(base, anon_key, email, pw, timeout=timeout)
        sess.created_ephemeral = True
        sessions.append(sess)
    return sessions


def signup_auto_confirmed_users(
    supabase_url: str,
    anon_key: str,
    count: int = 5,
    timeout: float = 10.0,
) -> list[VerifiedSession]:
    """Sign up test users when `mailer_autoconfirm` is enabled on the test project."""
    base = supabase_url.rstrip("/")
    sessions: list[VerifiedSession] = []
    suffix = secrets.token_hex(4)
    for i in range(1, count + 1):
        email = f"stress.{suffix}.{i}@example.com"
        pw = f"Stress#{secrets.token_hex(8)}!9"
        resp = requests.post(
            f"{base}/auth/v1/signup",
            headers={"apikey": anon_key, "Content-Type": "application/json"},
            json={
                "email": email,
                "password": pw,
                "data": {"full_name": f"Real Stress User {i}"},
            },
            timeout=timeout,
        )
        resp.raise_for_status()
        payload = resp.json()
        token = payload.get("access_token")
        if not token:
            raise RuntimeError(
                "Supabase /auth/v1/signup succeeded without returning an access_token "
                "(mailer_autoconfirm is likely false — confirm email before login or use service_role_key)."
            )
        status, user_data, vms = verify_token_live(base, anon_key, token, timeout=timeout)
        if status != 200 or not user_data:
            raise RuntimeError(f"Signup token verification failed (status={status})")
        sessions.append(
            VerifiedSession(
                access_token=token,
                refresh_token=payload.get("refresh_token"),
                supabase_id=user_data["id"],
                email=user_data["email"],
                full_name=f"Real Stress User {i}",
                created_ephemeral=False,
                verify_ms=vms,
            )
        )
    return sessions


def cleanup_ephemeral_admin_users(
    supabase_url: str,
    service_role_key: str,
    sessions: list[VerifiedSession],
    timeout: float = 10.0,
) -> int:
    if not service_role_key:
        return 0
    base = supabase_url.rstrip("/")
    headers = {"apikey": service_role_key, "Authorization": f"Bearer {service_role_key}"}
    deleted = 0
    for s in sessions:
        if not s.created_ephemeral:
            continue
        resp = requests.delete(f"{base}/auth/v1/admin/users/{s.supabase_id}", headers=headers, timeout=timeout)
        if resp.status_code in (200, 204):
            deleted += 1
    return deleted


def acquire_real_sessions(
    *,
    supabase_url: str,
    anon_key: str,
    tokens_file: Optional[Path] = None,
    raw_jwts: Optional[list[str]] = None,
    login_email: Optional[str] = None,
    login_password: Optional[str] = None,
    service_role_key: Optional[str] = None,
    ephemeral_user_count: int = 5,
    try_auto_signup: bool = False,
) -> tuple[list[VerifiedSession], dict[str, Any]]:
    """
    Resolve and live-verify real Supabase sessions from available sources.
    Returns (sessions, auth_diagnostic).
    """
    settings_info = probe_auth_settings(supabase_url, anon_key)
    external = settings_info.get("external") or {}
    diag: dict[str, Any] = {
        "google_enabled": bool(external.get("google")),
        "email_enabled": bool(external.get("email")),
        "mailer_autoconfirm": bool(settings_info.get("mailer_autoconfirm")),
        "source": None,
        "notes": [],
    }
    sessions: list[VerifiedSession] = []

    # 1. Pre-acquired JWTs (e.g., browser Google OAuth access_token / refresh_token)
    candidates: list[dict[str, Any]] = []
    if tokens_file and tokens_file.exists():
        loaded = json.loads(tokens_file.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            if "access_token" in loaded:
                candidates.append(loaded)
            else:
                for tok, meta in loaded.items():
                    if isinstance(meta, dict):
                        candidates.append({"access_token": meta.get("access_token") or tok, "refresh_token": meta.get("refresh_token")})
        elif isinstance(loaded, list):
            for entry in loaded:
                if isinstance(entry, str):
                    candidates.append({"access_token": entry})
                elif isinstance(entry, dict) and entry.get("access_token"):
                    candidates.append(entry)

    for j in (raw_jwts or []):
        j = j.strip()
        if j:
            candidates.append({"access_token": j})

    for cand in candidates:
        tok = cand["access_token"]
        status, user_data, vms = verify_token_live(supabase_url, anon_key, tok)
        if status != 200 and cand.get("refresh_token"):
            try:
                refreshed = refresh_session_token(supabase_url, anon_key, cand["refresh_token"])
                tok = refreshed["access_token"]
                status, user_data, vms = verify_token_live(supabase_url, anon_key, tok)
            except Exception as exc:
                diag["notes"].append(f"Refresh failed: {exc}")
        if status == 200 and user_data:
            meta = user_data.get("user_metadata") or {}
            sessions.append(
                VerifiedSession(
                    access_token=tok,
                    refresh_token=cand.get("refresh_token"),
                    supabase_id=user_data["id"],
                    email=user_data["email"],
                    full_name=(meta.get("full_name") or meta.get("name") or user_data["email"].split("@")[0])[:120],
                    verify_ms=vms,
                )
            )
        else:
            diag["notes"].append(f"Provided JWT rejected by live Supabase Auth (HTTP {status})")

    if sessions:
        diag["source"] = "jwt_tokens"
        return sessions, diag

    # 2. Confirmed email + password sign-in
    if login_email and login_password:
        sessions.append(sign_in_with_password(supabase_url, anon_key, login_email, login_password))
        diag["source"] = "password_login"
        return sessions, diag

    # 3. Admin API ephemeral confirmed users
    if service_role_key:
        sessions = create_ephemeral_admin_users(supabase_url, anon_key, service_role_key, count=ephemeral_user_count)
        diag["source"] = "service_role_admin_users"
        return sessions, diag

    # 4. Auto-confirmed public email signup (only works when mailer_autoconfirm=true)
    if try_auto_signup:
        if diag["mailer_autoconfirm"]:
            sessions = signup_auto_confirmed_users(supabase_url, anon_key, count=ephemeral_user_count)
            diag["source"] = "auto_confirmed_signup"
            return sessions, diag
        diag["notes"].append("mailer_autoconfirm is false on Supabase; cannot auto-confirm email signups cleanly.")

    diag["source"] = "none"
    return sessions, diag

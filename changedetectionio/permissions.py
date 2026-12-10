"""Account and watch permission helpers.

The permission model is intentionally small and index based:

* a watch belongs to exactly one user (``watch_owners``);
* a share is a read-only grant from the owner to another user;
* admins can read every watch but only account administration is admin-writable;
* list access uses per-user index sets instead of scanning every user for every watch.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import secrets
import time

from flask import g, has_request_context

ADMIN_ROLE = "admin"
USER_ROLE = "user"
DEFAULT_USER_ID = "defaultuser@changedetection.io"

_USERNAME_RE = re.compile(r"^[A-Za-z0-9._@+-]{3,128}$")


def normalize_user_id(user_id: str | None) -> str | None:
    if user_id is None:
        return None
    user_id = str(user_id).strip().casefold()
    return user_id or None


def valid_user_id(user_id: str | None) -> bool:
    user_id = normalize_user_id(user_id)
    return bool(user_id and _USERNAME_RE.fullmatch(user_id))


def hash_secret(secret: str, *, iterations: int = 100_000) -> str:
    """Return a salted PBKDF2 hash compatible with the app's existing password format."""
    salt = secrets.token_bytes(32)
    digest = hashlib.pbkdf2_hmac("sha256", secret.encode("utf-8"), salt, iterations)
    return base64.b64encode(salt + digest).decode("ascii")


def verify_secret(secret: str, stored_secret: str | None) -> bool:
    if not secret or not stored_secret:
        return False
    try:
        raw = base64.b64decode(stored_secret)
    except (ValueError, TypeError):
        return False
    if len(raw) < 33:
        return False
    salt, expected = raw[:32], raw[32:]
    digest = hashlib.pbkdf2_hmac("sha256", secret.encode("utf-8"), salt, 100_000)
    return hmac.compare_digest(digest, expected)


def new_api_key() -> str:
    return secrets.token_urlsafe(32)


def hash_api_key(api_key: str) -> str:
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()


def multi_user_enabled(datastore) -> bool:
    return bool(datastore.data.get("users"))


def get_users(datastore) -> dict:
    return datastore.data.setdefault("users", {})


def get_user(datastore, user_id: str | None) -> dict | None:
    user_id = normalize_user_id(user_id)
    return get_users(datastore).get(user_id) if user_id else None


def current_user_id() -> str | None:
    """The authenticated account for this request, or the legacy default account."""
    if has_request_context():
        if getattr(g, "api_user_id", None):
            return normalize_user_id(g.api_user_id)
        from flask_login import current_user

        if getattr(current_user, "is_authenticated", False):
            return normalize_user_id(getattr(current_user, "id", None))

    # Background code (scheduler/workers) operates through datastore methods and must not be
    # treated as an end-user permission principal.
    return DEFAULT_USER_ID


def current_user(datastore) -> dict | None:
    return get_user(datastore, current_user_id())


def is_admin(datastore, user_id: str | None = None) -> bool:
    user = get_user(datastore, user_id or current_user_id())
    return bool(user and user.get("role") == ADMIN_ROLE)


def ensure_account_store(datastore) -> None:
    """Create the account/permission indexes once, including the legacy bootstrap account."""
    data = datastore.data
    data.setdefault("users", {})
    data.setdefault("watch_owners", {})
    data.setdefault("user_watch_index", {})
    data.setdefault("shared_watch_index", {})
    data.setdefault("watch_share_events", {})
    data.setdefault("next_share_event_id", 1)


def create_user(datastore, user_id: str, password: str, role: str = USER_ROLE) -> dict:
    user_id = normalize_user_id(user_id)
    if not valid_user_id(user_id):
        raise ValueError("User id must be 3-128 letters, numbers, dot, underscore, @, + or -")
    if role not in (USER_ROLE, ADMIN_ROLE):
        raise ValueError("Invalid role")
    if not password or len(password) < 8:
        raise ValueError("Password must be at least 8 characters")

    ensure_account_store(datastore)
    users = get_users(datastore)
    if user_id in users:
        raise ValueError("User already exists")

    api_key = new_api_key()
    user = {
        "id": user_id,
        "password_hash": hash_secret(password),
        "role": role,
        "active": True,
        "api_key_hash": hash_api_key(api_key),
        "created_at": int(time.time()),
    }
    users[user_id] = user
    datastore.data["user_watch_index"].setdefault(user_id, set())
    datastore.data["shared_watch_index"].setdefault(user_id, set())
    datastore.commit()
    user["api_key_plaintext_once"] = api_key
    return user


def authenticate(datastore, user_id: str, password: str) -> dict | None:
    user = get_user(datastore, user_id)
    if not user or not user.get("active"):
        return None
    if not verify_secret(password, user.get("password_hash")):
        return None
    return user


def authenticate_api_key(datastore, api_key: str | None) -> dict | None:
    if not api_key:
        return None
    key_hash = hash_api_key(api_key)
    for user in get_users(datastore).values():
        if user.get("active") and hmac.compare_digest(str(user.get("api_key_hash")), key_hash):
            return user
    return None


def rss_actor(datastore, request) -> str | None:
    """Resolve an RSS reader to an account.

    Legacy single-account deployments keep the shared RSS token. In multi-account mode a user
    API key identifies that user; the legacy RSS token is treated as an administrator token.
    """
    if not multi_user_enabled(datastore):
        return DEFAULT_USER_ID

    api_key = request.args.get("api_key") or request.headers.get("X-API-Key")
    account = authenticate_api_key(datastore, api_key)
    if account:
        return account["id"]

    rss_token = datastore.data["settings"]["application"].get("rss_access_token")
    if rss_token and hmac.compare_digest(str(request.args.get("token", "")), str(rss_token)):
        admins = [user for user in get_users(datastore).values() if user.get("role") == ADMIN_ROLE]
        return admins[0]["id"] if admins else None
    return None


def reset_api_key(datastore, user_id: str) -> str:
    user = get_user(datastore, user_id)
    if not user:
        raise KeyError("User not found")
    api_key = new_api_key()
    user["api_key_hash"] = hash_api_key(api_key)
    datastore.commit()
    return api_key


def watch_owner(datastore, watch_uuid: str) -> str | None:
    return datastore.data.get("watch_owners", {}).get(watch_uuid)


def can_read_watch(datastore, watch_uuid: str, user_id: str | None = None) -> bool:
    user_id = normalize_user_id(user_id or current_user_id())
    if not user_id:
        return False
    if is_admin(datastore, user_id):
        return True
    owner = watch_owner(datastore, watch_uuid)
    if owner == user_id:
        return True
    return watch_uuid in datastore.data.get("shared_watch_index", {}).get(user_id, set())


def can_write_watch(datastore, watch_uuid: str, user_id: str | None = None) -> bool:
    user_id = normalize_user_id(user_id or current_user_id())
    return bool(user_id and watch_owner(datastore, watch_uuid) == user_id)


def visible_watch_uuids(datastore, user_id: str | None = None) -> set[str]:
    user_id = normalize_user_id(user_id or current_user_id())
    if not user_id:
        return set()
    if is_admin(datastore, user_id):
        return set(datastore.data.get("watching", {}).keys())
    return set(
        datastore.data.get("user_watch_index", {}).get(user_id, set())
        | datastore.data.get("shared_watch_index", {}).get(user_id, set())
    )


def iter_visible_watches(datastore, user_id: str | None = None):
    allowed = visible_watch_uuids(datastore, user_id)
    for watch_uuid, watch in datastore.data.get("watching", {}).items():
        if watch_uuid in allowed:
            yield watch_uuid, watch


def assign_watch_owner(datastore, watch_uuid: str, user_id: str | None = None) -> None:
    user_id = normalize_user_id(user_id or current_user_id())
    if not get_user(datastore, user_id):
        raise KeyError("User not found")
    ensure_account_store(datastore)
    previous_owner = datastore.data["watch_owners"].get(watch_uuid)
    if previous_owner == user_id:
        return
    if previous_owner:
        datastore.data["user_watch_index"].setdefault(previous_owner, set()).discard(watch_uuid)
    datastore.data["watch_owners"][watch_uuid] = user_id
    datastore.data["user_watch_index"].setdefault(user_id, set()).add(watch_uuid)
    # Ownership is stronger than and independent of a share.
    datastore.data["shared_watch_index"].setdefault(user_id, set()).discard(watch_uuid)


def share_watch(
    datastore,
    watch_uuid: str,
    recipient_id: str,
    *,
    actor_id: str | None = None,
    now: float | None = None,
) -> dict:
    actor_id = normalize_user_id(actor_id or current_user_id())
    recipient_id = normalize_user_id(recipient_id)
    owner = watch_owner(datastore, watch_uuid)
    if owner != actor_id:
        raise PermissionError("Only the owner can share a watch")
    if recipient_id == actor_id or not get_user(datastore, recipient_id):
        raise ValueError("Recipient must be another existing user")

    with datastore.lock:
        event_id = int(datastore.data.get("next_share_event_id", 1))
        event = {
            "id": event_id,
            "watch_uuid": watch_uuid,
            "owner_id": actor_id,
            "recipient_id": recipient_id,
            "action": "share",
            "created_at": now if now is not None else time.time_ns() / 1_000_000_000,
        }
        datastore.data["next_share_event_id"] = event_id + 1
        datastore.data.setdefault("watch_share_events", {}).setdefault(watch_uuid, []).append(event)
        datastore.data.setdefault("shared_watch_index", {}).setdefault(recipient_id, set()).add(watch_uuid)
        datastore.commit()
        return dict(event)


def revoke_watch_share(
    datastore,
    watch_uuid: str,
    recipient_id: str,
    *,
    actor_id: str | None = None,
    now: float | None = None,
) -> dict:
    actor_id = normalize_user_id(actor_id or current_user_id())
    recipient_id = normalize_user_id(recipient_id)
    owner = watch_owner(datastore, watch_uuid)
    if owner != actor_id:
        raise PermissionError("Only the owner can revoke a share")
    if not get_user(datastore, recipient_id):
        raise ValueError("Recipient user not found")

    with datastore.lock:
        event_id = int(datastore.data.get("next_share_event_id", 1))
        event = {
            "id": event_id,
            "watch_uuid": watch_uuid,
            "owner_id": actor_id,
            "recipient_id": recipient_id,
            "action": "revoke",
            "created_at": now if now is not None else time.time_ns() / 1_000_000_000,
        }
        datastore.data["next_share_event_id"] = event_id + 1
        datastore.data.setdefault("watch_share_events", {}).setdefault(watch_uuid, []).append(event)
        datastore.data.setdefault("shared_watch_index", {}).setdefault(recipient_id, set()).discard(watch_uuid)
        datastore.commit()
        return dict(event)


def shares_for_watch(datastore, watch_uuid: str) -> list[dict]:
    events = datastore.data.get("watch_share_events", {}).get(watch_uuid, [])
    active = {}
    for event in sorted(events, key=lambda item: item["id"]):
        recipient = event["recipient_id"]
        if event["action"] == "share":
            active[recipient] = event
        else:
            active.pop(recipient, None)
    return [dict(event, recipient=get_user(datastore, recipient) or {"id": recipient, "active": False})
            for recipient, event in sorted(active.items())]


def _remove_deleted_user_share_state(datastore, user_id: str, owned: list[str], transferred: bool) -> None:
    datastore.data.get("user_watch_index", {}).pop(user_id, None)
    datastore.data.get("shared_watch_index", {}).pop(user_id, None)
    if transferred:
        for events in datastore.data.get("watch_share_events", {}).values():
            events[:] = [event for event in events if event.get("recipient_id") != user_id]
        return

    for recipient_shares in datastore.data.get("shared_watch_index", {}).values():
        recipient_shares.difference_update(owned)
    for watch_uuid in owned:
        datastore.data.get("watch_share_events", {}).pop(watch_uuid, None)


def delete_user(datastore, user_id: str, *, transfer_to: str | None = None) -> list[str]:
    """Hard delete an account.

    Owned watches are transferred when ``transfer_to`` names an active user. Otherwise they and
    their snapshots, history and share grants are deleted immediately. This rule is applied in
    one datastore lock so a concurrent share cannot outlive the account.
    """
    user_id = normalize_user_id(user_id)
    transfer_to = normalize_user_id(transfer_to)
    user = get_user(datastore, user_id)
    if not user:
        raise KeyError("User not found")
    if transfer_to and not get_user(datastore, transfer_to):
        raise ValueError("Transfer recipient not found")
    if user.get("role") == ADMIN_ROLE and sum(1 for item in get_users(datastore).values()
                                             if item.get("role") == ADMIN_ROLE and item.get("active")) == 1:
        raise ValueError("Cannot delete the last administrator")

    deleted_uuids = []
    with datastore.lock:
        owned = list(datastore.data.get("user_watch_index", {}).get(user_id, set()))
        if transfer_to:
            for watch_uuid in owned:
                assign_watch_owner(datastore, watch_uuid, transfer_to)
            for events in datastore.data.get("watch_share_events", {}).values():
                for event in events:
                    if event.get("owner_id") == user_id:
                        event["owner_id"] = transfer_to
        else:
            for watch_uuid in owned:
                datastore.delete(watch_uuid, commit_changes=False)
                deleted_uuids.append(watch_uuid)

        _remove_deleted_user_share_state(datastore, user_id, owned, bool(transfer_to))
        datastore.data.get("users", {}).pop(user_id, None)
        datastore.commit()
    return deleted_uuids


def bootstrap_admin_from_environment(datastore) -> None:
    user_id = normalize_user_id(os.getenv("ADMIN_USERNAME"))
    password = os.getenv("ADMIN_PASSWORD")
    if not user_id or not password or get_user(datastore, user_id):
        return
    create_user(datastore, user_id, password, ADMIN_ROLE)

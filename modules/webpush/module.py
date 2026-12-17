"""fork: Web Push for Check-ins (not upstream). A scheduled job's result, failure, skipped run
or request for the user's OK reaches the browsers and installed apps where the user turned
notifications on, even with OpenLumara closed.

- The server's VAPID key pair is one file, data/webpush_vapid.json. Only the public key ever
  reaches a browser.
- Each user's subscriptions are data/{user}/webpush_subscriptions.json, built by hand (never
  user_storage(): new users must not be seeded with someone else's devices).
- A notification shows the job's title and its status only, never what the run found: it
  shows on the lock screen. Its click opens the job's chat (core's sw.js handlers).
- A subscription goes when its push service says it's gone (404 or 410), when the user turns
  notifications off in that browser, and with the user's data folder.
- Pushes only go to the browser push services below, never to an address a user makes up.
"""
import asyncio
import base64
import hashlib
import json
import os
import time
import urllib.parse

import core
import channels.webui.api as webui

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from py_vapid import Vapid
from pywebpush import WebPushException, webpush

VAPID_FILE = "webpush_vapid.json"
SUBSCRIPTIONS = "webpush_subscriptions"
# a user's browsers and devices; the oldest goes when there'd be more
MAX_SUBSCRIPTIONS = 20
# how long a push service keeps trying a device that's offline
TTL_SECONDS = 24 * 3600
# the browsers' push services (Chrome and Edge's FCM, Firefox's autopush, Apple's, Windows')
PUSH_HOSTS = ("fcm.googleapis.com", "android.googleapis.com", "updates.push.services.mozilla.com",
              "push.services.mozilla.com", "web.push.apple.com")
PUSH_HOST_SUFFIXES = (".push.apple.com", ".notify.windows.com", ".push.services.mozilla.com")
# what a notification says for each status (only this and the job's title are sent)
STATUS_TEXT = {
    "done": "New result",
    "error": "Failed",
    "skipped": "Skipped: it missed its time",
    "needs approval": "Needs your OK",
    # replaces the "Needs your OK" one on the lock screen (same run, same tag)
    "expired": "Nobody answered in time: it didn't run",
}


def push_host_allowed(endpoint) -> bool:
    """whether a subscription's endpoint is a browser push service over https"""
    try:
        parts = urllib.parse.urlsplit(str(endpoint or ""))
        port = parts.port   # raises on a port that isn't a number
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not host or parts.username or parts.password:
        return False
    if port not in (None, 443):
        return False
    return host in PUSH_HOSTS or host.endswith(PUSH_HOST_SUFFIXES)


def _b64url_bytes(value, size=None):
    """the bytes of a base64url value (with or without padding), or None"""
    if not isinstance(value, str) or not value or len(value) > 200:
        return None
    try:
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (ValueError, TypeError):
        return None
    return raw if size is None or len(raw) == size else None


def clean_subscription(subscription):
    """a browser's PushSubscription.toJSON(), checked: {"endpoint", "keys": {"p256dh",
    "auth"}}, or None"""
    if not isinstance(subscription, dict):
        return None
    endpoint = subscription.get("endpoint")
    keys = subscription.get("keys")
    if not isinstance(endpoint, str) or len(endpoint) > 2048 or not push_host_allowed(endpoint):
        return None
    if not isinstance(keys, dict):
        return None
    p256dh, auth = keys.get("p256dh"), keys.get("auth")
    # an uncompressed P-256 point, and a 16-byte secret
    point = _b64url_bytes(p256dh, 65)
    if point is None or point[0] != 4 or _b64url_bytes(auth, 16) is None:
        return None
    return {"endpoint": endpoint, "keys": {"p256dh": p256dh, "auth": auth}}


def subscription_id(endpoint) -> str:
    return hashlib.sha256(str(endpoint).encode("utf-8")).hexdigest()[:24]


class Webpush(core.module.Module):
    """
    Sends Check-ins notifications to people's phones and computers, even when OpenLumara isn't
    open: a result, a failed or skipped run, and a request for their OK. Each person turns
    notifications on in the Check-ins tab, in each browser or installed app they use (on an
    iPhone or iPad, the app has to be added to the Home Screen first). A notification shows
    the check-in's name and whether it has a result, never what it found.
    """

    dependencies = ["pywebpush>=2.0,<3"]

    settings = {
        "contact": {
            "type": "text",
            "default": "",
            "description": (
                "How push services can reach whoever runs this server, if a server's pushes cause "
                "trouble: `mailto:you@example.com` or an https address. Empty uses this server's own "
                "address (as the browser saw it)."
            ),
        },
    }

    async def on_ready(self):
        self._subscriptions = {}   # user -> StorageDict(SUBSCRIPTIONS)
        self._vapid = None

    # -------------------------
    #   KEYS AND STORES
    # -------------------------

    def _vapid_keys(self) -> dict:
        """the server's VAPID key pair ({"private_pem", "public_key"}), made on first use"""
        if self._vapid is not None:
            return self._vapid
        path = os.path.join(core.get_data_path(user=""), VAPID_FILE)
        try:
            with open(path, encoding="utf-8") as f:
                stored = json.load(f)
            if stored.get("private_pem") and stored.get("public_key"):
                self._vapid = stored
                return stored
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            # never replace a key pair that's there but unreadable: every subscription uses it
            raise RuntimeError(f"couldn't read {VAPID_FILE}: {e}") from e
        key = ec.generate_private_key(ec.SECP256R1())
        public = key.public_key().public_bytes(serialization.Encoding.X962,
                                               serialization.PublicFormat.UncompressedPoint)
        stored = {
            "private_pem": key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                             serialization.NoEncryption()).decode("ascii"),
            "public_key": base64.urlsafe_b64encode(public).rstrip(b"=").decode("ascii"),
            "created": time.time(),
        }
        core.storage.atomic_write(path, json.dumps(stored))
        self._vapid = stored
        self.log("webpush", "made the server's Web Push key pair")
        return stored

    def _store(self, owner):
        owner = owner or None
        if owner not in self._subscriptions:
            token = core.current_user.set(owner)
            try:
                self._subscriptions[owner] = core.storage.StorageDict(SUBSCRIPTIONS, "json",
                                                                      path=core.get_data_path())
            finally:
                core.current_user.reset(token)
        return self._subscriptions[owner]

    def _owner(self):
        return core.current_user.get() or None

    async def on_user_deleted(self, username: str):
        # the subscriptions went with the user's data folder
        self._subscriptions.pop(username, None)
        await super().on_user_deleted(username)

    # -------------------------
    #   ROUTES (/api/ext/webpush/...)
    # -------------------------

    @webui.route("status")
    async def _route_status(self, body=None, query=None):
        """the public key to subscribe with, and whether this browser's subscription
        (?endpoint=) is saved for the user"""
        endpoint = str((query or {}).get("endpoint") or "")
        store = self._store(self._owner())
        return {"public_key": self._vapid_keys()["public_key"],
                "subscribed": bool(endpoint) and subscription_id(endpoint) in store,
                "devices": len(store)}

    @webui.route("subscribe", method="POST")
    async def _route_subscribe(self, body=None, query=None):
        """saves this browser's subscription for the logged-in user ({"subscription",
        "origin"})"""
        body = body or {}
        subscription = clean_subscription(body.get("subscription"))
        if subscription is None:
            return self.result("That isn't a push subscription from a browser's push service.", success=False)
        origin = str(body.get("origin") or "")
        try:
            parts = urllib.parse.urlsplit(origin) if len(origin) < 300 else None
        except ValueError:
            parts = None
        store = self._store(self._owner())
        sid = subscription_id(subscription["endpoint"])
        store[sid] = {**subscription, "origin": origin if parts and parts.scheme in ("http", "https") else "",
                      "created": (store.get(sid) or {}).get("created") or time.time()}
        while len(store) > MAX_SUBSCRIPTIONS:
            oldest = min(store, key=lambda key: store[key].get("created") or 0)
            store.pop(oldest)
        store.save()
        return {"subscribed": True, "devices": len(store)}

    @webui.route("remove", method="POST")
    async def _route_remove(self, body=None, query=None):
        """forgets this browser's subscription ({"endpoint"}): the user turned it off"""
        store = self._store(self._owner())
        if store.pop(subscription_id(str((body or {}).get("endpoint") or "")), None) is not None:
            store.save()
        return {"subscribed": False, "devices": len(store)}

    @webui.route("test", method="POST")
    async def _route_test(self, body=None, query=None):
        """sends a test notification to the user's own devices"""
        sent = await self._send(self._owner(), {"title": "OpenLumara", "body": "Notifications work.",
                                               "tag": "webpush-test", "chat_id": ""})
        return {"sent": sent}

    # -------------------------
    #   SENDING
    # -------------------------

    async def on_scheduled_result(self, owner, result: dict):
        status = result.get("status")
        if status not in STATUS_TEXT:
            return
        await self._send(owner, {
            "title": str(result.get("title") or "Check-in")[:120],
            "body": STATUS_TEXT[status],
            # the in-app notification for the same run has the same tag: one replaces the other
            "tag": str(result.get("run_id") or ""),
            "chat_id": str(result.get("chat_id") or ""),
        }, urgent=status == "needs approval")

    def _claims(self, subscription):
        contact = str(self.config.get("contact", "") or "").strip()
        if not (contact.startswith("mailto:") or contact.startswith("https://")):
            origin = subscription.get("origin") or ""
            contact = origin if origin.startswith("https://") else "mailto:webpush@openlumara.invalid"
        return {"sub": contact}

    async def _send(self, owner, payload: dict, urgent=False) -> int:
        """pushes payload to each of the owner's devices; returns how many took it. A device
        whose push service says it's gone (404, 410) is forgotten"""
        store = self._store(owner)
        if not store:
            return 0
        vapid = Vapid.from_pem(self._vapid_keys()["private_pem"].encode("ascii"))
        data = json.dumps(payload)
        gone = [sid for sid, saved in store.items() if clean_subscription(saved) is None]
        devices = [(sid, saved) for sid, saved in list(store.items()) if sid not in gone]

        async def push(sid, saved):
            """True if the device took it, False if not, None if it's gone"""
            subscription = clean_subscription(saved)
            try:
                await asyncio.to_thread(
                    webpush, subscription_info=subscription, data=data, vapid_private_key=vapid,
                    vapid_claims=self._claims(saved), ttl=TTL_SECONDS, timeout=15,
                    headers={"Urgency": "high" if urgent else "normal"})
                return True
            except Exception as e:
                code = getattr(getattr(e, "response", None), "status_code", None)
                if isinstance(e, WebPushException) and code in (404, 410):
                    return None
                # the endpoint is a secret address, and errors quote it: name the service
                # and the kind of error only
                host = urllib.parse.urlsplit(subscription["endpoint"]).hostname
                self.log("webpush", f"couldn't push to {owner or 'the user'} at {host}: "
                                    f"{code or type(e).__name__}")
                return False

        # every device at once: one slow push service mustn't hold up the others
        outcomes = await asyncio.gather(*(push(sid, saved) for sid, saved in devices))
        gone += [sid for (sid, _), took in zip(devices, outcomes) if took is None]
        sent = sum(1 for took in outcomes if took)
        if gone:
            for sid in gone:
                store.pop(sid, None)
            store.save()
        return sent

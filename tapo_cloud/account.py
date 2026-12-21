"""TP-Link cloud account calls (login, MFA) signed with a chosen app key pair.

getPushVC4TerminalMFA (ontapo, tplink_tpap, tapo-care-backup) is the *push* channel: it answers 0 and delivers to
a Tapo app bound to the account, so an account without one never gets a code (2026-11-25). The e-mail code comes
from getEmailVC4TerminalMFA and is checked with MFAType 2. Signature scheme as documented in ontapo/_crypto.py (Content-MD5, HMAC-SHA1 over md5/timestamp/nonce/path).
"""

import base64
import hashlib
import hmac
import json
import re
import uuid

MFA_PUSH, MFA_EMAIL = 1, 2  # supportedMFATypes; e-mail endpoint as in TA2k/ioBroker.tapo, igoriok/tapo-tools, t0mer/Atlantis
LOGIN_BASE = "https://n-wap.i.tplinkcloud.com"
APP_TYPE = "TP-Link_Tapo_Android"
APP_VERSION = "3.20.512"
# public app constants (TapoWebcam's KEYSETS, ontapo's _ALT_* pair)
KEYSETS = {
    "tapo": ("4d11b6b9d5ea4d19a829adbb9714b057", "6ed7d97f3e73467f8a5bab90b577ba4c"),
    "alt": ("e37525375f8845999bcc56d5e6faa76d", "314bc6700b3140ca80bc655e527cb062"),
}


def region_of(url):
    m = re.search(r"(?:^|[/.-])([a-z]+\d)-(?:wap|app-server|cipc)", url or "")
    return m.group(1) if m else None


class Account:
    def __init__(self, client, email, terminal_uuid=None, base=LOGIN_BASE, keys="tapo"):
        self.client, self.email, self.base, self.keys = client, email, base, keys
        self.terminal_uuid = terminal_uuid or uuid.uuid4().hex.upper()

    def _query(self):
        return {"appName": APP_TYPE, "appVer": APP_VERSION, "netType": "wifi", "termID": self.terminal_uuid,
                "ospf": "Android 15", "brand": "TPLINK", "locale": "en_US", "model": "Pixel", "termName": "Pixel",
                "termMeta": "Pixel"}

    async def post(self, path, body, base=None):
        ak, sk = KEYSETS[self.keys]
        raw = json.dumps(body, separators=(",", ":")).encode()
        md5 = base64.b64encode(hashlib.md5(raw).digest()).decode()
        nonce = str(uuid.uuid4())
        sig = hmac.new(sk.encode(), f"{md5}\n9999999999\n{nonce}\n{path}".encode(), hashlib.sha1).hexdigest()
        headers = {"Content-Type": "application/json;charset=UTF-8", "Content-MD5": md5,
                   "X-Authorization": f"Timestamp=9999999999, Nonce={nonce}, AccessKey={ak}, Signature={sig}",
                   "User-Agent": "okhttp/3.12.13"}
        resp = await self.client.post((base or self.base) + path, content=raw, params=self._query(), headers=headers)
        try:
            return resp.json()
        except ValueError:
            return {"error_code": f"http {resp.status_code}", "msg": resp.text[:200]}

    async def login(self, password):
        """Returns the login result; follows the region redirect once."""
        body = {"appType": APP_TYPE, "appVersion": APP_VERSION, "cloudPassword": password,
                "cloudUserName": self.email, "platform": "Android 15", "refreshTokenNeeded": True,
                "supportBindAccount": False, "terminalUUID": self.terminal_uuid, "terminalName": "Pixel",
                "terminalMeta": "Pixel"}
        data = await self.post("/api/v2/account/login", body)
        result = data.get("result") or {}
        other = (result.get("appServerUrlV2") or result.get("appServerUrl") or "").rstrip("/")
        if not result.get("token") and not result.get("MFAProcessId") and other and other != self.base:
            self.base = other
            data = await self.post("/api/v2/account/login", body)
            result = data.get("result") or {}
        return data, result

    async def request_code(self, password, mfa_type=MFA_EMAIL):
        """1 = push to a Tapo app bound to the account (nowhere to go without one), 2 = e-mail."""
        path = {MFA_PUSH: "/api/v2/account/getPushVC4TerminalMFA",
                MFA_EMAIL: "/api/v2/account/getEmailVC4TerminalMFA"}[mfa_type]
        return await self.post(path, {
            "appType": APP_TYPE, "cloudPassword": password, "cloudUserName": self.email, "locale": "en_US",
            "terminalUUID": self.terminal_uuid})

    async def check_code(self, code, process_id, mfa_type):
        return await self.post("/api/v2/account/checkMFACodeAndLogin", {
            "appType": APP_TYPE, "cloudUserName": self.email, "code": code, "MFAProcessId": process_id,
            "MFAType": mfa_type, "supportBindAccount": False, "terminalBindEnabled": True,
            "terminalUUID": self.terminal_uuid})

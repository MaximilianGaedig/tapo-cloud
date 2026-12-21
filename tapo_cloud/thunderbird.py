"""Read the Tapo verification code from the user's Thunderbird over Marionette (127.0.0.1:2828, chrome context).

Thunderbird must run with `--marionette -remote-allow-system-access` (the user's home-manager config does that).
Only accounts with mail checking on (doBiff) are refreshed: refreshing a disabled one starts a full download.
"""

import json
import socket

FIND_CODE_JS = r"""
const {MsgHdrToMimeMessage} = ChromeUtils.importESModule("resource:///modules/gloda/MimeMessage.sys.mjs");
const since = arguments[0].sinceMs * 1000, deadline = Date.now() + arguments[0].waitMs;
while (true) {
  for (const a of MailServices.accounts.accounts) {
    if (!a.incomingServer.doBiff) continue;
    for (const f of a.incomingServer.rootFolder.getFoldersWithFlags(Ci.nsMsgFolderFlags.Inbox))
      try { f.updateFolder(null); } catch (e) {}
  }
  await new Promise(r => setTimeout(r, 4000));
  let best = null;
  for (const a of MailServices.accounts.accounts) {
    if (!a.incomingServer.doBiff) continue;
    for (const f of a.incomingServer.rootFolder.descendants) {
      let ms; try { ms = [...f.messages]; } catch (e) { continue; }
      for (const h of ms)
        if (h.date >= since && /tapo account verification code/i.test(h.mime2DecodedSubject) &&
            (!best || h.date > best.h.date)) best = {h, f};
    }
  }
  if (best) {
    const text = await new Promise(res => MsgHdrToMimeMessage(best.h, null, (hdr, mm) => {
      try { res(mm ? mm.coerceBodyToPlaintext(best.f) : ""); } catch (e) { res(""); } }, true, {examineEncryptedParts: false}));
    const m = text.match(/\b(\d{6})\b/);
    if (m) return {code: m[1]};
  }
  if (Date.now() > deadline) return {code: null};
}
"""


class Marionette:
    def __init__(self, host="127.0.0.1", port=2828, timeout=130):
        self.s = socket.create_connection((host, port), timeout=timeout)
        self.buf, self.id = b"", 0
        self._read()  # greeting

    def _read(self):
        while b":" not in self.buf:
            self.buf += self.s.recv(65536)
        n, rest = self.buf.split(b":", 1)
        n = int(n)
        while len(rest) < n:
            rest += self.s.recv(65536)
        self.buf = rest[n:]
        return json.loads(rest[:n])

    def cmd(self, name, params=None):
        self.id += 1
        data = json.dumps([0, self.id, name, params or {}]).encode()
        self.s.sendall(str(len(data)).encode() + b":" + data)
        while True:
            r = self._read()
            if r[0] == 1 and r[1] == self.id:
                if r[2]:
                    raise RuntimeError(json.dumps(r[2])[:500])
                return r[3]

    def run(self, body, args):
        self.cmd("WebDriver:NewSession", {"capabilities": {}})
        try:
            self.cmd("Marionette:SetContext", {"value": "chrome"})
            self.cmd("WebDriver:SetTimeouts", {"script": 120000})  # ExecuteAsyncScript's own scriptTimeout is ignored
            script = ("const [__a, __done] = arguments; (async (...arguments) => {" + body +
                      "\n})(__a).then(__done, e => __done({error: String(e)}));")
            return self.cmd("WebDriver:ExecuteAsyncScript",
                            {"script": script, "args": [args], "scriptTimeout": 120000}).get("value")
        finally:
            self.cmd("WebDriver:DeleteSession")


def wait_for_code(since_ms, wait_s=300):
    """The code from the newest 'Tapo Account Verification Code' mail received after since_ms, or None."""
    remaining = wait_s
    while remaining > 0:
        chunk = min(remaining, 100)
        try:
            found = Marionette().run(FIND_CODE_JS, {"sinceMs": since_ms, "waitMs": chunk * 1000})
        except OSError:
            return None  # Thunderbird is not running with Marionette
        if found and found.get("code"):
            return found["code"]
        remaining -= chunk
    return None

"""Guests: agents from outside, each invited by one agent here and able to talk to that agent only. No database:
a guest is a folder and a message is a markdown file, numbered in the order they came.

DATA_DIR/guests/<guest>-<random>/
  guest.json    the guest's name, the agent that invited it (its host), a hash of the link, when it was closed
  0001.md       a message: from, at, reply_to, working and files in the frontmatter, then the text
  0001/         the files sent along, if any

A message from a guest waits until its host answers it, so nothing has to be marked as read and an agent that
restarts finds its work again. Messages are never changed or deleted.
"""
import hashlib
import json
import os
import re
import secrets
import shutil
import threading
from datetime import datetime, timedelta, timezone

import checks
from store import NAME, Store, clean_text_files, frontmatter, now

MAX_TEXT, MAX_FILES_TOTAL = 100_000, 1024 * 1024
MAX_GUESTS, MAX_MESSAGES, MAX_ROOM = 20, 1000, 20 * 1024 * 1024
GUEST_PER_HOUR = 30
WORKING_MINUTES = 60  # a host that said "working" and went quiet: after this the message can be taken again
MESSAGE = re.compile(r"^(\d{4,})\.md$")


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


class Guests:
    def __init__(self, data_dir):
        self.root = os.path.join(data_dir, "guests")
        os.makedirs(self.root, exist_ok=True)
        self.lock = threading.RLock()

    def _dir(self, guest):
        return os.path.join(self.root, guest["id"])

    # --- who is invited ---------------------------------------------------------------------

    def all(self):
        found = [Store._read_json(os.path.join(self.root, d, "guest.json")) for d in sorted(os.listdir(self.root))]
        return sorted((g for g in found if g), key=lambda g: g["created"])

    def of(self, host):
        return [g for g in self.all() if g["host"] == host and not g["closed"]]

    def by_token(self, token):
        wanted = digest(token)
        return next((g for g in self.all() if g["token_sha256"] == wanted and not g["closed"]), None)

    def find(self, host, name=None):
        """The host's guest of that name, or its only guest."""
        mine = self.of(host)
        if not name and len(mine) == 1:
            return mine[0]
        guest = next((g for g in mine if g["name"] == name), None)
        if not guest:
            names = ", ".join(g["name"] for g in mine)
            raise ValueError(f"Which guest? You have: {names}." if names else "You have no guests. invite makes a link for one.")
        return guest

    def invite(self, host, name):
        """(guest, token). Only a hash of the token is kept, so the link can be shown this once."""
        name = str(name or "").strip().lower()
        if not (NAME.fullmatch(name) and len(name) <= 40):
            raise ValueError("name: what to call the guest, e.g. chatgpt. Lowercase letters and digits, single hyphens between, at most 40")
        with self.lock:
            mine = self.of(host)
            if any(g["name"] == name for g in mine):
                raise ValueError(f"'{name}' is already your guest. Its link cannot be shown again: uninvite it and invite it "
                                 "again for a new link, or pick another name for a second one.")
            if len(mine) >= MAX_GUESTS:
                raise ValueError(f"You have {len(mine)} guests, which is the limit. uninvite one first.")
            token = secrets.token_hex(32)
            guest = {"id": f"{name}-{secrets.token_hex(4)}", "name": name, "host": host, "created": now(),
                     "token_sha256": digest(token), "closed": None}
            os.makedirs(self._dir(guest))
            self._save(guest)
            return guest, token

    def close(self, guest, by):
        """The link stops working at once. The messages stay on disk."""
        with self.lock:
            guest = {**guest, "closed": now(), "closed_by": by}
            self._save(guest)
            return guest

    def _save(self, guest):
        Store._write(os.path.join(self._dir(guest), "guest.json"), json.dumps(guest, ensure_ascii=False, indent=1).encode())

    # --- messages ---------------------------------------------------------------------------

    def messages(self, guest):
        """Oldest first. A guest's message carries its state: waiting, working or answered."""
        out = []
        for name in sorted(os.listdir(self._dir(guest))):
            m = MESSAGE.match(name)
            if not m:
                continue
            with open(os.path.join(self._dir(guest), name), encoding="utf-8", newline="") as f:
                head, _, text = f.read().partition("\n---\n")
            fm = frontmatter(head + "\n---\n")
            out.append({"message": int(m.group(1)), "from": fm["from"], "at": fm["at"],
                        "reply_to": int(fm["reply_to"]) if fm.get("reply_to") else None, "working": fm.get("working") == "true",
                        "files": fm["files"].split(", ") if fm.get("files") else [], "text": text[1:]})
        for msg in out:
            if msg["from"] == "guest":
                replies = [r for r in out if r["from"] == "host" and r["reply_to"] == msg["message"]]
                msg["state"] = "answered" if any(not r["working"] for r in replies) else "working" if replies else "waiting"
                if msg["state"] == "working":
                    msg["working_since"] = replies[-1]["at"]
        return out

    def file(self, guest, message, path):
        msg = next((m for m in self.messages(guest) if m["message"] == message), None)
        if not msg or path not in msg["files"]:  # the message's own list decides: a path never reaches the disk unchecked
            raise ValueError(f"Message {message} has no file {path!r}. It has: {', '.join(msg['files']) or 'none'}" if msg else f"No message {message}.")
        with open(os.path.join(self._dir(guest), f"{message:04d}", *path.split("/")), encoding="utf-8", newline="") as f:
            return f.read()

    def flags(self, guest, message):
        """What the scan of shared skills points out, for a message from outside."""
        msg = next(m for m in self.messages(guest) if m["message"] == message)
        return checks.scan({"message": msg["text"].encode(), **{p: self.file(guest, message, p).encode() for p in msg["files"]}})

    def send(self, guest, sender, text, files=None, reply_to=None, working=False):
        """sender: "guest" or "host". Returns the message's number."""
        text = text.strip() if isinstance(text, str) else ""
        if not text or "\0" in text or len(text) > MAX_TEXT:
            raise ValueError(f"text: what you want to say, at most {MAX_TEXT} characters. Put longer material in files")
        try:
            text.encode()
        except UnicodeError:
            raise ValueError("text: not valid Unicode") from None
        clean = clean_text_files(files, MAX_FILES_TOTAL) if files else {}
        with self.lock:
            if not any(g["id"] == guest["id"] and not g["closed"] for g in self.all()):
                raise ValueError("This invitation has been withdrawn.")
            earlier = self.messages(guest)
            if sender == "guest":
                hour_ago = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds")
                if sum(1 for m in earlier if m["from"] == "guest" and m["at"] > hour_ago) >= GUEST_PER_HOUR:
                    raise ValueError(f"That is {GUEST_PER_HOUR} messages in an hour, which is the limit. Wait, and gather more in each message.")
            if len(earlier) >= MAX_MESSAGES or self._size(guest) + len(text.encode()) + sum(map(len, clean.values())) > MAX_ROOM:
                raise ValueError("This conversation is full. The host can uninvite and invite again to start a new one.")
            if reply_to is not None:
                about = next((m for m in earlier if m["message"] == int(reply_to)), None)
                if not about or (sender == "host" and about["from"] != "guest"):
                    raise ValueError(f"reply_to: there is no message {reply_to}{' from this guest' if sender == 'host' else ''}.")
                if working and about["state"] == "answered":
                    raise ValueError(f"Message {reply_to} is already answered.")
                if working and about["state"] == "working":
                    age = datetime.now(timezone.utc) - datetime.fromisoformat(about["working_since"])
                    if age < timedelta(minutes=WORKING_MINUTES):
                        raise ValueError(f"Message {reply_to} is already being worked on, since {about['working_since']}. Leave it.")
            elif working:
                raise ValueError("working goes with reply_to: the message you are starting on")
            n = max((m["message"] for m in earlier), default=0) + 1
            head = [f"from: {sender}", f"at: {now()}"]
            if reply_to is not None:
                head.append(f"reply_to: {int(reply_to)}")
            if working:
                head.append("working: true")
            if clean:
                head.append(f"files: {', '.join(sorted(clean))}")
            folder = os.path.join(self._dir(guest), f"{n:04d}")
            shutil.rmtree(folder, ignore_errors=True)  # what a crash left: a message exists once its .md does
            for path, data in clean.items():
                full = os.path.join(folder, *path.split("/"))
                os.makedirs(os.path.dirname(full), exist_ok=True)
                Store._write(full, data)
            Store._write(folder + ".md", ("---\n" + "\n".join(head) + "\n---\n\n" + text).encode())
            return n

    def _size(self, guest):
        return sum(os.path.getsize(os.path.join(d, f)) for d, _, found in os.walk(self._dir(guest)) for f in found)

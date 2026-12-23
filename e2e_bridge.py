"""E2E encrypted queries and order challenges, bot side (issue #4).

The crypto, framing and pacing live in the shared irc-olm package
(github.com/vjt/irc-olm); the protocol is grappa-irc issue 2430. This module
maps it onto bot.py: what reaches the event stream, under which trust verdict,
and when an order needs a CHAL first.

Keys are PINNED, never learned: the operator pastes each peer's master key
into the pins file (BOT_E2E_PINS, one `<nick> <key>` per line) and the bot
talks E2E only to those keys. Wire v2 (grappa-irc 2430) gives every user one
master Ed25519 key per network, which vouches for the user's devices (1 to
4): one pin covers all of them, and irc-olm sends each message to every
device the master trusts. An unknown key gets silence. There is no SAS and
no confirm command on a bot; rotating a key means re-pasting it, and the file
is reloaded when it changes. The bot only READS the pins file: the operator
makes it root-owned (or denies it to the bot's Claude session), and the bot
says so (E2E_PINS_WRITABLE) when it could write it.

Trust is one of two rules, picked by whether the nick has a pinned key:

  * Without one, layer 1, exactly as before: the nick is in bot.trust, the
    host matches its glob, and 307/330 says it is identified.
  * With one, the key REPLACES layer 1: the host, bot.trust and services
    count for nothing either way, so a pinned user is trusted on a network
    without services and a squatter on the nick is not, whatever its host.
    In the encrypted query the session authenticates the key. Outside it, a
    line addressed to the bot (its nick as a word) or a plaintext PM is held,
    a CHAL goes out over the session, and the line is released as TRUSTED
    only on a matching ACK within 15 s. Anything else from that nick in plain
    text is UNTRUSTED (no downgrade).
  * A different key on a pinned nick is an alarm (E2E_KEY_ALARM), and what it
    says never reaches the stream. So is a pinned key speaking under a nick
    pinned to another key.

Log hygiene: decrypted text appears ONLY as the BODY of the MSG event on
stdout. bot.log gets the ciphertext lines plus `E2E MSG from X (n bytes)`, and
what we send encrypted is a SENT event with its length alone.
"""

from __future__ import annotations

import os
import re
import threading
import time
from collections import OrderedDict, deque
from typing import Callable, NamedTuple

from irc_olm import framing
from irc_olm.challenge import CHALLENGE_TTL
from irc_olm.engine import (SENT_MAX, AckOk, AckRejected, ChallengeExpired, Dropped, KeyAlarm,
                            Received, Rekeying, Replayed, SendFailed, SendQueued, Undecryptable)
from irc_olm.pins import PinsError, load_pins, pins_writable

# How long a conversation stays "encrypted" for replies after the last
# encrypted DM, so a SAY to that nick goes out encrypted too.
REPLY_MODE_TTL = 3600.0


class _Order(NamedTuple):
    """A plaintext order that waits for its challenge."""
    nick: str
    prefix: str
    target: str
    line: str
    done: Callable[[bool], None]
    until: float        # its author's client remembers the line for so long


def _one_line(text: str) -> str:
    """Decrypted text as an event's BODY. Unlike an IRC line it can have line
    breaks of its own: escaped here, so that a multi-line message keeps its
    lines, with `\\\\` for a backslash, the escapes ESAY decodes
    (claude-ircbot#8). Whatever else is not text, emit() escapes."""
    return text.replace("\\", "\\\\").replace("\r", "\\r").replace("\n", "\\n")


class PinsFile:
    """The operator's pins file. Read, never written; reloaded on change.

    `keys` is what it says, nick -> Ed25519 key: "the key pinned to
    this nick" for the bridge. engine.pinned() is NOT that: past the
    configured nicks it answers for wherever a pinned key last spoke (irc-olm
    keeps it to route replies to a renamed peer, in the state file), and a
    routing hint must never decide whose words a message is."""

    def __init__(self, path: str, emit):
        self.path = path
        self._emit = emit
        self._sig = None
        self._error = None
        self.keys: dict[str, str] = {}

    def _stat(self):
        st = os.stat(self.path)
        return (st.st_ino, st.st_mtime_ns, st.st_size)

    def load(self) -> dict[str, str]:
        """The first load, at startup: a missing or broken file raises."""
        self._sig = self._stat()
        pins = self._read()
        self._loaded(pins)
        return pins

    def _read(self) -> dict[str, str]:
        try:
            return load_pins(self.path)
        except UnicodeDecodeError as e:
            # A PinsError like any broken file, without the repr that quotes
            # the whole file.
            raise PinsError(f"{self.path}: not UTF-8 (byte {e.start})") from None

    def reload_if_changed(self) -> dict[str, str] | None:
        """The new pins when the file changed and parses, else None. A broken
        or missing file keeps the pins already loaded, and says so once."""
        try:
            sig = self._stat()
            if sig == self._sig:
                return None
            self._sig = sig
            pins = self._read()
        except (OSError, PinsError) as e:
            if str(e) != self._error:
                self._error = str(e)
                self._emit("E2E_PINS_ERROR", f"PATH={self.path}", f"WHY={e}", "kept=previous")
            return None
        self._error = None
        self._loaded(pins)
        return pins

    def _loaded(self, pins: dict[str, str]) -> None:
        self.keys = pins
        self._emit("E2E_PINS_LOADED", f"N={len(pins)}")
        if pins_writable(self.path):
            self._emit("E2E_PINS_WRITABLE", f"PATH={self.path}",
                       "the operator must make it root-owned or deny it to the bot's Claude")


class Bridge:
    def __init__(self, engine, *, own_nick, pins, submit, room, emit, log, off_list, fold,
                 channel_of, clock=time.monotonic):
        self.engine = engine
        self.own_nick = own_nick
        self._pins = pins                # PinsFile
        # (outbound pairs, urgent msgid -> ttl, reactive msgids) -> refused
        # (nick, msgid), paced
        self._submit = submit
        self._room = room                # nick -> whether the pacer can take a text message
        self._emit = emit
        self._log = log                  # (direction, line, origin)
        self._off_list = off_list        # (nick, host) -> why bot.trust does not cover it, or None
        self._fold = fold                # a nick as a key, by the server's casemapping
        self._channel_of = channel_of    # target -> the channel it reaches, "" for a query
        self._clock = clock
        self._lock = threading.RLock()
        self.network_token = ""          # 005 NETWORK=, the CHAL `network` field
        self._held: dict[str, object] = {}  # nonce -> what to call with whether it was confirmed
        # Folded nick -> its orders not challenged yet, oldest first, and the
        # msgids of its challenge the pacer has and has not begun to write.
        self._waiting: dict[str, deque] = {}
        self._unsent: dict[str, set[str]] = {}
        self._reply_mode: dict[str, float] = {}
        # The text messages handed to the pacer (msgids): the only ones whose
        # loss after queueing is a lost reply. As many as the engine keeps
        # plaintexts for.
        self._text: OrderedDict[str, None] = OrderedDict()
        self._hosts: dict[str, str] = {}
        self._set_own_nick(own_nick)

    def _set_own_nick(self, nick: str) -> None:
        """The nick a line must name to be addressed to us, and the TO= of an
        encrypted DM."""
        self.own_nick = nick
        self._addressed = re.compile(
            r"(?<![A-Za-z0-9\[\]\\`^{}|_-])" + re.escape(nick) + r"(?![A-Za-z0-9\[\]\\`^{}|_-])",
            re.IGNORECASE)

    @staticmethod
    def is_e2e(body: str) -> bool:
        """Any PRIVMSG body that claims to be E2E, well-formed or not."""
        return framing.is_e2e(body)

    # --- server facts ------------------------------------------------------------

    def on_isupport(self, tokens: list[str]) -> None:
        for tok in tokens:
            key, _, value = tok.partition("=")
            if key == "NETWORK" and value:
                self.network_token = value
            elif key == "LINELEN" and value.isdigit():
                self.engine.linelen = int(value)

    def on_own_mask(self, mask: str) -> None:
        self.engine.set_own_mask(mask)

    def on_own_nick(self, nick: str) -> None:
        """Our own NICK change: the receivers now see a different mask, and
        an order now names the new nick."""
        with self._lock:
            self._set_own_nick(nick)
            self.engine.nick = nick
            mask = self.engine.own_mask
            if mask and "!" in mask:
                self.engine.set_own_mask(nick + mask[mask.index("!"):])

    # --- inbound E2E ---------------------------------------------------------------

    def on_e2e_line(self, nick: str, host: str, target: str, body: str) -> None:
        """A PRIVMSG body framing.is_e2e() recognised. Never a plaintext path."""
        if self._channel_of(target):
            self._emit("E2E_DROPPED", f"FROM={nick}", f"HOST={host}", f"TO={target}",
                       "REASON=channel")
            return
        if self._pinned_key(nick) is None:
            # Layer 1 is the gate for a nick without a pin (read again under
            # the lock below). A pinned nick's gate is its key: the engine
            # answers whoever holds it, and raises an alarm at any other key.
            why = self._off_list(nick, host)
            if why:
                # Strangers get nothing: no keys, no rebound (same gate as DMs).
                self._emit("E2E_BLOCKED", f"WHY={why}", f"FROM={nick}", f"HOST={host}",
                           f"LEN={len(body)}")
                return
        with self._lock:
            frag = framing.parse(body)
            if self._pinned_key(nick) is None and (frag is None or frag.verb != "NACK"):
                # The bot sends E2E to no such nick, so it expects nothing from
                # one but a NACK: a peer that renamed after we wrote to it, which
                # the engine reports (nack-from-another-nick) and never answers.
                # Anything else, handed to the engine, would move irc-olm's
                # routing hint (a pinned key speaking from here), and a KEYREQ
                # would then get keys.
                self._emit("E2E_DROPPED", f"FROM={nick}", f"HOST={host}", "REASON=unpinned-nick")
                return
            self._hosts[self._fold(nick)] = host
            self.dispatch(self.engine.receive(nick, body))

    # --- plaintext orders ------------------------------------------------------

    def gate_plaintext(self, nick: str, prefix: str, target: str, line: str, *, order: bool,
                       done) -> str | None:
        """Called for every plaintext line, before layer 1 is consulted.

        Returns None when the nick has no pinned key (layer 1 decides),
        "held" when the line waits for an ACK (`done` is called then, with
        whether it came), "unchallenged" when plain text is all it is, which
        never counts for a pinned nick. `order`: the line is one its author's
        client can confirm, a PRIVMSG."""
        with self._lock:
            if self._pinned_key(nick) is None:
                return None
            if (not order or self.engine.pinned(nick) is None
                    or self._channel_of(target) and not self._addressed.search(line)):
                return "unchallenged"
            key = self._fold(nick)
            self._waiting.setdefault(key, deque()).append(
                _Order(nick, prefix, target, line, done, self._clock() + CHALLENGE_TTL))
            self._challenge_next(key)
            self._emit("ORDER_HELD", f"FROM={nick}", f"HOST={prefix.rpartition('@')[2]}",
                       f"TO={target}", f"LEN={len(line)}")
            return "held"

    def _challenge_next(self, key: str) -> None:
        """Challenge the oldest order waiting under `key`, unless the pacer still
        has one of its challenges to begin. Encrypting moves the Olm session on,
        and a challenge that then expires in the pacer's queue leaves its
        receiver a key to skip, of which a session bears so many: a nick's
        lines, however many, cost it no more than what is really sent."""
        waiting = self._waiting.get(key)
        while waiting and waiting[0].until < self._clock():
            waiting.popleft().done(False)
        if not waiting:
            self._waiting.pop(key, None)
        elif key not in self._unsent:
            order = waiting.popleft()
            if self._pinned_key(order.nick) is None or self.engine.pinned(order.nick) is None:
                order.done(False)       # unpinned while it waited
                return
            ch, res = self.engine.challenge(
                order.nick, network=self.network_token, channel=order.target,
                sender_mask=order.prefix, line=order.line.encode("utf-8"))
            self._held[ch.nonce] = order.done
            if res.urgent:
                self._unsent[key] = set(res.urgent)
            try:
                self.dispatch(res)
            except Exception as e:
                # The CHAL could not be handed over (a dead pacer). The line
                # still ends once, when its challenge expires (no-ack); raising
                # would make the caller end it a second time.
                self._unsent.pop(key, None)
                self._emit("ERROR", "chal-send-fail", f"FROM={order.nick}", repr(e))

    def _begun(self, msgid: str | None) -> None:
        """The pacer has begun to write `msgid`, or never will."""
        for key, msgids in list(self._unsent.items()):
            msgids.discard(msgid)
            if not msgids:
                del self._unsent[key]

    def on_written(self, body: str) -> None:
        """The pacer's writer wrote a line (on the pacer's thread)."""
        with self._lock:
            self._begun(getattr(framing.parse(body), "msgid", None))

    def trusted_in_plain(self, nick: str) -> None:
        """bot.py released a plaintext PM as TRUSTED, by layer 1 or confirmed:
        the conversation is in plain text, and so is the reply. One that is
        not trusted changes nothing, or holding the nick would be enough to
        turn the reply to the real user into plain text."""
        with self._lock:
            self._reply_mode.pop(self._fold(nick), None)

    # --- outbound ------------------------------------------------------------------

    def _pinned_key(self, nick: str) -> str | None:
        return next((key for pinned, key in self._pins.keys.items()
                     if self._fold(pinned) == self._fold(nick)), None)

    def wants_encryption(self, nick: str) -> bool:
        with self._lock:
            at = self._reply_mode.get(self._fold(nick))
            return at is not None and self._clock() - at < REPLY_MODE_TTL

    def send_text(self, nick: str, text: str, *, action: bool, origin) -> None:
        with self._lock:
            if self._pinned_key(nick) is None:
                # E2E goes only to a nick the operator pinned, never to where
                # irc-olm last heard a pinned key (engine.pinned's hint).
                self._emit("E2E_SEND_FAILED", f"TO={nick}", "REASON=unpinned-nick", "LOST=1")
                return
            if not self._room(nick):
                # Asked first: a message the pacer refuses was encrypted all
                # the same, and the receiver would skip its key.
                self._emit("E2E_SEND_FAILED", f"TO={nick}", "REASON=pacer-full", "LOST=1")
                return
            res = self.engine.send(nick, {"t": "action" if action else "text", "body": text})
            # bot.log says what became of it, never the text.
            line = f"E2E {'ACT' if action else 'MSG'} to {nick} ({len(text.encode())} bytes)"
            if self.dispatch(res):
                self._log(">", line, origin)
            elif any(isinstance(e, SendQueued) for e in res.events):
                self._log(">", f"{line} queued for keys", origin)
            else:
                return
            self._emit("SENT", "ENCRYPTED=1", f"TO={nick}", f"LEN={len(text)}")

    # --- time ------------------------------------------------------------------------

    def tick(self) -> None:
        """About once a second: pins reload, the orders still to challenge,
        challenge expiry, engine upkeep."""
        with self._lock:
            pins = self._pins.reload_if_changed()
            if pins is not None:
                self.engine.set_pins(pins)
            for key in list(self._waiting):
                self._challenge_next(key)
            self.dispatch(self.engine.tick())

    # --- events ------------------------------------------------------------------------

    def dispatch(self, result) -> set[str]:
        """Hand an engine Result to the pacer and its events to the stream.
        Returns the msgids of the text messages the pacer took. Under the
        lock throughout: on_lost, on the pacer's thread, may come for a
        message before it is recorded as text below."""
        with self._lock:
            refused = (self._submit(result.outbound, result.urgent, result.reactive)
                       if result.outbound else [])
            # Never left: no NACK can come for them, and each is a message lost.
            # A refused challenge is not: its order ends as an unanswered one.
            # Nor is a refused device list: it holds no reply.
            self.engine.discard([msgid for _, msgid in refused])
            for nick, msgid in refused:
                self._begun(msgid)
                if msgid not in result.urgent and msgid not in result.reactive:
                    self._emit("E2E_SEND_FAILED", f"TO={nick}", "REASON=pacer-full", "LOST=1")
            # Everything but text is urgent (KEYREQ, KEYS, NACK, CHAL and ACK)
            # or reactive (a device list asked for, or sent on request).
            taken = ({framing.parse(body).msgid for _, body in result.outbound}
                     - result.urgent.keys() - result.reactive
                     - {msgid for _, msgid in refused})
            for msgid in taken:
                self._text[msgid] = None
            while len(self._text) > SENT_MAX:
                self._text.popitem(last=False)
            for e in result.events:
                self._on_event(e)
            return taken

    def on_lost(self, nick: str, msgid: str | None, reason: str) -> None:
        """irc-olm PacedSender's on_lost, on the pacer's thread: a message
        lost after it was queued. "late" is a challenge that could no longer
        be answered in time (its order ends as an unanswered one, like any
        expired challenge); "send-failed" is a message a line of which failed
        to write, the rest dropped. Only a text message is a lost reply: a
        KEYREQ, KEYS or NACK is the protocol's to recover (or the engine
        reports what it cost), a CHAL ends as an unanswered order."""
        with self._lock:
            self._begun(msgid)
            if msgid is not None:
                self.engine.discard([msgid])
            if msgid in self._text:
                del self._text[msgid]
                self._emit("E2E_SEND_FAILED", f"TO={nick}", f"REASON={reason}", "LOST=1")

    def _on_event(self, e) -> None:
        if isinstance(e, Received):
            self._on_received(e)
        elif isinstance(e, AckOk):
            self._release(e.challenge.nonce, True)
        elif isinstance(e, ChallengeExpired):
            self._release(e.challenge.nonce, False)
        elif isinstance(e, AckRejected):
            self._emit("ORDER_ACK_REJECTED", f"FROM={e.nick}", f"REASON={e.reason}")
        elif isinstance(e, KeyAlarm):
            self._emit("E2E_KEY_ALARM", f"FROM={e.nick}", f"HOST={self._hosts.get(self._fold(e.nick), '')}",
                       f"PINNED={e.pinned}", f"PRESENTED={e.presented}")
        elif isinstance(e, Replayed):
            self._emit("E2E_REPLAYED", f"FROM={e.nick}")
        elif isinstance(e, Undecryptable):
            self._emit("E2E_UNDECRYPTABLE", f"FROM={e.nick}", f"REASON={e.reason}")
        elif isinstance(e, Rekeying):
            self._emit("E2E_REKEY", f"FROM={e.nick}")
        elif isinstance(e, SendFailed):
            self._emit("E2E_SEND_FAILED", f"TO={e.nick}", f"REASON={e.reason}", f"LOST={e.lost}")
        elif isinstance(e, Dropped):
            self._emit("E2E_DROPPED", f"FROM={e.nick}", f"REASON={e.reason}")

    def _on_received(self, e: Received) -> None:
        kind = e.inner.get("t")
        body = e.inner.get("body")
        if kind not in ("text", "action") or not isinstance(body, str):
            return  # chal / unknown: nothing for the stream
        body = _one_line(body)
        nick, host = e.nick, self._hosts.get(self._fold(e.nick), "")
        self._log("*", f"E2E MSG from {nick} ({len(body.encode(errors='replace'))} bytes)", None)
        pinned = self._pinned_key(nick)
        if pinned != e.peer.master:
            # A pinned key, but not this nick's: not this nick speaking.
            if pinned is not None:
                # Under a nick pinned to another key: an impersonation, which
                # is what the alarm is for. (Under a nick with no pin it is a
                # renamed peer at most, and layer 1 is that nick's.)
                self._emit("E2E_KEY_ALARM", f"FROM={nick}", f"HOST={host}", f"PINNED={pinned}",
                           f"PRESENTED={e.peer.master}")
            self._emit("E2E_DROPPED", f"FROM={nick}", f"HOST={host}", "REASON=not-the-pinned-key",
                       f"LEN={len(body)}")
            return
        # The pinned key, under its own nick: that is the proof, and layer 1
        # (host, bot.trust, services) has no say.
        extra = ["ENCRYPTED=1"] + (["ACTION=1"] if kind == "action" else [])
        self._reply_mode[self._fold(nick)] = self._clock()
        self._emit("MSG", "TRUSTED", *extra, f"FROM={nick}", f"HOST={host}",
                   f"TO={self.own_nick}", f"BODY={body}")

    def _release(self, nonce: str, confirmed: bool) -> None:
        done = self._held.pop(nonce, None)
        if done:
            done(confirmed)

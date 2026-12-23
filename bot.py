#!/usr/bin/env python3
"""
Minimal IRC bot bridging a claude-code conversation <-> an IRC network.

- TLS connect to $IRC_HOST:$IRC_PORT (6697 by default) as $IRC_NICK.
- Every line logged to ./bot.log (next to this script).
- Selected events emitted to stdout (one line each) so a Monitor sees them.
- Reads commands from FIFO ./bot.send:
    SAY <target> <text>     -> splits into safe PRIVMSGs
    ACT <target> <text>     -> CTCP ACTION
    NOTICE <target> <text>
    RAW <irc line>          -> send as-is
    JOIN <chan> / PART <chan> / WHOIS <nick> / QUIT [reason]
    DCC <nick> <file> [name] -> offer $BOT_DCC_DIR/<file> over DCC SEND (v4 if
                               BOT_DCC_BIND4 is set, else IPv6), announcing
                               [name] to the peer if given (else <file>)
    ESAY <nick> <text>      -> end-to-end encrypted query message to a nick
    EACT <nick> <text>         whose key is pinned (needs BOT_E2E_KEY, see
                               e2e_bridge.py; never to a channel). SAY/ACT to
                               a nick whose last DM was encrypted encrypt too.
                               In ESAY/EACT text `\\n` is a line break and
                               `\\\\` a backslash.

  Any verb may carry an origin tag as `VERB:<tag>` (e.g. `SAY:mysidecar`).
  The tag changes NOTHING on the wire — it is only stamped into bot.log,
  right after the direction marker, as `HH:MM:SS > [mysidecar] PRIVMSG ...`.
  It lets a log reader tell the agent's lines from those of the sidecars,
  plain deterministic programs that share this FIFO. Untagged lines keep
  the plain format, so readers that ignore tags are unaffected.

  The tag rides ON the line and never on a separate marker line: bot.py is
  threaded, and two concurrent sends could pair a marker with the wrong line.

  Every line, whoever asks for it, leaves one queue at the pace the server
  parses it (flood.py, BOT_FLOOD_MODEL), so a burst waits here instead of
  getting the bot disconnected for Excess Flood. A line still queued when the
  connection dies is reported (UNSENT), never dropped in silence.
"""
import base64
import fcntl
import fnmatch
import os
import random
import re
import socket
import ssl
import stat
import string
import sys
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import flood
from leak_guard import LeakGuard

# All configuration comes from the environment, so one checkout runs any number
# of instances (one process per network), each with its own nick / FIFO / logs
# / trust / startup. IRC_HOST and IRC_NICK have no default: they are required,
# and checked in check_config() at startup rather than here, because the tests
# import this module. The file paths default to files next to this script.
HERE = os.path.dirname(os.path.abspath(__file__))


def _cfg(key, default):
    return os.environ.get(key, default)


HOST = _cfg("IRC_HOST", "")
PORT = int(_cfg("IRC_PORT", "6697"))
NICK = _cfg("IRC_NICK", "")
IDENT = _cfg("IRC_IDENT", "claude")
REAL = _cfg("IRC_REAL", "github.com/vjt/claude-ircbot")

# Source address to bind before connecting. Empty = let the kernel pick. It
# exists because two bots can share a host and still need two different vhosts:
# where a network's vhost is the rDNS of the address we come from, the address
# IS the identity, and the host's default source would hand both bots the same
# one. Port stays 0 — we want the address, not a fixed port.
BIND = _cfg("IRC_BIND", "")

# TLS certificate verification. Default ON: most networks present a chain that
# validates against the system CA bundle, and a NickServ password crosses the
# link, so the default must stay strict.
#
# IRC_TLS_VERIFY=0 drops to CERT_NONE, for a network whose servers mostly
# present expired or self-signed certs, or a name that does not match the one
# we dial. Not with a NickServ password (check_config refuses), and only where
# orders count only end-to-end (ENCRYPTED=1 / CONFIRMED=1), which an attacker on
# the unverified TLS can read around, drop or delay but not forge.
TLS_VERIFY = _cfg("IRC_TLS_VERIFY", "1") not in ("0", "no", "off", "false")

# SASL PLAIN with NickServ's account (NICK as account, NICKSERV_PASS as
# password), done before registration completes. It exists for networks where
# the user cloak only lands once we are identified: identifying to NickServ
# after 001 shows the real host in the meantime. If SASL fails we QUIT instead
# of registering in clear, and systemd's backoff retries. Off by default: not
# every network's services support SASL.
SASL = _cfg("IRC_SASL", "0") not in ("0", "no", "off", "false")

LOG = _cfg("BOT_LOG", os.path.join(HERE, "bot.log"))
FIFO = _cfg("BOT_FIFO", os.path.join(HERE, "bot.send"))
TRUST_FILE = _cfg("BOT_TRUST", os.path.join(HERE, "bot.trust"))
DM_ALLOW_FILE = _cfg("BOT_DM_ALLOW", os.path.join(HERE, "bot.dmallow"))
ENV_FILE = _cfg("BOT_ENV", os.path.join(HERE, ".env"))
STARTUP_FILE = _cfg("BOT_STARTUP", os.path.join(HERE, "bot.startup"))
# Shared by ALL instances on purpose (not per-network): see leak_guard.py.
RESERVED_FILE = _cfg("BOT_RESERVED", os.path.join(HERE, "bot.reserved"))
RESERVED_STORE = _cfg("BOT_RESERVED_STORE", os.path.join(HERE, "reserved_recent.tsv"))
PUBLIC_FILE = _cfg("BOT_PUBLIC", os.path.join(HERE, "bot.public"))

# End-to-end encrypted queries and order challenges (issue #4, e2e_bridge.py).
# OFF unless BOT_E2E_KEY names a key file (`python -m irc_olm keygen PATH`, kept
# outside the repo). Only then does the bot import irc-olm, its one non-stdlib
# dependency, so an instance without E2E stays stdlib-only and unchanged.
# One identity per network: each instance has its own key, state and network id.
# The network id binds the state file, so it must never change for an instance
# (unlike the server or network name, which can change). The state defaults to
# $XDG_STATE_HOME/claude-ircbot/<network id>.e2e.json: out of the repo, and one
# per instance. The key and the state are secrets the bot's Claude session must
# not reach either (README "Out of the session's reach").
# The pins file (BOT_E2E_PINS) holds the only keys the bot talks E2E with, and
# the bot only ever READS it: the operator makes it root-owned, or denies it to
# the bot's Claude session (see README). Required once E2E is on.
E2E_KEY = _cfg("BOT_E2E_KEY", "")
E2E_STATE = _cfg("BOT_E2E_STATE", "")
E2E_NETWORK = _cfg("BOT_E2E_NETWORK", "")
E2E_PINS = _cfg("BOT_E2E_PINS", "")
E2E_VERBS = ("ESAY", "EACT")
bridge = None  # e2e_bridge.Bridge when E2E is on
olm_pacing = None  # irc_olm.pacing when E2E is on
state_lock = None  # the open lock of E2E's state file

# The server's flood control (flood.py): `bahamut` (the default) or `ircd2`
# (ircd 2.11, IRCnet's), checked by check_config(). Every line the bot writes
# waits in one queue (outbox) until the server would parse it as it lands, on
# one bank that the E2E pacer spends too.
FLOOD_MODEL = _cfg("BOT_FLOOD_MODEL", "bahamut")
bank = flood.Bank()
outbox = None  # flood.Outbox, made by main() once connected
link_up = True  # False from the server's ERROR or the socket's end: nothing more is written

# Time zone of the wall-clock timestamps in bot.log and on the event stream.
# BOT_TZ names an IANA zone (e.g. Europe/Rome), DST-aware whatever the host's
# own TZ is; unset = the host's local time. check_config() resolves it, so a
# bad name stops the bot at startup with a plain message.
TZ_NAME = _cfg("BOT_TZ", "")
_TZ = None  # None = local time


def _now(fmt):
    return datetime.now(_TZ).strftime(fmt)


def load_env():
    out = {}
    try:
        with open(ENV_FILE) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    return out


ENV = load_env()
NICKSERV_PASS = ENV.get("NICKSERV_PASS") or os.environ.get("NICKSERV_PASS") or ""
# Where that password goes, and nowhere else (leaking()): the bare nick, or
# `NickServ@<services server>`, which no user can hold, where the network has it.
NICKSERV = _cfg("BOT_NICKSERV", "NickServ")

registered = False      # True once we've received 001 (registration complete)
me = NICK               # the nick the server knows us by: 001's <me>, then our own NICK echoes

# What services know us by, as the server says it: "nick" from our umode +r,
# gone with the nick, "account" from a 900 or SASL's 903. Never read from what
# NickServ writes: every package has its own words, in the user's language.
identity: set[str] = set()

# What the server's 005 says of names (RPL_ISUPPORT), these until it does.
isupport = {"CHANTYPES": "#&", "PREFIX": "(ov)@+", "CASEMAPPING": "ascii", "LINELEN": "512"}
_CASE = {name: str.maketrans(string.ascii_uppercase + upper, string.ascii_lowercase + lower)
         for name, upper, lower in (("ascii", "", ""), ("rfc1459", "[]\\~", "{}|^"),
                                    ("strict-rfc1459", "[]\\", "{}|"))}


def fold(name):
    """A nick or channel as a key: two names are one when the server says so."""
    return name.translate(_CASE.get(isupport["CASEMAPPING"], _CASE["ascii"]))


def channel_of(target):
    """The channel a line to `target` reaches, "" when it is private. A status
    prefix before the name (`@#chan`: its ops only) is still that channel."""
    status = isupport["PREFIX"].partition(")")[2]
    while target and target[0] not in isupport["CHANTYPES"]:
        if target[0] not in status:
            return ""
        target = target[1:]
    return target


# Trust state (README, "Trust model"). Anyone may hold a nick, so trust goes to
# the person behind it: the user@host that one WHOIS showed identified to
# services, and that every line of theirs must carry. It lasts while we share a
# channel, where we would see them leave; otherwise each line asks again.
trust_rules = []  # list of (nick, host_glob, account)
dm_allow_rules = []  # list of (nick, host_glob): DMs pass, never trusted
trusted: dict[str, str] = {}  # folded nick -> user@host of the person who holds it
whois: dict[str, "Whois"] = {}  # folded nick -> the answer being read, 311 to 318
held: dict[str, list] = {}  # folded nick -> what waits for that answer, oldest first
HELD_MAX = 5  # per nick, newest wins: a flood can't grow the queue


@dataclass
class Whois:
    person: str                                  # user@host
    accounts: set = field(default_factory=set)   # what they are identified as
    shared: bool = False                         # in a channel we are in


# Our user@host as others see it, from our own JOIN; the longest it can be until then.
own_address = f"{'x' * 11}@{'x' * 63}"

sock = None
send_lock = threading.Lock()
leak_guard = LeakGuard(HOST, RESERVED_FILE, RESERVED_STORE, public_file=PUBLIC_FILE)

# Idle-tick config: per-channel random cooldown (seconds) after the last
# HUMAN PRIVMSG. When elapsed, bot emits `IDLE <chan>` exactly once, then
# disarms. Next human PRIVMSG re-arms with a fresh random cooldown.
# Our own outgoing messages do NOT reset the timer.
# The channels and their ranges come from BOT_IDLE, as
# `#chan=MIN-MAX[,#chan=MIN-MAX...]` in seconds; unset = no idle ticks at all.
# Parsed by check_config() at startup, which fills the two dicts below.
IDLE_SPEC = _cfg("BOT_IDLE", "")
IDLE_RANGES: dict[str, tuple[int, int]] = {}
# state[chan_lower] = fire_at (monotonic) or None if disarmed
idle_state: dict[str, float | None] = {}
idle_lock = threading.Lock()


def parse_idle(spec):
    """BOT_IDLE -> {chan_lower: (min_sec, max_sec)}. ValueError on a bad entry."""
    out = {}
    for item in spec.split(","):
        item = item.strip()
        if not item:
            continue
        chan, _, rng = item.rpartition("=")
        chan = chan.strip()
        lo, _, hi = rng.partition("-")
        try:
            lo, hi = int(lo), int(hi)
        except ValueError:
            lo = hi = -1
        if chan[:1] not in tuple("#&!+") or not 0 <= lo <= hi:
            raise ValueError(f"BOT_IDLE: bad entry {item!r}, want #chan=MIN-MAX in seconds")
        out[chan.lower()] = (lo, hi)
    return out

# Rolling kick history per channel (monotonic timestamps). If > KICK_MAX in KICK_WINDOW, give up rejoin.
kick_history: dict[str, list[float]] = {}
kick_lock = threading.Lock()
KICK_WINDOW = 60.0
KICK_MAX = 3

# What the bot is meant to be: NICK, identified when there is a password, and in
# the channels bot.startup JOINs. converge_loop() brings it there after the 001,
# as it learns more, and at every tick, CONVERGE_SECS apart: a nick held by our
# own ghost after a line drop (the server takes minutes to miss it), services
# that were away, a ban, a lost JOIN all heal the same way. bot.startup is read
# again each time, so an edit takes effect live. One direction only: a channel
# joined by hand from the FIFO is never parted; drop it from bot.startup and
# PART it if it must go.
CONVERGE_SECS = float(_cfg("BOT_CONVERGE_SECS", "120"))
converge_now = threading.Event()    # something changed: do not wait for the tick
converge_shown = "ok"               # what the last CONVERGE event said
startup_done = False                # bot.startup has run whole, once
joined: set[str] = set()


def _arm_idle(chan: str) -> None:
    key = chan.lower()
    rng = IDLE_RANGES.get(key)
    if not rng:
        return
    lo, hi = rng
    delay = random.uniform(lo, hi)
    with idle_lock:
        idle_state[key] = time.monotonic() + delay


def idle_ticker_loop() -> None:
    while True:
        time.sleep(10)
        now = time.monotonic()
        fired = []
        with idle_lock:
            for chan, fire_at in list(idle_state.items()):
                if fire_at is not None and now >= fire_at:
                    idle_state[chan] = None
                    fired.append(chan)
        for chan in fired:
            emit("IDLE", chan)
            # also to bot.log so Monitor tails pick it up alongside IRC traffic
            log("*", f"IDLE {chan}")


def _startup_lines():
    try:
        with open(STARTUP_FILE) as f:
            lines = [raw.strip() for raw in f]
    except FileNotFoundError:
        return []
    return [line for line in lines if line and not line.startswith("#")]


def _left(chan: str) -> None:
    """We are out of `chan`: whoever we knew there can now leave unseen."""
    joined.discard(fold(chan))
    trusted.clear()


def _is_me(nick: str) -> bool:
    return fold(nick) == fold(me)


def _wanted(lines) -> dict[str, list[str]]:
    """The channels bot.startup's lines JOIN, each with the lines about it (a
    ChanServ INVITE, the JOIN)."""
    words = [(line, [fold(w.lstrip(":")) for w in re.split("[ ,]+", line)]) for line in lines]
    return {chan: [line for line, ws in words if chan in ws]
            for _, ws in words if ws[0] == "join" for chan in ws[1:] if channel_of(chan)}


def converge(tick: bool) -> None:
    """One step from what we are to what we are meant to be."""
    global converge_shown, startup_done
    lines = _startup_lines()
    wanted = _wanted(lines)
    missing = [chan for chan in wanted if chan not in joined]
    if tick:
        wrong = " ".join([*([] if _is_me(NICK) else [f"nick={me}"]),
                          *([] if identity or not NICKSERV_PASS else ["not-identified"]),
                          *(["missing=" + ",".join(sorted(missing))] if missing else [])]) or "ok"
        if wrong != converge_shown:
            # Only on change: a channel we're banned from must not emit an
            # event every tick for days.
            emit("CONVERGE", wrong)
            converge_shown = wrong
    if not _is_me(NICK):
        # Most likely our own ghost holds it. Services answer the GHOST when it
        # is done, and the nick is asked for again then (on their NOTICE).
        if NICKSERV_PASS:
            send_raw(f"PRIVMSG {NICKSERV} :GHOST {NICK} {NICKSERV_PASS}")
        if tick:
            send_raw(f"NICK {NICK}")
    elif NICKSERV_PASS and not identity:
        send_raw(f"PRIVMSG {NICKSERV} :IDENTIFY {NICKSERV_PASS}")
    # Channels wait for the identity, which may bring our vhost and our access,
    # but no longer than a tick: services can be away for hours.
    if not startup_done and (tick or not NICKSERV_PASS or (identity and _is_me(NICK))):
        startup_done = True
        for line in lines:
            run_cmd(line)
        emit("STARTUP_DONE", len(lines))
    elif tick:
        for line in dict.fromkeys(line for chan in missing for line in wanted[chan]):
            run_cmd(line)


def converge_loop() -> None:
    tick_at = None      # CONVERGE_SECS after the 001, and so on
    while True:
        converge_now.wait(CONVERGE_SECS if tick_at is None else max(0, tick_at - time.monotonic()))
        converge_now.clear()
        if registered:
            now = time.monotonic()
            tick = tick_at is not None and now >= tick_at
            if tick or tick_at is None:
                tick_at = now + CONVERGE_SECS
            converge(tick)


stdout_lock = threading.Lock()


def visible(text):
    """`text` on one line, for any reader: control and format characters, line
    and paragraph separators and lone surrogates as their Python escapes
    (`\\x03`, `\\u2028`). A person writes them, and some programs end a line there."""
    return "".join(c.encode("unicode_escape").decode()
                   if unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp", "Cs") else c for c in text)


def emit(kind, *parts):
    # [HH:MM] prefix gives the Monitor/Claude a real time anchor per event
    # instead of extrapolating elapsed time from turn order. Minutes only;
    # the monitor script's grep (examples/start-monitor.sh) tolerates it.
    # One write, one thread at a time: no event ends up inside another.
    line = visible(" ".join([f"[{_now('%H:%M')}]", kind, *map(str, parts)]))
    with stdout_lock:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


def load_trust():
    global trust_rules
    out = []
    try:
        with open(TRUST_FILE) as f:
            for line in f:
                parts = line.split()
                if len(parts) in (2, 3) and not line.startswith("#"):
                    nick, glob, account = (parts + parts[:1])[:3]
                    out.append((nick, glob, account))
    except FileNotFoundError:
        pass
    trust_rules = out
    emit("TRUST_LOADED", len(trust_rules))


def load_dm_allow():
    """bot.dmallow: `nick host_glob` lines whose DMs get through as UNTRUSTED.
    Readable, never authoritative — the trust list stays the only authority.
    It is for nicks outside bot.trust: a listed nick's DMs take the trust
    path, whatever bot.dmallow says."""
    global dm_allow_rules
    out = []
    try:
        with open(DM_ALLOW_FILE) as f:
            for line in f:
                parts = line.split("#", 1)[0].split()
                if len(parts) == 2:
                    out.append((parts[0], parts[1]))
    except FileNotFoundError:
        pass
    dm_allow_rules = out
    emit("DM_ALLOW_LOADED", len(dm_allow_rules))


def dm_allowed(nick, host):
    return any(fold(an) == fold(nick) and fnmatch.fnmatch(host, hg) for an, hg in dm_allow_rules)


def off_list(nick, host):
    """Why bot.trust does not cover `nick` at `host`, None when it does."""
    globs = [hg for tn, hg, _ in trust_rules if fold(tn) == fold(nick)]
    if not globs:
        return "not-listed"
    return None if any(fnmatch.fnmatch(host, hg) for hg in globs) else "host-mismatch"


def trust_check(nick, person, asked=False):
    """(trusted, why not) for a line from `nick` at `person` (user@host).
    "pending-whois" is the one answer that is not final: hold() the line.
    `asked` says its WHOIS has ended, so what is not proved now is refused."""
    why = off_list(nick, person.rpartition("@")[2])
    if why:
        return False, why
    if trusted.get(fold(nick)) == person:
        return True, "ok"
    return False, "not-identified" if asked else "pending-whois"


def hold(nick, again):
    """Keep a line until its sender's WHOIS ends, then call `again`, which
    judges it for good. The payload never waits in the event stream: a model
    applies a policy, the gate does not depend on one."""
    waiting = held.setdefault(fold(nick), [])
    if not waiting:
        send_raw(f"WHOIS {nick}")
    waiting.append(again)
    if len(waiting) > HELD_MAX:
        waiting.pop(0)()


def on_whois(cmd, args, text):
    """One numeric of a WHOIS answer. 311 opens it with the person it is
    about, 318 closes it: only then is the person trusted, or not, and what
    waited for it judged."""
    nick = fold(args[1])
    if cmd == "311":        # RPL_WHOISUSER: <me> <nick> <user> <host> * :<real name>
        whois[nick] = Whois(f"{args[2]}@{args[3]}")
        return
    answer = whois.get(nick)
    if cmd == "318":        # RPL_ENDOFWHOIS
        whois.pop(nick, None)
        trusted.pop(nick, None)
        if answer and any(fold(tn) == nick and fold(account) in answer.accounts
                          and fnmatch.fnmatch(answer.person.rpartition("@")[2], hg)
                          for tn, hg, account in trust_rules):
            trusted[nick] = answer.person
        for again in held.pop(nick, []):
            try:
                again()
            except Exception as e:
                # One line that fails must not take the others with it.
                emit("ERROR", "held-line", type(e).__name__)
        if not (answer and answer.shared):
            trusted.pop(nick, None)
    elif answer is None:
        return
    elif cmd == "307":      # RPL_WHOISREGNICK (bahamut): identified for this very nick
        answer.accounts.add(nick)
    elif cmd == "330":      # RPL_WHOISACCOUNT (solanum): <me> <nick> <account>
        answer.accounts.add(fold(args[2]))
    elif cmd == "319":      # RPL_WHOISCHANNELS, each with the status they hold there
        answer.shared |= any(fold(channel_of(c)) in joined for c in text.split())


def forget(nick):
    """`nick` left a channel or changed hands: the next line asks again."""
    trusted.pop(fold(nick), None)


# Hard block on what strangers say in private. A written policy alone is not
# enough: by the time Claude can apply it, the payload is already in its
# context. Dropping at the bot is the only real filter. The raw line is still
# in bot.log, so nothing is lost forensically. Servers and services pass, a
# service by its nick and by the host it speaks from: on a network without
# services, or where they are down, anyone can hold the nick.
SERVICES_HOST = _cfg("BOT_SERVICES_HOST", "*")
SERVICE_NICKS = {
    "nickserv", "chanserv", "memoserv", "operserv", "hostserv",
    "botserv", "helpserv", "statserv", "global", "services",
}
DM_REJECT_MSG = _cfg("BOT_DM_REJECT", "I only talk in channels, not in private.")
DM_REJECT_COOLDOWN = 6 * 3600.0
dm_rejected: dict[str, float] = {}  # folded nick -> until when it has had its answer
dm_lock = threading.Lock()


def is_service(nick, host):
    return nick.lower() in SERVICE_NICKS and fnmatch.fnmatch(host, SERVICES_HOST)


def shown_in_private(nick, person, why):
    """Whether what `nick` says in private may be read without being trusted:
    a server's line (no user@host), a service's, our own, or one from a nick
    outside bot.trust that bot.dmallow names."""
    host = person.rpartition("@")[2]
    return (not person or is_service(nick, host) or _is_me(nick)
            or (why == "not-listed" and dm_allowed(nick, host)))


def dm_reject_once(nick):
    """Send the 'talk in channel' line at most once per DM_REJECT_COOLDOWN per
    nick. NOTICE, not PRIVMSG: RFC-correct for an automated reply, and it keeps
    two bots from ping-ponging auto-replies at each other.

    An empty BOT_DM_REJECT disables the reply entirely, for a bot that should
    stay silent in private. The DM is still dropped upstream — only the
    outbound rebound is suppressed."""
    now, key = time.monotonic(), fold(nick)
    with dm_lock:
        for k in [k for k, until in dm_rejected.items() if until <= now]:
            del dm_rejected[k]
        if not DM_REJECT_MSG or key in dm_rejected or not offer_raw(f"NOTICE {nick} :{DM_REJECT_MSG}"):
            return False
        dm_rejected[key] = now + DM_REJECT_COOLDOWN
    return True


def _mask_secrets(line):
    # The SASL PLAIN blob is the password, base64'd: mask it whole.
    if line.startswith("AUTHENTICATE ") and line != "AUTHENTICATE PLAIN" \
            and line != "AUTHENTICATE +":
        return "AUTHENTICATE ********"
    if NICKSERV_PASS and NICKSERV_PASS in line:
        return line.replace(NICKSERV_PASS, "********")
    return line


# Origin tags are stamped into bot.log and read back by parsers, so keep them
# boring: no spaces, no brackets, nothing that could forge a second field.
ORIGIN_PAT = re.compile(r"^[a-z0-9_-]{1,24}$")


def log(direction, line, origin=None):
    tag = f"[{origin}] " if origin else ""
    try:
        with open(LOG, "a") as f:
            f.write(f"{_now('%H:%M:%S')} {direction} {tag}{_mask_secrets(line)}\n")
    except Exception:
        pass


def read_line(line):
    """The command of an outbound line and its parameters, as a server reads
    them: any spacing, a source in front, the last parameter with a colon or not."""
    head, colon, last = line.lstrip(" ").partition(" :")
    words = [w for w in head.split(" ") if w]
    if words and words[0].startswith(":"):
        words.pop(0)
    return words[0].upper() if words else "", words[1:] + ([last] if colon else [])


def _show_sent(line, origin):
    """What we said, as an event: the stream then holds both sides of a
    conversation, and bot.log, raw and without verdicts, is nobody's to read.
    Not a CTCP: it is the protocol's, a peer's words may be in it, and it is how
    ciphertext travels (e2e_bridge says what was sent encrypted)."""
    cmd, args = read_line(line)
    if cmd not in ("PRIVMSG", "NOTICE") or len(args) < 2:
        return
    text, flags = args[1], [f"ORIGIN={origin}"] if origin else []
    if text.startswith(ACTION):
        text = text[len(ACTION):].rstrip("\x01")
        flags.append("ACTION=1")
    elif text.startswith("\x01"):
        return
    emit("SENT", *flags, f"TO={args[0]}", f"BODY={_mask_secrets(text)}")


def line_price(line):
    """What `line` costs on the server's clock (flood.py)."""
    return flood.MODELS[FLOOD_MODEL](line, registered)


# Commands whose first parameter is an address. All the rest a line has is words
# for someone to read, and all of it with any other command (QUIT, AWAY, ...).
ADDRESSED = {"PRIVMSG", "NOTICE", "SQUERY", "TOPIC", "JOIN", "PART", "KICK", "INVITE", "KNOCK", "MODE",
             "NAMES", "LIST", "WHO", "WHOIS", "WHOWAS"}


def leaking(lines):
    """(command, target, reason) of the first words that `lines`, final IRC lines
    that go together, must not say to who would read them; None if they may go.
    Checked here, on what the server gets, and not on what the FIFO asked for:
    it has many ways to ask."""
    said = {}
    for line in lines:
        cmd, args = read_line(line)
        to, words = (args[0], args[1:]) if args and cmd in ADDRESSED else ("", args)
        for target in to.split(","):
            said.setdefault((cmd, target), []).extend(words)
    for (cmd, target), words in said.items():
        text = " ".join(words)
        # Services are asked about the reserved channel by its name.
        if NICKSERV_PASS and NICKSERV_PASS in text and fold(target) != fold(NICKSERV):
            return cmd, target, "password"
        if text and fold(target.partition("@")[0]) not in ("chanserv", "nickserv"):
            # In private only to a person we know is there, by a WHOIS that
            # still holds: a nick on the list may be in anyone's hands.
            reason = leak_guard.check(channel_of(target) or target, text, dm_ok=fold(target) in trusted)
            if reason:
                return cmd, target, reason
    return None


def remember(target, text):
    """What is said in a reserved channel, by anyone, is not for elsewhere."""
    try:
        leak_guard.record(channel_of(target), text)
    except OSError as e:
        emit("ERROR", "leak-guard", "what was said in a reserved channel is not guarded:", repr(e))


def _leak_blocked(cmd, target, reason, origin):
    log("!", f"LEAK_BLOCKED {cmd} {target} {reason}", origin)
    emit("LEAK_BLOCKED", cmd, f"TO={target}", reason)


def send_encrypted(target, text, action, origin):
    """To a pinned key, whoever holds the nick, and what is reserved only to a
    person of bot.trust."""
    listed = any(fold(nick) == fold(target) for nick, _, _ in trust_rules)
    if reason := leak_guard.check(target, text, dm_ok=listed):
        # The kind of match only: what follows it quotes the text.
        _leak_blocked("E2E", target, reason.partition(":")[0], origin)
    else:
        bridge.send_text(target, text, action=action, origin=origin)


def send_lines(lines, origin=None, first=False):
    """Queue lines that go together for the server, all of them or, if one must
    not leave (leaking()), none. They go in order, once the server would parse
    each as it lands (flood.py); never blocks. `first` puts them ahead of the
    lines queued without it (the FIFO's FIRST)."""
    if leak := leaking(lines):
        _leak_blocked(*leak, origin)
        return
    for s in lines:
        if outbox is None or not outbox.put(s, origin, first):
            _unsent(s, origin, "no-link")
            continue
        cmd, args = read_line(s)
        if cmd in ("PRIVMSG", "NOTICE", "TOPIC") and len(args) > 1:
            for target in args[0].split(","):
                remember(target, args[1])


def send_raw(s, origin=None, first=False):
    send_lines([s], origin, first)


def offer_raw(s):
    """Send an answer nobody waits for (to a CTCP, to a stranger's DM) if it can
    go at once, and say whether it did (flood.Outbox.offer)."""
    return outbox is not None and outbox.offer(s)


def _unsent(line, origin, why):
    """A line that never reached the socket, reported instead of dropped: its
    verb and target, never its text."""
    verb, target = (_mask_secrets(line).split(" ", 2) + [""])[:2]
    log("!", f"UNSENT {verb} {target} {why}", origin)
    emit("UNSENT", verb, f"TO={target}", f"WHY={why}")


def connection_lost(why):
    """The server is gone (its ERROR, or the socket's end): nothing more is
    written, and every line still queued is reported UNSENT."""
    global link_up
    link_up = False
    for line, origin in outbox.close() if outbox else []:
        _unsent(line, origin, why)


def _paced_write(target, body):
    """The E2E pacer's writer. The pacer charged the line at bahamut's price
    (irc_olm.pacing.line_cost); a server that charges more (ircd 2.11, up to
    a second a PRIVMSG) gets the rest charged here. A failed write raises, so
    the pacer drops the rest of that message and reports it lost
    (e2e_bridge.on_lost)."""
    line = f"PRIVMSG {target} :{body}"
    extra = line_price(line) - olm_pacing.line_cost(target, body)
    if extra > 0:
        bank.add(extra, time.monotonic())
    _write(line, None, raising=True)


def _write(s, origin, raising=False):
    if not link_up:
        # Past the server's ERROR the socket can still take a write, and lose it.
        _unsent(s, origin, "link-down")
        if raising:
            raise ConnectionError("link down")
        return
    log(">", s, origin)
    with send_lock:
        try:
            sock.sendall((s + "\r\n").encode("utf-8", errors="replace"))
        except Exception as e:
            emit("ERROR", "send-fail", repr(e))
            if raising:
                raise
            return
    _show_sent(s, origin)


def split_text(text, size):
    """`text` in parts of `size` bytes at most, spaces verbatim, so ascii art
    keeps its indentation (#86). A part ends after the last space that fits, or
    in a word longer than that, never inside a character."""
    b, parts = text.encode("utf-8"), []
    while len(b) > size:
        cut = b.rfind(b" ", 1, size) + 1
        if not cut:
            cut = size
            while cut > 1 and (b[cut] & 0xC0) == 0x80:
                cut -= 1
        parts.append(b[:cut])
        b = b[cut:]
    return [part.decode("utf-8") for part in (*parts, b) if part]


def say(command, target, text, origin=None, before="", after=""):
    """`text` to `target` in as many lines as it takes for the server to pass
    each on whole, our own mask in front of it. `before` and `after` are part of
    every line (an ACTION's)."""
    head = f":{me}!{own_address} {command} {target} :{before}{after}\r\n"
    size = int(isupport["LINELEN"]) - len(head.encode())
    if size < 1:
        raise ValueError("a target so long leaves no room for text")
    send_lines([f"{command} {target} :{before}{part}{after}" for part in split_text(text, size)], origin)


# !bolletta (alias !token, !usage): the Claude subscription usage, read from the
# endpoint Claude Code's `/usage` calls. OFF unless BOT_USAGE_CMDS=1: it reads
# Claude Code's OAuth token from disk (BOT_USAGE_CREDS) and sends it to an
# undocumented Anthropic endpoint, so the parse is defensive. Trusted senders
# only. The token is re-read on every call and NEVER refreshed here — a
# refresh from this side would rotate it under the live session.
USAGE_ON = _cfg("BOT_USAGE_CMDS", "0") not in ("", "0", "no", "off", "false")
USAGE_CMDS = ("!bolletta", "!token", "!usage")
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
USAGE_CREDS = _cfg("BOT_USAGE_CREDS", os.path.expanduser("~/.claude/.credentials.json"))
USAGE_LABELS = {"session": "5h session", "weekly_all": "week"}
USAGE_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
# BOT_USAGE_BUDGET: a command (split like a shell would, never run through
# one) that prints the budget verdict as one JSON line {lines: [str, ...]},
# e.g. claude-tgbot's `python3 usage.py <consumer dir>`: the week against its
# budget line, today against the day's budget. Its lines lead the reply and
# replace the endpoint's overall week; the endpoint adds the 5h window and the
# per-model weeks.
USAGE_BUDGET = _cfg("BOT_USAGE_BUDGET", "")
USAGE_BUDGET_TIMEOUT = 15


def _usage_reset(iso):
    try:
        t = datetime.fromisoformat(iso).astimezone(_TZ)
        return f"{USAGE_DAYS[t.weekday()]} {t:%H:%M}"
    except (TypeError, ValueError):
        return "?"


def _budget_lines():
    """BOT_USAGE_BUDGET's lines, or None and the reason it gave none."""
    import json
    import shlex
    import subprocess
    try:
        out = subprocess.run(shlex.split(USAGE_BUDGET), capture_output=True, text=True,
                             timeout=USAGE_BUDGET_TIMEOUT, check=True).stdout
        lines = json.loads(out)["lines"]
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as e:
        return None, f"budget unavailable ({type(e).__name__})"
    if not (isinstance(lines, list) and lines and all(isinstance(x, str) for x in lines)):
        return None, "budget unavailable (no lines)"
    return lines, None


def usage_line():
    parts, week = [], True
    if USAGE_BUDGET:
        lines, err = _budget_lines()
        parts += lines or [err]
        week = lines is None
    return "usage: " + " · ".join(parts + _endpoint_parts(week))


def _endpoint_parts(week):
    """The endpoint's limits as reply parts (the overall week only when
    `week`), or the one part saying why there are none."""
    import json
    import urllib.error
    import urllib.request
    try:
        with open(USAGE_CREDS) as f:
            tok = json.load(f)["claudeAiOauth"]["accessToken"]
    except (OSError, ValueError, KeyError) as e:
        return [f"credentials unreadable ({type(e).__name__})"]
    req = urllib.request.Request(USAGE_URL, headers={
        "Authorization": f"Bearer {tok}",
        "anthropic-beta": "oauth-2025-04-20",
    })
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.load(r)
    except urllib.error.HTTPError as e:
        return [f"HTTP {e.code}"]
    except (OSError, ValueError) as e:
        return [f"error ({type(e).__name__})"]
    parts, read = [], False
    for lim in data.get("limits") or []:
        if not isinstance(lim, dict):
            continue
        kind = lim.get("kind")
        pct = lim.get("percent")
        if kind == "weekly_scoped":
            if not pct:
                continue
            model = ((lim.get("scope") or {}).get("model") or {}).get("display_name") or "?"
            label = f"week {model}"
        else:
            label = USAGE_LABELS.get(kind, kind)
        read = True
        if kind == "weekly_all" and not week:
            continue
        parts.append(f"{label} {pct}% (reset {_usage_reset(lim.get('resets_at'))})")
    return parts if read else ["no readable limits in the reply"]


def usage_reply(target):
    line = usage_line()
    say("PRIVMSG", target, line, "bolletta")
    emit("BOLLETTA", f"TO={target}", line)


def bot_command(body, own_nick):
    """The command a line carries, lowercased: the whole line, or what
    follows `own_nick` at its start, after an optional `:` or `,` and any
    whitespace (`<nick>: !bolletta`, `<nick>, !bolletta`, `<nick> !bolletta`).
    `own_nick` is ours when the line was said. The addressed form is how a
    user with a pinned key gets the line challenged in a channel
    (e2e_bridge)."""
    text = body.strip()
    m = re.match(re.escape(own_nick) + r"[:,]?\s*", text, re.IGNORECASE)
    if m:
        text = text[m.end():]
    return text.lower()


def on_trusted_line(nick, target, body, own_nick):
    """A plaintext line just reached the stream as TRUSTED (on_words). The
    bot's own commands answer here and nowhere else, so
    they follow the verdict the event line carries. An encrypted DM never
    comes here: the answer would go out in clear. `own_nick` is ours when
    the line was said: a confirmed one may come after we renamed."""
    if USAGE_ON and bot_command(body, own_nick) in USAGE_CMDS:
        reply_to = target if channel_of(target) else nick
        threading.Thread(target=usage_reply, args=(reply_to,), daemon=True).start()


# DCC SEND: offer a file from DCC_DIR to a nick, typically for a sidecar. A
# listener on the address we connect from, the CTCP with its port, ONE
# connection served, then closed.
#
# IPv6 by default, announced as the address literal. Classic DCC wants the
# address as a 32-bit decimal integer, and a client that does not accept a v6
# literal there (HexChat, for one) reads the string as a number, gets 0.0.0.2
# and fails with "No route to host". irssi and mIRC 7 read the v6 literal, so
# the v6 path stays.
#
# BOT_DCC_BIND4 turns on the v4 path and takes precedence: listen there (a
# private address, behind NAT) and announce BOT_DCC_ADDR4 (the public address
# in front of the port forward) as a 32-bit integer, which v4-only clients
# accept too.
#
# Behind a firewall the port cannot be ephemeral: the hole has to be opened in
# advance, and the kernel's pick cannot be. BOT_DCC_PORT_MIN / MAX give a fixed
# range to mirror in the firewall rule; zero (the default) means an ephemeral
# port, fine only where no firewall is in the way.
DCC_DIR = _cfg("BOT_DCC_DIR", os.path.join(HERE, "dcc"))
DCC_TIMEOUT = int(_cfg("BOT_DCC_TIMEOUT", "180"))
# How long we wait for the peer to close after the last byte, before giving up.
DCC_DRAIN_TIMEOUT = int(_cfg("BOT_DCC_DRAIN_TIMEOUT", "60"))
DCC_PORT_MIN = int(_cfg("BOT_DCC_PORT_MIN", "0"))
DCC_PORT_MAX = int(_cfg("BOT_DCC_PORT_MAX", "0"))
# v4 path: the address to listen on, and the one to announce (the same unless
# NAT sits in front). Empty = stay on IRC_BIND's v6 address.
DCC_BIND4 = _cfg("BOT_DCC_BIND4", "")
DCC_ADDR4 = _cfg("BOT_DCC_ADDR4", "") or DCC_BIND4
DCC_NAME_PAT = re.compile(r"[A-Za-z0-9._-]{1,80}\Z")
# The offer name is what the peer's client shows and never touches the disk,
# so it needs no traversal guard — only CTCP safety (no spaces, the field
# separator) and a length that fits a scene title (~78) plus extension.
DCC_OFFER_NAME_PAT = re.compile(r"[A-Za-z0-9._-]{1,120}\Z")


def _dcc_bind(srv, addr):
    """Bind the listener inside the configured range, or ephemeral if unset.

    Every offer holds its port for the whole transfer, so with N offers in
    flight the first N ports of the range are taken: we walk it until one
    binds. Range exhausted -> the caller refuses the offer.
    """
    if DCC_PORT_MIN <= 0 or DCC_PORT_MAX < DCC_PORT_MIN:
        srv.bind((addr, 0))
        return
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    for port in range(DCC_PORT_MIN, DCC_PORT_MAX + 1):
        try:
            srv.bind((addr, port))
        except OSError:
            continue
        return
    raise OSError(f"no free port in {DCC_PORT_MIN}-{DCC_PORT_MAX}")


def _dcc_drain(conn):
    """Half-close, read the peer's ACK stream to EOF, return the last ACK.

    A DCC receiver answers every block with a 4-byte big-endian ACK, the total
    received so far. Those ACKs pile up in our receive buffer, and closing a
    socket with unread data makes the kernel send RST instead of FIN: the peer
    loses whatever was still in flight and ends up with a truncated file while
    we have already logged DCC_DONE (seen with a slow client: 131072 bytes of
    246254). Half-close, drain, and the final close is a clean FIN. The last
    ACK is also the only proof of delivery we have.
    """
    last = None
    try:
        conn.shutdown(socket.SHUT_WR)
        conn.settimeout(DCC_DRAIN_TIMEOUT)
        tail = b""
        while True:
            more = conn.recv(65536)
            if not more:
                break
            tail = (tail + more)[-4:]
        if len(tail) == 4:
            last = int.from_bytes(tail, "big")
    except OSError:
        pass
    return last


def _dcc_event(kind, *parts):
    """Emit a DCC lifecycle event on BOTH stdout and bot.log.

    stdout is the Monitor's stream; bot.log is what the sidecars tail. A
    sidecar that wants to announce "<nick> got the file" only follows
    bot.log (it is the PRIVMSG stream), so without this second write the
    completion would be invisible to it. Same trick as IDLE above.
    """
    emit(kind, *parts)
    log("*", kind + " " + " ".join(str(p) for p in parts))


def _dcc_serve(srv, path, nick, name):
    """Accept one peer, push the file, hang up. Runs off the reader thread."""
    try:
        conn, _peer = srv.accept()
    except Exception as e:
        _dcc_event("DCC_TIMEOUT", f"TO={nick}", f"FILE={name}", repr(e))
        return
    finally:
        srv.close()
    sent = 0
    try:
        # accept() does NOT inherit the listener's timeout reliably; set it.
        conn.settimeout(DCC_TIMEOUT)
        with open(path, "rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                conn.sendall(chunk)
                sent += len(chunk)
    except Exception as e:
        _dcc_event("DCC_ERROR", f"TO={nick}", f"FILE={name}", f"SENT={sent}", repr(e))
    else:
        ack = _dcc_drain(conn)
        _dcc_event("DCC_DONE", f"TO={nick}", f"FILE={name}", f"BYTES={sent}",
                   f"ACK={ack if ack is not None else 'none'}")
    finally:
        conn.close()


def dcc_send(nick, name, origin=None, offer=None):
    # `name` is the file on disk; `offer` is the name announced to the peer,
    # defaulting to `name`. Both come from a sidecar and ride a CTCP whose
    # fields are space-separated and unquotable: no path, no traversal, no
    # spaces. `name` must stay a bare basename (it opens a file); `offer`
    # never touches disk, so it only needs to be CTCP-safe.
    if not DCC_NAME_PAT.match(name):
        emit("CMD_ERROR", "dcc-bad-name", repr(name))
        return
    if offer is None:
        offer = name
    elif not DCC_OFFER_NAME_PAT.match(offer):
        emit("CMD_ERROR", "dcc-bad-offer", repr(offer))
        return
    path = os.path.join(DCC_DIR, name)
    if not os.path.isfile(path):
        emit("CMD_ERROR", "dcc-no-file", path)
        return
    bind = DCC_BIND4 or BIND
    if not bind:
        emit("CMD_ERROR", "dcc-no-bind", "IRC_BIND empty: no address, no offer")
        return
    if DCC_BIND4:
        # The DCC address field is a 32-bit integer, not a dotted string.
        try:
            advertise = str(int.from_bytes(socket.inet_aton(DCC_ADDR4), "big"))
        except OSError as e:
            emit("CMD_ERROR", "dcc-bad-addr4", repr(DCC_ADDR4), repr(e))
            return
    else:
        advertise = BIND
    size = os.path.getsize(path)
    family = socket.AF_INET if DCC_BIND4 else socket.AF_INET6
    srv = socket.socket(family, socket.SOCK_STREAM)
    try:
        srv.settimeout(DCC_TIMEOUT)
        _dcc_bind(srv, bind)
        srv.listen(1)
    except Exception as e:
        srv.close()
        emit("CMD_ERROR", "dcc-listen-fail", repr(e))
        return
    port = srv.getsockname()[1]
    threading.Thread(
        target=_dcc_serve, args=(srv, path, nick, offer), daemon=True
    ).start()
    send_raw(f"PRIVMSG {nick} :\x01DCC SEND {offer} {advertise} {port} {size}\x01",
             origin)
    emit("DCC_OFFER", f"TO={nick}", f"FILE={name}", f"OFFER={offer}",
         f"ADDR={advertise}", f"PORT={port}", f"SIZE={size}")


def _sasl_abort(why):
    # Never fall back to registering unauthenticated: that is the leak SASL is
    # here to prevent. Leave, and let systemd's backoff try again later.
    emit("SASL_FAIL", why)
    send_raw("QUIT :sasl failed")
    outbox.drain()  # the QUIT is queued: written before we go
    sys.exit(1)


ACTION = "\x01ACTION "


def on_words(kind, nick, prefix, target, line, asked=False):
    """The one way a person's words reach the stream, whatever carried them:
    `kind` is MSG, CTCP, NOTICE or INVITE (whose words are the channel's
    name). The event says first whether they are TRUSTED; what is private and
    is not, is dropped without its text. An ACTION is speech: a MSG, with
    ACTION=1. `asked`: the line waited for its sender's WHOIS, which has ended
    (trust_check)."""
    person = prefix.partition("!")[2]
    host = person.rpartition("@")[2]
    own_nick = me
    flags, body = [], line
    if kind == "MSG" and line.startswith(ACTION):
        flags, body = ["ACTION=1"], line[len(ACTION):].rstrip("\x01")
    elif kind == "CTCP":
        body = line.strip("\x01")

    def show(trusted, *proof):
        emit(kind, "TRUSTED" if trusted else "UNTRUSTED", *proof, *flags,
             f"FROM={nick}", f"HOST={host}", f"TO={target}", f"BODY={body}")

    def refuse(why):
        if channel_of(target) or shown_in_private(nick, person, why):
            show(False, *([] if why == "not-listed" else [f"WHY={why}"]))
            return
        # A notice is never answered, a CTCP has its own answer, and who holds
        # a pinned nick without its key is told nothing.
        replied = kind == "MSG" and why != "no-ack" and dm_reject_once(nick)
        emit("DM_BLOCKED", f"WHY={why}", f"KIND={kind}", f"FROM={nick}", f"HOST={host}",
             f"LEN={len(body)}", "replied" if replied else "silent")

    def accept(*proof):
        if bridge and kind == "MSG" and not channel_of(target):
            bridge.trusted_in_plain(nick)       # so is the reply
        show(True, *proof)
        if kind == "INVITE":
            send_raw(f"JOIN {body}")
        elif kind == "MSG" and not flags:
            on_trusted_line(nick, target, body, own_nick)

    if bridge and kind != "INVITE":
        # A nick with a pinned key: the key replaces layer 1. Its PM or a line
        # addressed to the bot is challenged whatever its host, bot.trust or
        # services say, and anything else in plain text is UNTRUSTED: a
        # squatter, on any host, gets no more than that. Asked again after a
        # WHOIS: the nick may have been pinned while its line waited.
        verdict = bridge.gate_plaintext(
            nick, prefix, target, line, order=kind == "MSG",
            done=lambda confirmed: accept("CONFIRMED=1") if confirmed else refuse("no-ack"))
        if verdict:
            if verdict != "held":
                refuse(verdict)
            return
    trusted, why = trust_check(nick, person, asked)
    if trusted:
        accept()
    elif why == "pending-whois":
        hold(nick, lambda: on_words(kind, nick, prefix, target, line, asked=True))
    else:
        refuse(why)


def handle_server_line(line):
    global registered, me, own_address
    log("<", line)
    if line.startswith("PING "):
        send_raw("PONG " + line[5:], first=True)
        return

    m = re.match(r"^(?::(\S+)\s+)?(\S+)(?:\s+(.*))?$", line)
    if not m:
        return
    prefix, cmd, rest = m.groups()
    nick = prefix.split("!")[0] if prefix else ""
    # Host from the source prefix (nick!user@host). Computed once so EVERY
    # emitted event can carry HOST= — the Monitor must never be host-blind on a
    # JOIN/NICK: a nick that imitates a trusted one (`alice_` for `alice`) is
    # told apart by its host, and without HOST= only the raw bot.log shows it.
    host = prefix.split("@", 1)[1] if prefix and "@" in prefix else ""
    rest = rest or ""
    if cmd in ("PRIVMSG", "NOTICE", "TOPIC", "332"):    # 332: the topic, as we join
        *_, tgt, body = ["", "", *read_line(line)[1]]
        remember(tgt, body)

    if cmd == "001":
        registered = True
        if rest:
            me = rest.split()[0]
        emit("CONNECTED", me)
        if bridge and rest:
            # The nick we registered with: a ghost fallback taken before 001
            # gets no NICK echo (e2e_bridge: what an order must name).
            bridge.on_own_nick(me)
        converge_now.set()
        return
    if cmd == "CAP" and SASL and not registered:
        # ":srv CAP * ACK :sasl" / "NAK :sasl"
        sub = rest.split()[1] if len(rest.split()) > 1 else ""
        if sub == "ACK" and "sasl" in rest.split(" :", 1)[-1].split():
            send_raw("AUTHENTICATE PLAIN")
        elif sub == "NAK":
            _sasl_abort("CAP NAK")
        return
    if cmd == "AUTHENTICATE" and SASL and rest.strip() == "+":
        blob = f"{NICK}\0{NICK}\0{NICKSERV_PASS}".encode()
        send_raw("AUTHENTICATE " + base64.b64encode(blob).decode())
        return
    if cmd == "903" and SASL:
        emit("SASL_OK")
        identity.add("account")
        send_raw("CAP END")
        return
    if cmd in ("902", "904", "905", "906", "908") and SASL and not registered:
        _sasl_abort(f"{cmd} {rest}")
        return
    if cmd in ("900", "901") or (cmd == "MODE" and _is_me(rest.split(" ", 1)[0])):
        # Services logged us in to an account or out of it, or our umodes changed.
        known = bool(identity)
        if cmd == "MODE":
            for sign, modes in re.findall("([+-])([a-zA-Z]*)", rest.partition(" ")[2]):
                if "r" in modes:
                    (identity.add if sign == "+" else identity.discard)("nick")
        else:
            (identity.add if cmd == "900" else identity.discard)("account")
        if bool(identity) != known:
            converge_now.set()
        return
    if cmd == "005":
        # RPL_ISUPPORT: ":srv 005 <me> TOK TOK ... :are supported". The CHAL
        # names the network by its NETWORK token; LINELEN, where a server
        # advertises it, widens the E2E chunk budget.
        tokens = rest.split(" :", 1)[0].split()[1:]
        if "PENALTY" in tokens and FLOOD_MODEL != "ircd2":
            # ircd 2.11 says PENALTY in every 005 (common/support.c): its prices
            # are dearer than bahamut's, and an Excess Flood follows a burst.
            emit("FLOOD_MODEL_MISMATCH", f"MODEL={FLOOD_MODEL}",
                 "the server advertises PENALTY: set BOT_FLOOD_MODEL=ircd2")
        for tok in tokens:
            key, _, value = tok.partition("=")
            if key in isupport and (key != "LINELEN" or value.isdigit()):
                isupport[key] = value
        if bridge:
            bridge.on_isupport(tokens)
        return
    if cmd in ("433", "432", "437"):
        refused = rest.split()[1:2]
        if registered and refused == [NICK] and not _is_me(NICK):
            return      # still held: converge_loop asks again
        emit("NICK_ERROR", cmd, rest)
        if not registered:
            # Almost always our own lingering ghost. Register under a throwaway
            # nick, a new one each time: converge_loop takes the real one back.
            tmp = f"{NICK}-{random.randint(100, 999)}"
            send_raw(f"NICK {tmp}")
            emit("NICK_FALLBACK", tmp)
        return
    if cmd in ("464", "465"):
        emit("AUTH_ERROR", cmd, rest)
        return
    if cmd in ("401", "404", "451"):
        # ERR_NOSUCHNICK ":server 401 <me> <target> :No such nick/channel",
        # ERR_CANNOTSENDTOCHAN 404 (not joined yet, banned, +m), ERR_NOTREGISTERED
        # 451 (a FIFO line ahead of registration). Surface as event so silent
        # PRIVMSG/NOTICE failures become visible (otherwise they only land in
        # bot.log and the sender never retries).
        parts = rest.split(" :", 1)
        head = parts[0].split()
        tgt = head[1] if len(head) > 1 else ""
        reason = parts[1] if len(parts) > 1 else ""
        if cmd == "401" and fold(tgt.partition("@")[0]) == "nickserv" and not identity:
            return      # services are away: CONVERGE says that we are not identified
        emit("IRC_ERROR", cmd, tgt, reason)
        return
    if cmd in ("311", "307", "330", "319", "318"):
        args, _, text = rest.partition(" :")
        on_whois(cmd, args.split(), text)
        return
    if cmd == "NOTICE":
        parts = rest.split(" :", 1)
        tgt = parts[0]
        msg = parts[1] if len(parts) > 1 else ""
        if NICKSERV_PASS and fold(nick) == "nickserv" and is_service(nick, host) and not _is_me(NICK):
            send_raw(f"NICK {NICK}")    # whatever it answered, our ghost may be gone
        if nick and not _is_me(nick):
            on_words("NOTICE", nick, prefix, tgt, msg)
        return
    if cmd == "INVITE":
        parts = rest.split(" :", 1)
        target_chan = parts[1] if len(parts) == 2 else rest.split()[-1]
        if fold(target_chan) not in joined and fold(target_chan) in _wanted(_startup_lines()):
            send_raw(f"JOIN {target_chan}")     # we asked to be let in, or would have
        else:
            on_words("INVITE", nick, prefix or "", me, target_chan)
        return
    if cmd == "KICK":
        # rest = "#chan target[ :reason]"
        kick_parts = rest.split(" :", 1)
        head = kick_parts[0].split()
        kick_chan = head[0] if head else ""
        kick_target = head[1] if len(head) > 1 else ""
        kick_reason = kick_parts[1] if len(kick_parts) > 1 else ""
        emit("KICK", "UNTRUSTED", f"FROM={nick}", f"HOST={host}", f"TO={kick_chan}",
             f"KICKED={kick_target}", f"BODY={kick_reason}")
        forget(kick_target)
        if kick_chan and _is_me(kick_target):
            _left(kick_chan)
            # Auto-rejoin with kick-flood backoff. Repeated kicks in a short
            # window = a hostile op. Walk away rather than trigger Excess Flood.
            now = time.monotonic()
            key = fold(kick_chan)
            with kick_lock:
                history = [t for t in kick_history.get(key, []) if now - t < KICK_WINDOW]
                history.append(now)
                kick_history[key] = history
                count = len(history)
            if count > KICK_MAX:
                emit("KICK_GIVEUP", kick_chan, nick, f"{count} kicks in {KICK_WINDOW}s")
            else:
                def _rejoin(ch: str = kick_chan) -> None:
                    send_raw(f"PRIVMSG ChanServ :INVITE {ch}")
                    threading.Timer(0.5, lambda: send_raw(f"JOIN {ch}")).start()
                threading.Timer(2.0, _rejoin).start()
                emit("KICK_REJOIN", kick_chan, nick, f"{count}/{KICK_MAX}")
        return
    if cmd == "PRIVMSG":
        parts = rest.split(" :", 1)
        target = parts[0].strip()
        body = parts[1] if len(parts) > 1 else ""
        if bridge and bridge.is_e2e(body):
            # Ciphertext: never the CTCP event, never a plaintext path.
            bridge.on_e2e_line(nick, host, target, body)
            return
        kind = "MSG"
        if body.startswith("\x01") and not body.startswith(ACTION):
            kind, ctcp = "CTCP", body.strip("\x01")
            if ctcp.upper() == "VERSION":
                offer_raw(f"NOTICE {nick} :\x01VERSION claude-code PoC\x01")
            elif ctcp.upper().startswith("PING"):
                offer_raw(f"NOTICE {nick} :\x01{ctcp}\x01")
        elif channel_of(target) and not _is_me(nick):
            _arm_idle(channel_of(target))       # a human line in a tracked channel
        on_words(kind, nick, prefix or "", target, body)
        return
    if cmd == "JOIN":
        if _is_me(nick):
            # As receivers see us: it sizes our lines, and the E2E chunks.
            own_address = prefix.partition("!")[2]
            if bridge:
                bridge.on_own_mask(prefix)
        emit("JOIN", nick, f"HOST={host}", rest.lstrip(":"))
        if _is_me(nick) and rest:
            joined.add(fold(rest.split()[0].lstrip(":")))
        return
    if cmd == "PART":
        chan, _, reason = rest.partition(" :")
        emit("PART", "UNTRUSTED", f"FROM={nick}", f"HOST={host}", f"TO={chan.lstrip(':')}",
             f"BODY={reason}")
        if _is_me(nick) and rest:
            _left(rest.split()[0].lstrip(":"))
        forget(nick)
        return
    if cmd == "QUIT":
        emit("QUIT", "UNTRUSTED", f"FROM={nick}", f"HOST={host}", f"BODY={rest.removeprefix(':')}")
        forget(nick)
        return
    if cmd == "NICK":
        new_nick = rest.lstrip(":")
        if _is_me(nick):
            if fold(new_nick) != fold(me):
                identity.discard("nick")
            me = new_nick
            if _is_me(NICK):
                converge_now.set()      # ours again: identify
            if bridge:
                # Ours: the receivers now see another mask, and the E2E chunk
                # budget is sized for it.
                bridge.on_own_nick(new_nick)
        emit("NICK_CHANGE", nick, f"HOST={host}", new_nick)
        forget(nick)
        return
    if cmd == "ERROR":
        emit("SERVER_ERROR", rest)
        connection_lost("server-error")
        return


# EAGAIN on a TLS socket means "the record isn't complete yet", not "the link
# is dead" — retrying is correct. But retrying FOREVER would leave a process
# that looks alive and hears nothing, which is worse than dying, so the retry
# is capped and a real recv resets the count.
RECV_RETRY_SLEEP = 0.05
RECV_RETRY_MAX = 200            # ~10s of solid EAGAIN, then die for real


def reader_loop():
    buf = b""
    retries = 0
    while True:
        try:
            data = sock.recv(8192)
        except (ssl.SSLWantReadError, ssl.SSLWantWriteError, BlockingIOError) as e:
            # A single BlockingIOError(11) used to kill the process and cost a
            # full reconnect, while genuine TimeoutErrors were far more common
            # — so the two must NOT share a handler. Timeout and reset still
            # fall through and kill us.
            retries += 1
            if retries > RECV_RETRY_MAX:
                emit("ERROR", "recv-fail", f"{retries} consecutive {e!r}")
                return
            time.sleep(RECV_RETRY_SLEEP)
            continue
        except Exception as e:
            emit("ERROR", "recv-fail", repr(e))
            return
        retries = 0
        if not data:
            emit("DISCONNECTED")
            return
        buf += data
        while b"\n" in buf:
            raw, buf = buf.split(b"\n", 1)
            line = raw.rstrip(b"\r").decode("utf-8", errors="replace")
            if line:
                try:
                    handle_server_line(line)
                except Exception as e:
                    emit("ERROR", "handler-fail", repr(e), line[:80])


def make_fifo():
    """The command FIFO, kept when it is already there. A writer that opened
    it while the bot was down is blocked in open() waiting for a reader: this
    process becomes that reader. Unlinking and recreating the FIFO would leave
    the writer waiting forever on an inode nobody opens again."""
    try:
        st = os.lstat(FIFO)
    except FileNotFoundError:
        st = None
    if st is not None and not stat.S_ISFIFO(st.st_mode):
        os.remove(FIFO)
        st = None
    if st is None:
        os.mkfifo(FIFO, 0o600)
    else:
        os.chmod(FIFO, 0o600)


def writer_loop():
    make_fifo()
    emit("FIFO_READY", FIFO)
    while True:
        with open(FIFO, "rb") as f:
            for raw in f:
                take_cmd(raw)


def take_cmd(raw):
    """A command as it came out of the FIFO: bytes, and only a newline ends it
    (README, "Writing to the FIFO"). A CR or a NUL in it would end an IRC line
    and start another; without its newline it may be half of what was meant.
    Neither is run, and the event does not quote it."""
    line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
    if not raw.endswith(b"\n"):
        emit("CMD_ERROR", "refused", "no newline at its end", f"LEN={len(raw)}")
    elif "\r" in line or "\0" in line:
        emit("CMD_ERROR", "refused", "a CR or a NUL in it", f"LEN={len(raw)}")
    elif line:
        run_cmd(line)


def _e2e_unescape(text):
    """ESAY/EACT text with `\\n` as a line break and `\\\\` as a backslash:
    the FIFO is one command per line, the encrypted message need not be
    (claude-ircbot#8). Any other backslash stays as typed."""
    return re.sub(r"\\([\\n])", lambda m: "\n" if m.group(1) == "n" else "\\", text)


def _redacted(line):
    """`line` as the event stream may show it. A command bound for an E2E
    query keeps its verb and target, never its text: encrypting it would be
    pointless if a failure echoed it in clear to bot.stdout.log."""
    verb, _, rest = line.partition(" ")
    target, _, text = rest.partition(" ")
    verb_ = verb.partition(":")[0].upper()
    encrypted = verb_ in E2E_VERBS or (
        verb_ in ("SAY", "ACT") and bridge is not None
        and not channel_of(target) and bridge.wants_encryption(target))
    return f"{verb} {target} [{len(text.encode())} bytes]" if encrypted else line


def run_cmd(line):
    try:
        process_cmd(line)
    except Exception as e:
        shown = _redacted(line)
        # The exception text can quote the line too: only its type then.
        emit("CMD_ERROR", "cmd-fail", repr(e) if shown == line else type(e).__name__, shown[:80])


def process_cmd(line):
    if " " in line:
        verb, rest = line.split(" ", 1)
    else:
        verb, rest = line, ""
    origin = None
    if ":" in verb:
        verb, _, origin = verb.partition(":")
        origin = origin.lower()
        if not ORIGIN_PAT.match(origin):
            emit("CMD_ERROR", "bad-origin-tag", repr(origin),
                 "allowed: [a-z0-9_-]{1,24}")
            return
    verb = verb.upper()
    if verb in ("SAY", "ACT") and bridge and " " in rest:
        target, text = rest.split(" ", 1)
        if not channel_of(target) and bridge.wants_encryption(target):
            # The conversation is encrypted: so is the reply (e2e_bridge).
            send_encrypted(target, text, verb == "ACT", origin)
            return
    if verb in E2E_VERBS:
        # Never echo the text in a CMD_ERROR: it was meant to be encrypted.
        target = rest.split(" ", 1)[0]
        if " " not in rest:
            emit("CMD_ERROR", f"{verb} needs <nick> <text>")
        elif channel_of(target):
            emit("CMD_ERROR", "e2e-channel", verb, f"TO={target}", "E2E is for queries only")
        elif bridge is None:
            emit("CMD_ERROR", "e2e-off", verb, f"TO={target}", "BOT_E2E_KEY is not set")
        else:
            send_encrypted(target, _e2e_unescape(rest.split(" ", 1)[1]), verb == "EACT", origin)
    elif verb == "SAY":
        if " " not in rest:
            emit("CMD_ERROR", "SAY needs <target> <text>", repr(rest))
            return
        target, text = rest.split(" ", 1)
        say("PRIVMSG", target, text, origin)
    elif verb == "ACT":
        if " " not in rest:
            emit("CMD_ERROR", "ACT needs <target> <text>", repr(rest))
            return
        target, text = rest.split(" ", 1)
        say("PRIVMSG", target, text, origin, ACTION, "\x01")
    elif verb == "NOTICE":
        if " " not in rest:
            emit("CMD_ERROR", "NOTICE needs <target> <text>", repr(rest))
            return
        target, text = rest.split(" ", 1)
        say("NOTICE", target, text, origin)
    elif verb == "JOIN":
        send_raw(f"JOIN {rest}", origin)
    elif verb == "PART":
        send_raw(f"PART {rest}", origin)
    elif verb == "WHOIS":
        send_raw(f"WHOIS {rest}", origin)
    elif verb == "QUIT":
        send_raw(f"QUIT :{rest or 'bye'}", origin)
    elif verb == "RAW":
        send_raw(rest, origin)
    elif verb == "FIRST":
        # A guard's defence: deop, kick, undoing a lockout. It jumps the
        # queue, so it takes no chat line: MODE and KICK only.
        if rest.split(" ", 1)[0].upper() not in ("MODE", "KICK"):
            emit("CMD_ERROR", "FIRST takes MODE or KICK only", repr(rest[:40]))
            return
        send_raw(rest, origin, first=True)
    elif verb == "DCC":
        if " " not in rest:
            emit("CMD_ERROR", "DCC needs <nick> <file> [name]", repr(rest))
            return
        parts = rest.split(" ", 2)
        nick, name = parts[0], parts[1].strip()
        offer = parts[2].strip() if len(parts) > 2 and parts[2].strip() else None
        dcc_send(nick, name, origin, offer)
    else:
        emit("CMD_ERROR", "unknown-verb", repr(verb),
             "valid: SAY ACT ESAY EACT NOTICE JOIN PART WHOIS QUIT RAW DCC")


def _start_e2e():
    """Build the E2E bridge when BOT_E2E_KEY is set. Without it the bot stays
    stdlib-only and unchanged: irc-olm is imported here and nowhere else."""
    global bridge, olm_pacing, state_lock
    if not E2E_KEY:
        return
    if not E2E_NETWORK or not E2E_PINS:
        raise ValueError("BOT_E2E_KEY is set: BOT_E2E_NETWORK and BOT_E2E_PINS are required too")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", E2E_NETWORK):
        raise ValueError("BOT_E2E_NETWORK names the state file: letters, digits, '.', '_', '-'")
    import e2e_bridge
    from irc_olm import store
    from irc_olm.engine import Engine
    from irc_olm import pacing

    state = E2E_STATE
    if not state:
        base = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"),
                            "claude-ircbot")
        os.makedirs(base, mode=0o700, exist_ok=True)
        state = os.path.join(base, f"{E2E_NETWORK}.e2e.json")
    # Two processes on one state would encrypt different messages with the same
    # key. Held for as long as we run; the kernel lets go of it however we end.
    lock = open(state + ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state_lock = lock
    except BlockingIOError:
        raise RuntimeError(f"{state} is in use by another process") from None
    pins = e2e_bridge.PinsFile(E2E_PINS, emit)
    engine = Engine(state, store.load_key(E2E_KEY), network=E2E_NETWORK,
                    nick=NICK, ident=IDENT, pins=pins.load())
    # Never past the connection's flood bank, the one the outbox spends too,
    # and 3 lines per 6 s per target for the receiver's CTCP flood limit
    # (irc-olm pacing).
    olm_pacing = pacing
    def write(target, body):
        _paced_write(target, body)
        bridge.on_written(body)     # a challenge that left makes room for the next

    # What the pacer loses after queueing (a challenge too late to answer, a
    # failed write) goes to the bridge, built right below: nothing is queued
    # before it exists.
    pacer = pacing.PacedSender(
        write, pacing.Pacer(fakelag=bank),
        on_lost=lambda nick, msgid, reason: bridge.on_lost(nick, msgid, reason))
    bridge = e2e_bridge.Bridge(
        engine, own_nick=NICK, pins=pins, submit=pacer.submit_all, room=pacer.room, emit=emit,
        log=log, off_list=off_list, fold=fold, channel_of=channel_of)
    emit("E2E_READY", f"KEY={engine.fingerprint}", f"NETWORK={E2E_NETWORK}")


def e2e_ticker_loop():
    """Once a second: pins reload, challenge expiry, engine upkeep."""
    while True:
        time.sleep(1)
        try:
            bridge.tick()
        except Exception as e:
            emit("ERROR", "e2e-tick", repr(e))


def check_config():
    """Fail fast, with a plain message on stderr, on configuration that has no
    default or does not parse. Called by main(), never at import."""
    global _TZ
    missing = [k for k, v in (("IRC_HOST", HOST), ("IRC_NICK", NICK)) if not v]
    if missing:
        sys.exit(f"bot.py: {' and '.join(missing)} must be set in the environment "
                 "(see README, Configuration)")
    if TZ_NAME:
        try:
            _TZ = ZoneInfo(TZ_NAME)
        except (ZoneInfoNotFoundError, ValueError):
            sys.exit(f"bot.py: BOT_TZ={TZ_NAME!r} is not a known time zone (e.g. Europe/Rome)")
    if FLOOD_MODEL not in flood.MODELS:
        sys.exit(f"bot.py: BOT_FLOOD_MODEL={FLOOD_MODEL!r} is not one of "
                 f"{', '.join(flood.MODELS)} (see README, Configuration)")
    if NICKSERV_PASS and not TLS_VERIFY:
        sys.exit("bot.py: a NickServ password and IRC_TLS_VERIFY=0: it would go to whoever answers "
                 "for the server. Remove one of the two")
    if "BOT_RESERVED" in os.environ and not os.path.isfile(RESERVED_FILE):
        sys.exit(f"bot.py: BOT_RESERVED={RESERVED_FILE!r} is not there: nothing would be reserved")
    try:
        ranges = parse_idle(IDLE_SPEC)
    except ValueError as e:
        sys.exit(f"bot.py: {e}")
    with idle_lock:
        IDLE_RANGES.update(ranges)
        idle_state.update({c: None for c in ranges})


def or_die(loop):
    """Run a loop the bot cannot do without. A bot that lost one still answers
    the server's PING and looks well: better to end and be started again."""
    try:
        loop()
    except Exception as e:
        emit("FATAL", loop.__name__, repr(e))
        os._exit(1)


def main():
    global sock, outbox
    check_config()
    load_trust()
    load_dm_allow()
    emit("RESERVED_LOADED", f"N={len(leak_guard.reserved)}")
    _start_e2e()   # before connecting: the 005 that sizes E2E lines comes early
    ctx = ssl.create_default_context()
    if not TLS_VERIFY:
        # Order matters: check_hostname must go first, CERT_NONE with hostname
        # checking still enabled raises ValueError.
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    raw = socket.create_connection(
        (HOST, PORT), timeout=30, source_address=((BIND, 0) if BIND else None)
    )
    # Belt-and-suspenders against silent TCP death (NAT/ISP drops):
    # kernel keepalive probes + app-level recv timeout. Server PINGs us
    # ~3-5min; 420s timeout on recv surfaces a stalled socket as
    # socket.timeout -> reader_loop returns -> systemd Restart=always.
    raw.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    if hasattr(socket, "TCP_KEEPIDLE"):
        raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 60)
        raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 15)
        raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 4)
    sock = ctx.wrap_socket(raw, server_hostname=HOST)
    sock.settimeout(420)
    emit("TLS_OK", HOST, PORT, "verify" if TLS_VERIFY else "NOVERIFY")
    # With E2E on, the bot's own lines leave the E2E pacer the reserve it
    # keeps for challenges, as its own text does (irc_olm.pacing.RESERVE).
    outbox = flood.Outbox(_write, line_price, bank,
                          limit=bank.ceiling - olm_pacing.RESERVE if olm_pacing else None,
                          failed=lambda line, origin, e: _unsent(line, origin, type(e).__name__))
    outbox.start()
    if SASL:
        # Holds registration open until CAP END (sent on 903 only).
        send_raw("CAP REQ :sasl")
    send_raw(f"NICK {NICK}")
    send_raw(f"USER {IDENT} 0 * :{REAL}")
    # Written before the first read: a TLS 1.3 server sends its session
    # tickets right after the handshake, and reading them while another
    # thread writes on the same SSL object corrupts the stream (bad record MAC).
    outbox.drain()

    for loop in (writer_loop, idle_ticker_loop, converge_loop, *([e2e_ticker_loop] if bridge else [])):
        threading.Thread(target=or_die, args=(loop,), daemon=True).start()
    reader_loop()
    connection_lost("disconnected")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except Exception as e:
        emit("FATAL", repr(e))
        sys.exit(1)

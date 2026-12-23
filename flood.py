"""The server's flood control, modelled on our side, and the one queue every
line of a connection leaves by.

A server keeps a clock per client (`since` in its code) that each line the
client sends moves forward by the line's price, in seconds. It parses the
client's lines only while that clock runs less than 10 s ahead of real time;
what arrives past that waits unparsed, and too many waiting bytes disconnect
the client with "Excess Flood". So a line is written only once the clock,
the line's price included, stays within those 10 s (Bank): it is then parsed
as it lands, nothing piles up, and the server's queue limit never comes into
play. Outbox holds the lines, in order, until then.

The 10 s: bahamut src/s_bsd.c (`cptr->since - timeofday < 10`); ircd 2.11
ircd/s_bsd.c client_packet() (`cptr->since - timeofday < MAXPENALTY`,
MAXPENALTY 10 in common/struct_def.h).

The price is the server's, named by BOT_FLOOD_MODEL:

- bahamut: `2 + bytes/120` a line, whatever the line (src/parse.c, parse()),
  in irc_olm.pacing.FakeLag.cost's arithmetic.
- ircd2, IRCnet's ircd 2.11 (read at github.com/ircnet/ircd 0a65170, a
  version IRCnet servers run): `1 + bytes/100` a line, counting the bytes
  after the command (common/parse.c, parse()), plus, once registered, what
  the command's handler returns (parse.c, `cptr->since += ret`). Measured on
  such a server: a burst of `MODE +o`, `+oo` and `+ooo` lines was parsed 4, 7
  and 10 s apart, what this model charges them.
"""
import threading
import time
from collections import deque

CEILING = 10.0
MAXPENALTY = 10


def bahamut(line, registered=True):
    return 2 + (len(line.encode()) + 2) // 120


# What an ircd 2.11 handler returns, at its highest where it varies; a command
# not here is charged MAXPENALTY, what the dear ones return (LIST, INFO, WHO
# without a mask). The source files are ircd/channel.c, s_user.c, s_serv.c.
_PENALTY = {
    "JOIN": 2, "PART": 4, "TOPIC": 3, "INVITE": 3, "LIST": 10,     # channel.c
    "WHOIS": 3, "ISON": 1, "USERHOST": 1, "PING": 1, "PONG": 2,    # s_user.c
    "AWAY": 2, "NICK": 15, "QUIT": 0,
    "LUSERS": 3, "VERSION": 2, "MOTD": 5, "LINKS": 5,              # s_serv.c
}
# parse.c charges the handler's penalty to a registered client only: these
# are the lines that run before. Anything else the server holds until we are
# registered, and runs then, penalty included.
_REGISTRATION = ("PASS", "NICK", "USER", "CAP", "AUTHENTICATE")


def _penalty(cmd, args):
    def count(i):
        return len(args[i].split(",")) if len(args) > i else 1
    if cmd in ("PRIVMSG", "NOTICE"):    # s_user.c m_message: 1 a target
        return count(0)
    if cmd == "MODE":                   # channel.c set_mode: 1 a mode letter, 2 more when applied
        letters = sum(c.isalpha() for c in args[1]) if len(args) > 1 else 0
        return count(0) * max(1, 3 * letters)
    if cmd == "KICK":                   # channel.c m_kick: 1 a nick, 2 more when kicked
        return count(0) * 3 * count(1)
    if cmd == "WHO":                    # s_user.c m_who: 1 a mask, 1 more for a missing
        if not args:                    # channel, MAXPENALTY more for a mask that is
            return MAXPENALTY           # neither a channel nor a nick in use
        return sum(2 if m[:1] in "#&!+" else 1 + MAXPENALTY for m in args[0].split(","))
    return _PENALTY.get(cmd, MAXPENALTY)


def ircd2(line, registered=True):
    cmd, space, params = line.partition(" ")
    cmd = cmd.upper()
    price = 1 + len((params if space else cmd).encode()) // 100
    if registered or cmd not in _REGISTRATION:
        price += _penalty(cmd, params.split(" ") if params else [])
    return price


MODELS = {"bahamut": bahamut, "ircd2": ircd2}


class Bank:
    """The server's clock for our connection, as the seconds it runs ahead.
    The interface and arithmetic of irc_olm.pacing.FakeLag, so the E2E pacer
    can be given this one and both senders spend the same bank."""

    def __init__(self, ceiling=CEILING):
        self.ceiling = ceiling
        self._since = None
        self._lock = threading.Lock()

    def bank(self, now):
        with self._lock:
            return 0.0 if self._since is None else max(0.0, self._since - now)

    def add(self, cost, now):
        with self._lock:
            self._add(cost, now)

    def try_add(self, cost, now, limit=None):
        """Charge `cost` if the bank stays at or under `limit` (the ceiling
        when None), checked and charged in one step."""
        with self._lock:
            if self._room(cost, now, limit) > now:
                return False
            self._add(cost, now)
            return True

    def room_at(self, cost, now, limit=None):
        """The earliest time, not before `now`, at which try_add accepts."""
        with self._lock:
            return self._room(cost, now, limit)

    def _room(self, cost, now, limit):
        # A line dearer than the limit goes at an empty bank.
        if self._since is None:
            return now
        return max(now, self._since + cost - max(self.ceiling if limit is None else limit, cost))

    def _add(self, cost, now):
        self._since = now + cost if self._since is None else max(self._since, now) + cost


class Outbox:
    """A connection's lines, written in the order they were put, each once
    the bank has room for its `price`. `put` never blocks: the thread start()
    runs does the writing, outside the lock. `limit` below the ceiling leaves
    the rest of the bank to another sender (the E2E pacer's urgent lines).
    A write that raises goes to `failed(line, origin, exc)` and the lines
    behind it still go: the thread never dies of one.

    A line put with `first` goes ahead of every line put without it, in
    order among its own kind: a guard's deop of an intruder must not wait
    behind the re-ops a netjoin queued (vjt, 2026-12-21)."""

    def __init__(self, write, price, bank, limit=None, clock=time.monotonic, failed=None):
        self._write = write
        self._failed = failed
        self._price = price
        self._bank = bank
        self.limit = limit
        self._clock = clock
        self._queue = deque()
        self._first = deque()
        self._cv = threading.Condition()
        self._closed = False
        self._writing = False

    def put(self, line, origin=None, first=False):
        """Queue a line; False once closed, and nothing is queued."""
        with self._cv:
            if self._closed:
                return False
            (self._first if first else self._queue).append((line, origin))
            self._cv.notify_all()
            return True

    def offer(self, line, origin=None):
        """Queue a line nobody waits for, only if it goes at once: nothing
        else is queued and the server's clock is not ahead at all. Anybody can
        ask for such lines, as fast as they like; asking then never delays a
        line of ours, nor the next one's. False if it was not taken."""
        with self._cv:
            now = self._clock()
            if self._head() or self._writing or self._bank.room_at(0, now, 0) > now:
                return False
            return self.put(line, origin)

    def due(self, now):
        """Charge and hand back the lines whose turn it is: the first one the
        bank has no room for stops the ones behind it."""
        out = []
        with self._cv:
            while (head := self._head()) and not self._closed:
                if not self._bank.try_add(self._price(head[0][0]), now, self.limit):
                    break
                out.append(head.popleft())
        return out

    def _head(self):
        """The queue whose first line goes next, None when both are empty."""
        return self._first or self._queue or None

    def next_at(self, now):
        """When the next line can go, None with nothing queued."""
        with self._cv:
            head = self._head()
            if head is None:
                return None
            return self._bank.room_at(self._price(head[0][0]), now, self.limit)

    def close(self):
        """Stop for good: the lines still queued are handed back unwritten."""
        with self._cv:
            self._closed = True
            left = list(self._first) + list(self._queue)
            self._first.clear()
            self._queue.clear()
            self._cv.notify_all()
        return left

    def drain(self):
        """Wait until every line put so far is written, or the outbox closed."""
        with self._cv:
            while (self._first or self._queue or self._writing) and not self._closed:
                self._cv.wait()

    def start(self):
        threading.Thread(target=self._run, name="outbox", daemon=True).start()

    def _run(self):
        while True:
            with self._cv:
                while True:
                    if self._closed:
                        return
                    now = self._clock()
                    batch = self.due(now)
                    if batch:
                        break
                    at = self.next_at(now)
                    self._cv.wait(None if at is None else at - now)
                self._writing = True
            for line, origin in batch:
                try:
                    self._write(line, origin)
                except Exception as exc:
                    if self._failed:
                        self._failed(line, origin, exc)
            with self._cv:
                self._writing = False
                self._cv.notify_all()

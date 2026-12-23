"""bot.py under test: an environment of its own, and a TestCase that feeds it
server lines, keeps what it sends and puts its state back."""
import contextlib
import io
import os
import sys
import tempfile
import types
import unittest

TMP = tempfile.mkdtemp()
for var, name in (("BOT_LOG", "bot.log"), ("BOT_FIFO", "bot.send"), ("BOT_TRUST", "bot.trust"),
                  ("BOT_ENV", "missing.env"), ("BOT_STARTUP", "bot.startup"),
                  ("BOT_RESERVED", "bot.reserved"), ("BOT_RESERVED_STORE", "reserved.tsv"),
                  ("BOT_PUBLIC", "bot.public")):
    os.environ[var] = os.path.join(TMP, name)
# No defaults for these in bot.py; the same values in every test file,
# whichever imports bot first.
os.environ["IRC_HOST"] = "irc.example.net"
os.environ["IRC_NICK"] = "claude-bot"
os.environ.pop("BOT_E2E_KEY", None)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bot  # noqa: E402

HOST = "alice.example.org"


class BotCase(unittest.TestCase):
    def setUp(self):
        self._saved = {n: v.copy() if isinstance(v, (dict, set, list)) else v
                       for n, v in vars(bot).items() if not n.startswith("__")}
        self.sent = []
        put = lambda line, origin=None, first=False: self.sent.append(line) or True  # noqa: E731
        bot.outbox = types.SimpleNamespace(put=put, offer=put, close=lambda: [])
        bot.KICK_MAX = 0        # no rejoin after a kick: it would take a timer
        bot.bridge = None
        bot.me = bot.NICK
        bot.trust_rules = [("alice", "*.example.org", "alice"), ("bob", "*.example.org", "bob")]
        for state in (bot.trusted, bot.whois, bot.held, bot.joined, bot.dm_rejected,
                      bot.kick_history):
            state.clear()
        self.out = io.StringIO()
        self._redirect = contextlib.redirect_stdout(self.out)
        self._redirect.__enter__()

    def tearDown(self):
        self._redirect.__exit__(None, None, None)
        if bot.state_lock:
            bot.state_lock.close()
        for n, v in self._saved.items():
            setattr(bot, n, v)

    def server(self, *lines):
        for line in lines:
            bot.handle_server_line(line)

    def says(self, text, target=bot.NICK, nick="alice", person=f"v@{HOST}"):
        self.server(f":{nick}!{person} PRIVMSG {target} :{text}")

    def answer(self, nick="alice", person=f"v@{HOST}", *, chans="#chan",
               proof="307 {me} {nick} :has identified for this nick"):
        """What the server answers to `WHOIS nick`."""
        user, _, host = person.partition("@")
        self.server(f":srv 311 {bot.me} {nick} {user} {host} * :Real Name")
        if chans:
            self.server(f":srv 319 {bot.me} {nick} :{chans}")
        if proof:
            self.server(":srv " + proof.format(me=bot.me, nick=nick))
        self.server(f":srv 318 {bot.me} {nick} :End of WHOIS")

    def verify(self, nick="alice", person=f"v@{HOST}"):
        """`nick` is known: a WHOIS proved it, and we share #chan."""
        bot.joined.add("#chan")
        self.answer(nick, person)

    def stream(self):
        """The events so far, without their [HH:MM] prefix."""
        return [e.split(" ", 1)[1] for e in self.out.getvalue().split("\n") if e]

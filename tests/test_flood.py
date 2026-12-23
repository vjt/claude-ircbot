"""flood.py and bot.py's one outbound path: the servers' prices, the bank, the
outbox, and the bursts that got the bot disconnected for Excess Flood,
replayed against a model of the server that disconnected it."""
import contextlib
import io
import os
import sys
import tempfile
import threading
import types
import unittest

TMP = tempfile.mkdtemp()
for var, name in (("BOT_LOG", "bot.log"), ("BOT_FIFO", "bot.send"), ("BOT_TRUST", "bot.trust"),
                  ("BOT_ENV", "missing.env"), ("BOT_STARTUP", "bot.startup"),
                  ("BOT_RESERVED", "bot.reserved"), ("BOT_RESERVED_STORE", "reserved.tsv"),
                  ("BOT_PUBLIC", "bot.public")):
    os.environ[var] = os.path.join(TMP, name)
# No defaults for these in bot.py; the same values as the other bot tests,
# whichever of them imports bot first.
os.environ["IRC_HOST"] = "irc.example.net"
os.environ["IRC_NICK"] = "claude-bot"
os.environ.pop("BOT_E2E_KEY", None)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bot  # noqa: E402
import flood  # noqa: E402

try:
    from irc_olm import pacing
except ImportError:  # irc-olm is only needed with E2E on (requirements-e2e.txt)
    pacing = None


class PriceTest(unittest.TestCase):
    def test_ircd2_charges_a_mode_what_the_server_was_measured_charging(self):
        # A burst of these was parsed 4, 7 and 10 s apart on an ircd 2.11 server.
        self.assertEqual(flood.ircd2("MODE #channel +o anna"), 4)
        self.assertEqual(flood.ircd2("MODE #channel +oo anna bruno"), 7)
        self.assertEqual(flood.ircd2("MODE #channel +ooo anna bruno cat"), 10)

    def test_ircd2_charges_a_long_privmsg_a_second_more_than_bahamut(self):
        line = "PRIVMSG alice :" + "x" * 436                 # 453 bytes on the wire
        self.assertEqual(flood.ircd2(line), 1 + 4 + 1)       # the bytes, one target
        self.assertEqual(flood.bahamut(line), 2 + 3)

    def test_ircd2_charges_handlers_once_registered(self):
        self.assertEqual(flood.ircd2("NICK claude-bot", registered=False), 1)
        self.assertEqual(flood.ircd2("NICK claude-bot", registered=True), 16)
        # A line that is not registration's own waits for registration on the
        # server and runs then: it pays its handler whenever we wrote it.
        self.assertEqual(flood.ircd2("PRIVMSG #channel :hi", registered=False), 2)

    def test_ircd2_who_of_a_nick_may_cost_a_search(self):
        self.assertEqual(flood.ircd2("WHO #channel"), 1 + 2)
        self.assertEqual(flood.ircd2("WHO anna"), 1 + 1 + flood.MAXPENALTY)
        self.assertEqual(flood.ircd2("KICK #channel anna :bye"), 1 + 3)
        self.assertEqual(flood.ircd2("SOMETHING else"), 1 + flood.MAXPENALTY)

    @unittest.skipIf(pacing is None, "irc-olm not installed")
    def test_bahamut_is_the_e2e_pacers_price(self):
        for line in ("PONG :irc.example.net", "PRIVMSG #channel :" + "y" * 380,
                     "MODE #channel +o anna"):
            self.assertEqual(flood.bahamut(line), pacing.FakeLag.cost(line))


@unittest.skipIf(pacing is None, "irc-olm not installed")
class BankTest(unittest.TestCase):
    def test_does_what_the_e2e_pacers_fakelag_does(self):
        ours, theirs = flood.Bank(), pacing.FakeLag()
        steps = [(0.0, 4, None), (0.0, 4, None), (0.5, 4, None), (1.0, 6, 5.0),
                 (3.0, 12, None), (9.5, 2, 5.0), (30.0, 5, None), (30.1, 5, None)]
        for now, cost, limit in steps:
            self.assertEqual(ours.room_at(cost, now, limit), theirs.room_at(cost, now, limit))
            self.assertEqual(ours.try_add(cost, now, limit), theirs.try_add(cost, now, limit))
            self.assertEqual(ours.bank(now), theirs.bank(now))


class OutboxTest(unittest.TestCase):
    def test_lines_leave_in_order_and_the_first_one_waiting_holds_the_rest(self):
        box = flood.Outbox(None, lambda line: int(line.split()[1]), flood.Bank())
        for cost in (4, 4, 4, 1):
            box.put(f"X {cost}")
        self.assertEqual([line for line, _ in box.due(0.0)], ["X 4", "X 4"])
        self.assertEqual(box.next_at(0.0), 2.0)               # 8 + 4 fits 10 at t=2
        self.assertEqual(box.due(1.9), [])
        self.assertEqual([line for line, _ in box.due(2.0)], ["X 4"])     # 12: X 1 fits at 3
        self.assertEqual(box.due(2.9), [])
        self.assertEqual([line for line, _ in box.due(3.0)], ["X 1"])

    def test_a_first_line_goes_ahead_of_what_is_queued(self):
        # A netjoin queued its re-ops; the deop of an intruder comes later
        # and still leaves next, in order with the other first lines.
        box = flood.Outbox(None, lambda line: 4, flood.Bank())
        for nick in ("anna", "bruno", "cat"):
            box.put(f"MODE #c +o {nick}")
        self.assertEqual([line for line, _ in box.due(0.0)],
                         ["MODE #c +o anna", "MODE #c +o bruno"])
        box.put("MODE #c -o intruder", "guard", first=True)
        box.put("KICK #c intruder :out", "guard", first=True)
        self.assertEqual(box.due(2.0), [("MODE #c -o intruder", "guard")])
        self.assertEqual(box.due(6.0), [("KICK #c intruder :out", "guard")])
        self.assertEqual(box.due(10.0), [("MODE #c +o cat", None)])
        self.assertIsNone(box.next_at(10.0))

    def test_an_offered_line_goes_at_once_or_not_at_all(self):
        clock = types.SimpleNamespace(t=0.0)
        box = flood.Outbox(None, lambda line: 2, flood.Bank(), clock=lambda: clock.t)
        self.assertTrue(box.offer("NOTICE eve :one"))
        self.assertFalse(box.offer("NOTICE eve :two"))              # one is still queued
        self.assertEqual(box.due(0.0), [("NOTICE eve :one", None)])
        self.assertFalse(box.offer("NOTICE eve :three"))            # the clock is ahead
        clock.t = 2.0
        self.assertTrue(box.offer("NOTICE eve :four"))
        self.assertEqual(box.due(2.0), [("NOTICE eve :four", None)])
        clock.t = 9.0
        box.close()
        self.assertFalse(box.offer("NOTICE eve :five"))

    def test_closing_hands_back_first_lines_first(self):
        box = flood.Outbox(None, lambda line: 10, flood.Bank())
        box.put("A")
        box.put("B", first=True)
        self.assertEqual(box.close(), [("B", None), ("A", None)])

    def test_closing_hands_back_what_never_left(self):
        box = flood.Outbox(None, lambda line: 10, flood.Bank())
        box.put("A", "tag")
        box.put("B")
        box.due(0.0)
        self.assertEqual(box.close(), [("B", None)])
        self.assertFalse(box.put("C"))
        self.assertEqual(box.due(100.0), [])

    def test_the_thread_writes_everything_put(self):
        written, done = [], threading.Event()

        def write(line, origin):
            written.append((line, origin))
            if len(written) == 3:
                done.set()
        box = flood.Outbox(write, lambda line: 0, flood.Bank())
        box.start()
        for i in range(3):
            box.put(f"L{i}", "o")
        self.assertTrue(done.wait(5))
        box.drain()
        box.close()
        self.assertEqual(written, [("L0", "o"), ("L1", "o"), ("L2", "o")])


class OutboxThreadTest(unittest.TestCase):
    def test_a_write_that_raises_is_reported_and_the_rest_still_goes(self):
        written, failed, done = [], [], threading.Event()

        def write(line, origin):
            if line == "bad":
                raise OSError("boom")
            written.append(line)
            done.set()
        box = flood.Outbox(write, lambda line: 0, flood.Bank(),
                           failed=lambda line, origin, e: failed.append((line, type(e))))
        box.start()
        box.put("bad")
        box.put("good")
        self.assertTrue(done.wait(5))
        box.close()
        self.assertEqual((written, failed), (["good"], [("bad", OSError)]))


class Ircd211:
    """How an ircd 2.11 server takes one client's lines (github.com/ircnet/ircd
    0a65170, ircd/s_bsd.c). Each turn of its loop parses what waits while the
    client's clock runs under MAXPENALTY (10 s) ahead (client_packet), and
    reads the socket only while it runs under MAXPENALTY + 1 (read_message);
    on a read, more than CLIENT_FLOOD (1000 bytes, support/config.h.dist)
    unparsed is Excess Flood (read_packet). Its clock is in whole seconds
    (timeofday). Everything written since the last turn lands in one read,
    the worst case. The prices are the server's, not flood.py's: the MODE
    ones as measured on a live server, a PRIVMSG's from common/parse.c and
    s_user.c m_message."""

    def __init__(self):
        self.since = 0
        self.recvq, self.kernel, self.parsed = [], [], []
        self.flooded = None
        self.waited = 0          # turns that ended with lines unparsed

    @staticmethod
    def price(line):
        cmd, _, params = line.partition(" ")
        if cmd == "MODE":
            return {1: 4, 2: 7, 3: 10}[params.split()[1].count("o")]
        assert cmd == "PRIVMSG", line
        return 1 + len(params.encode()) // 100 + 1

    def turn(self, t, arrived):
        now = int(t)
        self._parse(now)
        self.kernel += arrived
        if self.kernel and self.since - now < 11:
            self.since = max(self.since, now)
            self.recvq += self.kernel
            self.kernel = []
            if self.flooded is None and sum(len(x.encode()) + 2 for x in self.recvq) > 1000:
                self.flooded = t
            self._parse(now)
        self.waited += bool(self.recvq)

    def _parse(self, now):
        while self.recvq and self.since - now < 10:
            line = self.recvq.pop(0)
            self.since += self.price(line)
            self.parsed.append(line)


# A netjoin: a sidecar ops everyone it knows at once, one MODE a nick or a
# few. Its line lengths are those of the burst the bot was disconnected for.
NETJOIN = [
    "MODE #second +o anna",
    "MODE #channel +o anna",
    "MODE #channel +o bruno",
    "MODE #channel +ooo cat dave_away elizabeth",
    "MODE #channel +oo frederick_xyz giovanni",
    "MODE #channel +o hieronymus_bos",
    "MODE #channel +o ingeborg_x",
    "MODE #channel +o jan",
    "MODE #channel +o katherine",
    "MODE #channel +o leopold_x",
    "MODE #channel +o maximilia",
    "MODE #channel +o nadia",
    "MODE #channel +o oscar",
    "MODE #channel +o piet",
    "MODE #channel +o quincy",
]


def e2e_message(msgid, lengths):
    """An encrypted message's lines to alice, each `lengths[i]` bytes on the wire."""
    total = len(lengths)
    out = []
    for i, size in enumerate(lengths, 1):
        head = f"\x01E2E MSG {msgid} {i}/{total} AAAAAAAAAAA * "
        out.append(head + "x" * (size - 2 - len("PRIVMSG alice :") - len(head) - 1) + "\x01")
    return out


@unittest.skipIf(pacing is None, "irc-olm not installed")
class BurstTest(unittest.TestCase):
    """bot.py's outbox and its E2E pacer, sharing one bank, under the ircd2
    model, against the server; and the wiring they replace, which the server
    disconnected."""

    def setUp(self):
        names = ("FLOOD_MODEL", "registered", "bank", "olm_pacing", "_write", "time")
        self._saved = {n: getattr(bot, n) for n in names}
        self.now = 0.0
        self.wire = []
        bot.FLOOD_MODEL, bot.registered, bot.olm_pacing = "ircd2", True, pacing
        bot.bank = flood.Bank()
        bot._write = lambda line, origin, raising=False: self.wire.append(line)
        bot.time = types.SimpleNamespace(monotonic=lambda: self.now)

    def tearDown(self):
        for n, v in self._saved.items():
            setattr(bot, n, v)

    def run_server(self, plain_at, e2e_at, paced, until=400.0):
        """Feed the server for `until` seconds: plain lines put at their time,
        encrypted messages (lines, lane) submitted to the pacer at theirs.
        `paced`: today's bot.py; else the old one, which wrote the plain lines
        at once and only charged them, at bahamut's price, and topped up
        nothing."""
        server = Ircd211()
        outbox = flood.Outbox(bot._write, bot.line_price, bot.bank,
                              limit=bot.bank.ceiling - pacing.RESERVE)
        pacer = pacing.Pacer(fakelag=bot.bank)
        plain = sorted(plain_at, key=lambda x: x[0])     # stable: same-time lines keep their order
        e2e = sorted(e2e_at, key=lambda x: x[0])
        step = 0.1
        for tick in range(int(until / step)):
            self.now = t = tick * step
            while plain and plain[0][0] <= t:
                line = plain.pop(0)[1]
                if paced:
                    outbox.put(line)
                else:
                    bot.bank.add(flood.bahamut(line), t)
                    self.wire.append(line)
            while e2e and e2e[0][0] <= t:
                _, lines, lane = e2e.pop(0)
                self.assertTrue(pacer.submit("alice", lines, lane=lane))
            if paced:
                for line, origin in outbox.due(t):
                    bot._write(line, origin)
            for target, body in pacer.due(t):
                if paced:
                    bot._paced_write(target, body)
                else:
                    self.wire.append(f"PRIVMSG {target} :{body}")
            server.turn(t, self.wire)
            self.wire = []
        return server

    def test_a_netjoin_then_a_challenge(self):
        # 41 s into the netjoin's ops a line asks for a challenge, four lines
        # to the four devices of its author: urgent, the pacer's whole bank.
        chal = e2e_message("MsgId012345", [453, 453, 453, 200])
        plain, e2e = [(0.0, line) for line in NETJOIN], [(41.0, chal, pacing.Lane.URGENT)]

        old = self.run_server(plain, e2e, paced=False)
        self.assertIsNotNone(old.flooded)        # what happened: Excess Flood,
        self.assertEqual(int(old.flooded), 43)   # two seconds after its first two lines

        bot.bank = flood.Bank()
        new = self.run_server(plain, e2e, paced=True)
        self.assertIsNone(new.flooded)
        self.assertEqual(new.waited, 0)          # every line parsed as it landed
        self.assertEqual([x for x in new.parsed if x.startswith("MODE")], NETJOIN)
        self.assertEqual([x.split(":", 1)[1] for x in new.parsed if x.startswith("PRIVMSG")],
                         chal)

    def test_a_stream_of_encrypted_replies(self):
        # The pacer alone, long replies back to back: at bahamut's price the
        # server's clock gains a second a line until lines wait unparsed.
        e2e = [(0.0, e2e_message(f"MsgId{i:06d}", [453, 453, 453, 135]), pacing.Lane.TEXT)
               for i in range(6)]

        old = self.run_server([], e2e, paced=False)
        self.assertGreater(old.waited, 0)

        bot.bank = flood.Bank()
        new = self.run_server([], e2e, paced=True)
        self.assertIsNone(new.flooded)
        self.assertEqual(new.waited, 0)
        self.assertEqual(len(new.parsed), 24)


class LinkTest(unittest.TestCase):
    """What becomes of a line the connection can no longer carry."""

    def setUp(self):
        names = ("outbox", "link_up", "sock", "FLOOD_MODEL", "registered", "NICKSERV_PASS")
        self._saved = {n: getattr(bot, n) for n in names}
        self.out = io.StringIO()
        self._redirect = contextlib.redirect_stdout(self.out)
        self._redirect.__enter__()

    def tearDown(self):
        self._redirect.__exit__(None, None, None)
        for n, v in self._saved.items():
            setattr(bot, n, v)

    def events(self, kind):
        return [e.split(" ", 1)[1] for e in self.out.getvalue().splitlines()
                if e.split(" ")[1:2] == [kind]]

    def test_lines_queued_when_the_server_closes_are_reported_by_verb_and_target(self):
        bot.NICKSERV_PASS = "hunter2"
        bot.outbox = flood.Outbox(None, lambda line: 10, flood.Bank())
        bot.send_raw("PRIVMSG #channel :first, written")
        bot.outbox.due(0.0)
        bot.send_raw("PRIVMSG #channel :second, never written")
        bot.send_raw("PRIVMSG NickServ :IDENTIFY hunter2")
        bot.handle_server_line("ERROR :Closing Link: claude-bot[h] (Excess Flood)")
        self.assertFalse(bot.link_up)
        self.assertEqual(self.events("UNSENT"), [
            "UNSENT PRIVMSG TO=#channel WHY=server-error",
            "UNSENT PRIVMSG TO=NickServ WHY=server-error"])
        self.assertNotIn("hunter2", self.out.getvalue())
        bot.send_raw("JOIN #channel")                       # after: nowhere to queue it
        self.assertEqual(self.events("UNSENT")[-1], "UNSENT JOIN TO=#channel WHY=no-link")

    def test_fifo_first_jumps_the_queue_for_mode_and_kick_only(self):
        bot.outbox = flood.Outbox(None, lambda line: 10, flood.Bank())
        bot.process_cmd("RAW:guard MODE #c +o anna")
        bot.process_cmd("FIRST:guard MODE #c -o intruder")
        bot.process_cmd("FIRST:guard PRIVMSG #c :jumping the queue")
        self.assertEqual(self.events("CMD_ERROR"),
                         ["CMD_ERROR FIRST takes MODE or KICK only 'PRIVMSG #c :jumping the queue'"])
        self.assertEqual(bot.outbox.close(), [("MODE #c -o intruder", "guard"),
                                              ("MODE #c +o anna", "guard")])

    def test_what_strangers_ask_for_never_delays_us(self):
        bot.outbox = flood.Outbox(None, bot.line_price, flood.Bank())
        for i in range(200):
            bot.handle_server_line(f":n{i}!u@h.example PRIVMSG claude-bot :\x01VERSION\x01")
            bot.handle_server_line(f":n{i}!u@h.example PRIVMSG claude-bot :\x01PING {i}\x01")
            bot.handle_server_line(f":n{i}!u@h.example PRIVMSG claude-bot :hello")
        self.assertEqual(len(bot.dm_rejected), 0)
        bot.send_raw("PRIVMSG #channel :ours")
        bot.handle_server_line("PING :irc.example.net")
        self.assertEqual(bot.outbox.close(), [("PONG :irc.example.net", None),
                                              ("NOTICE n0 :\x01VERSION claude-code PoC\x01", None),
                                              ("PRIVMSG #channel :ours", None)])

    def test_nothing_is_written_once_the_link_is_down(self):
        written = []
        bot.sock = types.SimpleNamespace(sendall=written.append)
        bot.link_up = False
        bot._write("PRIVMSG #channel :hello", None)
        with self.assertRaises(ConnectionError):
            bot._write("PRIVMSG alice :\x01E2E MSG ...\x01", None, raising=True)
        self.assertEqual(written, [])
        self.assertEqual(len(self.events("UNSENT")), 2)

    def test_a_line_the_server_refuses_is_an_event(self):
        bot.handle_server_line(":irc.example.net 404 claude-bot #channel :Cannot send to channel")
        bot.handle_server_line(":irc.example.net 451 * PRIVMSG :You have not registered")
        self.assertEqual(self.events("IRC_ERROR"), [
            "IRC_ERROR 404 #channel Cannot send to channel",
            "IRC_ERROR 451 PRIVMSG You have not registered"])

    def test_a_penalty_server_under_the_bahamut_model_is_flagged(self):
        line = ":irc.example.net 005 claude-bot PENALTY FNC WHOX :are supported by this server"
        bot.FLOOD_MODEL = "bahamut"
        bot.handle_server_line(line)
        self.assertEqual(len(self.events("FLOOD_MODEL_MISMATCH")), 1)
        bot.FLOOD_MODEL = "ircd2"
        bot.handle_server_line(line)
        self.assertEqual(len(self.events("FLOOD_MODEL_MISMATCH")), 1)

    def test_an_unknown_model_stops_the_bot(self):
        bot.FLOOD_MODEL = "hybrid"
        with self.assertRaises(SystemExit) as cm:
            bot.check_config()
        self.assertIn("BOT_FLOOD_MODEL", str(cm.exception.code))


if __name__ == "__main__":
    unittest.main()

"""What the bot is meant to be, its nick, identified, in its channels, and how
it gets there from wherever a reconnect leaves it (bot.converge)."""
import threading
import unittest

from harness import BotCase, bot

GHOST = f"PRIVMSG NickServ :GHOST {bot.NICK} pw"
IDENTIFY = "PRIVMSG NickServ :IDENTIFY pw"
STARTUP = ["# ours", "RAW SILENCE +*!*@noise.example", "",
           "RAW PRIVMSG ChanServ :INVITE #private", "JOIN #private", "JOIN #chan"]
RUN = ["SILENCE +*!*@noise.example", "PRIVMSG ChanServ :INVITE #private", "JOIN #private",
       "JOIN #chan"]


class ConvergeTest(BotCase):
    def setUp(self):
        super().setUp()
        bot.registered, bot.startup_done, bot.converge_shown = False, False, "ok"
        bot.identity.clear()
        bot.converge_now = threading.Event()
        bot.NICKSERV_PASS, bot.SASL = "pw", False
        self.startup(STARTUP)

    def startup(self, lines):
        with open(bot.STARTUP_FILE, "w") as f:
            f.write("\n".join(lines) + "\n")

    def step(self, tick=False):
        """One pass, if the loop would make one now: what it sent."""
        if tick or (bot.registered and bot.converge_now.is_set()):
            bot.converge_now.clear()
            bot.converge(tick)
        sent, self.sent[:] = self.sent[:], []
        return sent

    def connect(self, nick=bot.NICK):
        self.server(f":srv 001 {nick} :Welcome")
        return self.step()

    def connect_into_our_ghost(self):
        self.server(f":srv 433 * {bot.NICK} :Nickname is already in use.")
        tmp = self.sent.pop().removeprefix("NICK ")
        self.assertTrue(tmp.startswith(f"{bot.NICK}-"))
        return tmp, self.connect(tmp)

    def test_with_a_password_the_channels_wait_for_the_identity(self):
        self.assertEqual(self.connect(), [IDENTIFY])
        self.server(f":NickServ!s@services.example.net NOTICE {bot.NICK} :what a nice password")
        self.assertEqual(self.step(), [])           # its words prove nothing
        self.server(f":{bot.NICK} MODE {bot.NICK} :+ir")
        self.assertEqual(self.step(), RUN)
        self.server(f":srv 900 {bot.NICK} a!b@c acct :You are now logged in")
        self.assertEqual(self.step(), [])           # known already
        self.assertEqual(self.stream()[-1], "STARTUP_DONE 4")

    def test_without_a_password_they_do_not(self):
        bot.NICKSERV_PASS = ""
        self.assertEqual(self.connect(), RUN)

    def test_services_away_at_connect(self):
        self.assertEqual(self.connect(), [IDENTIFY])
        self.server(f":srv 401 {bot.NICK} NickServ :No such nick/channel")
        self.assertEqual(self.step(), [])
        self.assertEqual(self.step(tick=True), [IDENTIFY, *RUN])
        self.assertIn("CONVERGE not-identified missing=#chan,#private", self.stream())
        self.assertFalse(any(e.startswith("IRC_ERROR") for e in self.stream()))
        for chan in ("#chan", "#private"):
            self.server(f":{bot.NICK}!c@h JOIN :{chan}")
        self.assertEqual(self.step(tick=True), [IDENTIFY])      # still away
        self.server(f":NickServ!s@services.example.net MODE {bot.NICK} +r")
        self.assertEqual(self.step(), [])
        self.assertEqual(self.step(tick=True), [])
        self.assertEqual(self.stream()[-1], "CONVERGE ok")

    def test_only_what_is_missing_is_asked_for_again(self):
        self.connect()
        self.server(f":{bot.NICK} MODE {bot.NICK} :+r", f":{bot.NICK}!c@h JOIN :#Chan")
        self.step()
        self.assertEqual(self.step(tick=True), RUN[1:3])
        self.assertEqual(self.step(tick=True), RUN[1:3])
        self.assertEqual([e for e in self.stream() if e.startswith("CONVERGE")],
                         ["CONVERGE missing=#private"])

    def test_our_ghost_is_killed_and_the_nick_taken_back(self):
        tmp, sent = self.connect_into_our_ghost()
        self.assertEqual(sent, [GHOST])
        self.server(f":NickServ!s@services.example.net NOTICE {tmp} :fatto")
        self.assertEqual(self.step(), [f"NICK {bot.NICK}"])
        self.server(f":srv 433 {tmp} {bot.NICK} :Nickname is already in use.")  # too soon
        self.assertEqual(self.step(), [])
        self.assertEqual(self.step(tick=True)[:2], [GHOST, f"NICK {bot.NICK}"])
        self.server(f":{tmp}!c@h NICK :{bot.NICK}")
        self.assertEqual(self.step(), [IDENTIFY])
        self.assertIn(f"CONVERGE nick={tmp} not-identified missing=#chan,#private", self.stream())

    def test_the_password_goes_where_it_is_told(self):
        bot.NICKSERV = "NickServ@services.example.net"
        bot.SERVICES_HOST = "services.example.net"
        tmp, sent = self.connect_into_our_ghost()
        self.assertEqual(sent, [GHOST.replace("NickServ", bot.NICKSERV)])
        self.server(f":NickServ!x@evil.example NOTICE {tmp} :done")
        self.assertEqual(self.step(), [])
        self.server(f":NickServ!s@services.example.net NOTICE {tmp} :done")
        self.assertEqual(self.step(), [f"NICK {bot.NICK}"])
        self.server(f":{tmp}!c@h NICK :{bot.NICK}")
        self.assertEqual(self.step(), [IDENTIFY.replace("NickServ", bot.NICKSERV)])

    def test_no_password_over_a_link_nobody_checked(self):
        bot.TLS_VERIFY = False
        with self.assertRaises(SystemExit) as cm:
            bot.check_config()
        self.assertIn("IRC_TLS_VERIFY", str(cm.exception.code))

    def test_without_services_the_nick_comes_back_too(self):
        bot.NICKSERV_PASS = ""
        tmp, sent = self.connect_into_our_ghost()
        self.assertEqual(sent, RUN)
        for chan in ("#chan", "#private"):
            self.server(f":{tmp}!c@h JOIN :{chan}")
        self.assertEqual(self.step(tick=True), [f"NICK {bot.NICK}"])
        self.server(f":{tmp}!c@h NICK :{bot.NICK}")
        self.assertEqual(self.step(tick=True), [])

    def test_under_sasl_we_are_identified_from_the_start(self):
        bot.SASL = True
        self.server(":srv 903 * :SASL authentication successful")
        self.assertEqual(self.sent.pop(), "CAP END")
        tmp, sent = self.connect_into_our_ghost()
        self.assertEqual(sent, [GHOST])
        self.server(f":{tmp}!c@h NICK :{bot.NICK}")     # an account outlives a nick
        self.assertEqual(self.step(), RUN)

    def test_an_identity_that_ends_is_asked_for_again(self):
        self.connect()
        self.server(f":{bot.NICK} MODE {bot.NICK} :+r")
        self.step()
        self.server(f":{bot.NICK} MODE {bot.NICK} :-r+w")
        self.assertEqual(self.step(), [IDENTIFY])

    def test_a_nick_refused_to_someone_else_is_an_event(self):
        self.connect_into_our_ghost()
        self.server(f":srv 433 {bot.me} {bot.NICK} :Nickname is already in use.")
        self.server(f":srv 433 {bot.me} other :Nickname is already in use.")
        self.assertEqual([e for e in self.stream() if e.startswith("NICK_ERROR")],
                         [f"NICK_ERROR 433 * {bot.NICK} :Nickname is already in use.",
                          f"NICK_ERROR 433 {bot.me} other :Nickname is already in use."])

    def test_an_invite_to_a_channel_of_ours_is_accepted(self):
        for nick, chan, sent in (("ChanServ", "#private", ["JOIN #private"]),
                                 ("eve", "#elsewhere", [])):
            self.server(f":{nick}!x@example.net INVITE {bot.NICK} :{chan}")
            self.assertEqual(self.step(), sent)

    def test_we_are_who_the_server_says(self):
        bot.NICKSERV_PASS = ""
        tmp, _ = self.connect_into_our_ghost()
        self.server(f":{tmp}!c@h JOIN :#chan", f":op!o@h KICK #chan {bot.NICK} :out, ghost")
        self.assertIn("#chan", bot.joined)
        self.server(f":op!o@h KICK #chan {tmp} :out")
        self.assertNotIn("#chan", bot.joined)
        self.assertTrue(self.stream()[-1].startswith("KICK_GIVEUP #chan op"))

    def test_the_loop_passes_when_told_and_at_every_tick(self):
        passes, done = [], threading.Event()

        def converge(tick):
            passes.append(tick)
            if len(passes) == 3:
                done.set()
                raise SystemExit            # the end of this test's loop
        bot.converge, bot.CONVERGE_SECS = converge, 0.2
        bot.registered = True
        bot.converge_now.set()
        t = threading.Thread(target=bot.converge_loop, daemon=True)
        t.start()
        self.assertTrue(done.wait(10))
        t.join(5)
        self.assertEqual(passes, [False, True, True])


if __name__ == "__main__":
    unittest.main()

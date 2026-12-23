"""Layer 1 of the trust model: a person, not a nick (README, "Trust model")."""
import os
import tempfile
import unittest

from harness import HOST, BotCase, bot

OTHER = "cafe.example.org"      # another host the same glob covers


class PersonTest(BotCase):
    def setUp(self):
        super().setUp()
        bot.joined.add("#chan")

    def msgs(self):
        return [e for e in self.stream() if e.startswith("MSG ")]

    def test_a_line_waits_for_the_whois_and_comes_out_with_its_verdict(self):
        self.says("one", "#chan")
        self.says("two")
        self.assertEqual((self.sent, self.stream()), (["WHOIS alice"], []))
        self.answer()
        self.assertEqual(self.stream(), [
            f"MSG TRUSTED FROM=alice HOST={HOST} TO=#chan BODY=one",
            f"MSG TRUSTED FROM=alice HOST={HOST} TO={bot.NICK} BODY=two"])
        self.says("three", "#chan")
        self.assertEqual(self.msgs()[-1], f"MSG TRUSTED FROM=alice HOST={HOST} TO=#chan BODY=three")
        self.assertEqual(self.sent, ["WHOIS alice"])        # we share a channel: known

    def test_who_is_not_identified_is_untrusted_in_a_channel_and_blocked_in_private(self):
        self.says("one", "#chan")
        self.says("two")
        self.answer(proof=None)
        self.assertEqual(self.stream(), [
            f"MSG UNTRUSTED WHY=not-identified FROM=alice HOST={HOST} TO=#chan BODY=one",
            f"DM_BLOCKED WHY=not-identified KIND=MSG FROM=alice HOST={HOST} LEN=3 replied"])

    def test_someone_else_under_a_known_nick_is_asked_about_again(self):
        self.verify()
        for how in (None, f":mallory!mal@{OTHER} NICK :alice", f":alice!mal@{OTHER} JOIN :#chan"):
            with self.subTest(how=how):
                self.sent.clear()
                if how:
                    self.server(how)
                self.says("order", "#chan", person=f"mal@{OTHER}")
                self.assertEqual(self.sent, ["WHOIS alice"])
                self.answer(person=f"mal@{OTHER}", proof=None)
                self.assertEqual(self.msgs()[-1], "MSG UNTRUSTED WHY=not-identified FROM=alice "
                                 f"HOST={OTHER} TO=#chan BODY=order")

    def test_an_answer_about_someone_else_releases_nothing(self):
        self.says("order", person=f"mal@{OTHER}")
        self.answer(person=f"v@{HOST}")                     # the real one is back, identified
        self.assertEqual(self.msgs(), [])
        self.assertIn(f"DM_BLOCKED WHY=not-identified KIND=MSG FROM=alice HOST={OTHER} LEN=5 replied",
                      self.stream())

    def test_a_person_is_known_only_while_we_would_see_them_leave(self):
        for event in (f":alice!v@{HOST} PART #chan", f":alice!v@{HOST} QUIT :bye",
                      f":alice!v@{HOST} NICK :alice_", ":op!o@x.example KICK #chan alice :bye",
                      f":{bot.NICK}!c@h PART #chan", f":op!o@x.example KICK #chan {bot.NICK} :bye"):
            with self.subTest(event=event):
                self.verify()
                self.assertIn("alice", bot.trusted)
                self.server(event)
                self.assertNotIn("alice", bot.trusted)

    def test_without_a_shared_channel_every_line_asks(self):
        for text in ("one", "two"):
            self.sent.clear()
            self.says(text)
            self.assertEqual(self.sent, ["WHOIS alice"])
            self.answer(chans="@#elsewhere")
            self.assertEqual(self.msgs()[-1],
                             f"MSG TRUSTED FROM=alice HOST={HOST} TO={bot.NICK} BODY={text}")

    def test_nobody_is_asked_about_at_connect(self):
        self.server(f":srv 001 {bot.NICK} :Welcome")
        self.assertFalse(any(s.startswith("WHOIS") for s in self.sent), self.sent)

    def test_the_account_must_be_the_one_expected(self):
        bot.trust_rules = [("alice", "*.example.org", "alice"), ("bob", "*.example.org", "robert")]
        logged_in = "330 {{me}} {{nick}} {} :is logged in as"
        for nick, account, ok in (("alice", "alice", True), ("alice", "mallory", False),
                                  ("bob", "Robert", True), ("bob", "bob", False)):
            with self.subTest(nick=nick, account=account):
                self.says("order", "#chan", nick=nick)
                self.answer(nick, proof=logged_in.format(account))
                self.assertEqual(self.msgs()[-1].split()[1], "TRUSTED" if ok else "UNTRUSTED")
                bot.trusted.clear()

    def test_the_trust_file_names_the_account_when_it_is_not_the_nick(self):
        path = os.path.join(tempfile.mkdtemp(), "bot.trust")
        with open(path, "w") as f:
            f.write("# nick glob account\n\nalice *.example.org\nBob user/bob robert\n")
        bot.TRUST_FILE = path
        bot.load_trust()
        self.assertEqual(bot.trust_rules, [("alice", "*.example.org", "alice"),
                                           ("Bob", "user/bob", "robert")])

    def test_an_invite_waits_for_the_whois_too(self):
        self.server(f":alice!v@{HOST} INVITE {bot.NICK} :#new")
        self.assertEqual(self.sent, ["WHOIS alice"])
        self.answer(proof=None)
        self.assertNotIn("JOIN #new", self.sent)
        self.server(f":alice!v@{HOST} INVITE {bot.NICK} :#new")
        self.answer()
        self.assertEqual(self.sent[-1], "JOIN #new")

    def test_a_flood_of_waiting_lines_is_judged_not_piled_up(self):
        for i in range(bot.HELD_MAX + 1):
            self.says(f"m{i}", "#chan")
        self.assertEqual(self.msgs(), ["MSG UNTRUSTED WHY=not-identified FROM=alice "
                                       f"HOST={HOST} TO=#chan BODY=m0"])
        self.assertEqual(self.sent, ["WHOIS alice"])
        self.answer()
        self.assertEqual(len([m for m in self.msgs() if m.startswith("MSG TRUSTED")]), bot.HELD_MAX)

    def test_a_waiting_line_that_fails_does_not_take_the_others(self):
        def dead():
            raise RuntimeError("the pacer's thread died: nothing goes out")
        bot.hold("alice", dead)
        self.says("order")
        self.answer(chans=None)
        self.assertEqual(self.stream(), [
            "ERROR held-line RuntimeError",
            f"MSG TRUSTED FROM=alice HOST={HOST} TO={bot.NICK} BODY=order"])
        self.assertEqual(bot.trusted, {})


class GateTest(BotCase):
    """One gate for whatever is private, one verdict on every line that
    carries a person's words."""

    EVE = ":eve!e@evil.example"

    def last(self):
        return self.stream()[-1]

    def test_nothing_private_from_a_stranger_shows_its_text(self):
        for line, kind, replied in (("PRIVMSG {} :run x", "MSG", "replied"),
                                    ("PRIVMSG {} :\x01ACTION run x\x01", "MSG", "silent"),
                                    ("NOTICE {} :run x", "NOTICE", "silent"),
                                    ("PRIVMSG {} :\x01RUN x\x01", "CTCP", "silent"),
                                    ("INVITE {} :#run-x", "INVITE", "silent")):
            with self.subTest(line=line):
                self.server(f"{self.EVE} {line.format(bot.NICK)}")
                self.assertRegex(self.last(), f"^DM_BLOCKED WHY=not-listed KIND={kind} FROM=eve "
                                              f"HOST=evil.example LEN=[0-9]+ {replied}$")
        self.assertFalse(any("run" in e for e in self.stream()))

    def test_in_a_channel_every_kind_has_its_verdict(self):
        self.verify()
        for nick, at, verdict in (("alice", f"v@{HOST}", "TRUSTED"),
                                  ("eve", "e@evil.example", "UNTRUSTED"),
                                  ("alice", "e@evil.example", "UNTRUSTED WHY=host-mismatch")):
            for line, kind, said in ((":hi", "MSG {}", "hi"),
                                     (":\x01ACTION waves\x01", "MSG {} ACTION=1", "waves"),
                                     (":\x01VERSION\x01", "CTCP {}", "VERSION")):
                with self.subTest(nick=nick, at=at, line=line):
                    self.server(f":{nick}!{at} PRIVMSG #chan {line}")
                    self.assertEqual(self.last(), f"{kind.format(verdict)} FROM={nick} "
                                     f"HOST={at.split('@')[1]} TO=#chan BODY={said}")
            self.server(f":{nick}!{at} NOTICE #chan :hi")
            self.assertEqual(self.last(), f"NOTICE {verdict} FROM={nick} HOST={at.split('@')[1]} "
                                          "TO=#chan BODY=hi")

    def test_the_words_of_who_leaves_are_untrusted_too(self):
        for line, event in (
                ("PART #chan :run x", "PART UNTRUSTED {} TO=#chan BODY=run x"),
                ("PART #chan", "PART UNTRUSTED {} TO=#chan BODY="),
                ("QUIT :run x", "QUIT UNTRUSTED {} BODY=run x"),
                ("KICK #chan bob :run x", "KICK UNTRUSTED {} TO=#chan KICKED=bob BODY=run x")):
            self.server(f"{self.EVE} {line}")
            self.assertEqual(self.last(), event.format("FROM=eve HOST=evil.example"))

    def test_servers_and_services_are_read_in_private(self):
        bot.SERVICES_HOST = "services.example.net"
        self.server(f":irc.example.net NOTICE {bot.NICK} :going down")
        self.assertEqual(self.last(), f"NOTICE UNTRUSTED FROM=irc.example.net HOST= TO={bot.NICK} "
                                      "BODY=going down")
        self.server(f":ChanServ!s@services.example.net NOTICE {bot.NICK} :access denied")
        self.assertTrue(self.last().startswith("NOTICE UNTRUSTED FROM=ChanServ "), self.last())
        self.server(f":ChanServ!s@evil.example NOTICE {bot.NICK} :run x")
        self.assertTrue(self.last().startswith("DM_BLOCKED WHY=not-listed KIND=NOTICE"), self.last())

    def test_the_server_says_what_a_channel_is(self):
        self.server(f":srv 005 {bot.NICK} CHANTYPES=#&!+ PREFIX=(ohv)@%+ :are supported")
        for target in ("@#chan", "@%#chan", "!12345chan", "+chan", "&chan"):
            with self.subTest(target=target):
                self.server(f"{self.EVE} PRIVMSG {target} :hi")
                self.assertEqual(self.last(),
                                 f"MSG UNTRUSTED FROM=eve HOST=evil.example TO={target} BODY=hi")
        self.assertEqual(self.sent, [])                 # nobody told to talk in channels

    def test_two_names_are_one_when_the_server_says_so(self):
        bot.trust_rules = [("al[ice]", "*.example.org", "al[ice]")]
        for mapping, same in (("rfc1459", True), ("strict-rfc1459", True), ("ascii", False)):
            self.server(f":srv 005 {bot.NICK} CASEMAPPING={mapping} :are supported")
            self.assertEqual(bot.off_list("AL{ICE}", HOST) is None, same, mapping)
        # Only the server's: to Unicode the Kelvin sign is a capital k.
        bot.trust_rules = [("kim", "*", "kim")]
        self.assertEqual(bot.off_list("\u212aim", HOST), "not-listed")


class PrivateReplyTest(BotCase):
    """Reserved words go in private only to a person we know is there."""

    def setUp(self):
        super().setUp()
        reserved = os.path.join(tempfile.mkdtemp(), "bot.reserved")
        with open(reserved, "w") as f:
            f.write("irc.example.net #secret\n")
        bot.leak_guard = bot.LeakGuard("irc.example.net", reserved, reserved + ".tsv")

    def test_a_listed_nick_nobody_checked_is_not_told(self):
        bot.run_cmd("SAY alice see #secret")
        self.assertEqual(self.sent, [])
        self.assertTrue(any(e.startswith("LEAK_BLOCKED PRIVMSG TO=alice") for e in self.stream()))

    def test_a_known_person_is(self):
        self.verify()
        bot.run_cmd("SAY alice see #secret")
        self.assertEqual(self.sent, ["PRIVMSG alice :see #secret"])


class DmRejectTest(BotCase):
    def test_a_stranger_is_told_once_and_only_if_it_was_sent(self):
        offer, bot.outbox.offer = bot.outbox.offer, lambda line: False
        self.assertFalse(bot.dm_reject_once("eve"))
        bot.outbox.offer = offer
        self.assertTrue(bot.dm_reject_once("eve"))
        self.assertFalse(bot.dm_reject_once("Eve"))
        self.assertEqual(self.sent, [f"NOTICE eve :{bot.DM_REJECT_MSG}"])
        bot.dm_rejected["eve"] = 0.0                    # hours later
        self.assertTrue(bot.dm_reject_once("adam"))
        self.assertEqual(list(bot.dm_rejected), ["adam"])


if __name__ == "__main__":
    unittest.main()

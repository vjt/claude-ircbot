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
            f"DM_BLOCKED WHY=not-identified FROM=alice HOST={HOST} LEN=3 replied"])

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
        self.assertIn(f"DM_BLOCKED WHY=not-identified FROM=alice HOST={OTHER} LEN=5 replied",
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
        self.assertTrue(any(e.startswith("LEAK_BLOCKED SAY TO=alice") for e in self.stream()))

    def test_a_known_person_is(self):
        self.verify()
        bot.run_cmd("SAY alice see #secret")
        self.assertEqual(self.sent, ["PRIVMSG alice :see #secret"])


if __name__ == "__main__":
    unittest.main()

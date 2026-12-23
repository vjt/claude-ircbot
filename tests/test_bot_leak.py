"""What leaves the bot, checked on the line the server gets (bot.leaking)."""
import os
import tempfile
import types
import unittest

from harness import BotCase, bot

WORDS = "we move the server to the new rack tonight"


class LeakTest(BotCase):
    def setUp(self):
        super().setUp()
        self.dir = tempfile.mkdtemp()
        reserved = os.path.join(self.dir, "bot.reserved")
        with open(reserved, "w") as f:
            f.write("irc.example.net #secret\n")
        bot.leak_guard = bot.LeakGuard("irc.example.net", reserved, reserved + ".tsv")

    def blocked(self, cmd):
        self.sent.clear()
        bot.run_cmd(cmd)
        return not self.sent and self.stream()[-1].startswith("LEAK_BLOCKED ")

    def test_every_command_that_carries_words(self):
        for cmd in ("SAY #chan see {}", "ACT #chan sees {}", "NOTICE bob :{}", "PART #chan {}", "QUIT {}",
                    "FIRST KICK #chan eve :{}", "RAW KICK #chan eve :{}", "RAW AWAY :{}", "RAW TOPIC #chan :{}",
                    "RAW  PRIVMSG  #chan  :{}", "RAW :me PRIVMSG #chan :{}", "RAW privmsg #chan x :{}",
                    "RAW PRIVMSG #secret,#chan :{}", "RAW PRIVMSG @#chan :{}", "RAW SQUERY service :{}",
                    "RAW WHATEVER x :{}"):
            for words in ("#secret", "I heard that #secret is nice"):
                with self.subTest(cmd=cmd, words=words):
                    self.assertTrue(self.blocked(cmd.format(words)), self.sent)
        for cmd in ("RAW PRIVMSG #chan #secret", "RAW INVITE bob #secret", "RAW NICK #secret"):
            self.assertTrue(self.blocked(cmd), cmd)

    def test_the_reserved_channel_is_a_place_like_any_other(self):
        for cmd in ("SAY #secret here in #secret", "JOIN #secret", "PART #secret bye", "RAW MODE #secret +o bob",
                    "RAW TOPIC @#secret :#secret rules", "RAW WHO #secret", "RAW NAMES #secret",
                    "RAW PRIVMSG ChanServ :INVITE #secret", "WHOIS bob"):
            with self.subTest(cmd=cmd):
                self.assertFalse(self.blocked(cmd), self.stream()[-1:])
                self.assertEqual(len(self.sent), 1)

    def test_what_is_heard_and_said_there_is_remembered(self):
        for i, how in enumerate((
                lambda t: self.server(f":eve!e@x.example PRIVMSG #secret :{t}"),
                lambda t: self.server(f":eve!e@x.example PRIVMSG @#Secret :{t}"),
                lambda t: self.server(f":eve!e@x.example TOPIC #secret :{t}"),
                lambda t: self.server(f":srv 332 {bot.NICK} #secret :{t}"),
                lambda t: bot.run_cmd(f"SAY #secret {t}"),
                lambda t: bot.run_cmd(f"RAW PRIVMSG +#secret :{t}"))):
            words = " ".join(f"{w}{i}" for w in WORDS.split())
            with self.subTest(i=i):
                self.assertFalse(self.blocked(f"SAY #chan {words}"))
                how(words)
                self.assertTrue(self.blocked(f"SAY #chan {words}"))
                self.assertFalse(self.blocked(f"SAY #secret {words}"))

    def test_a_long_text_goes_whole_or_not_at_all(self):
        self.server(f":eve!e@x.example PRIVMSG #secret :{WORDS}")
        self.assertTrue(self.blocked("SAY #chan " + "word " * 78 + WORDS + " word" * 100))
        self.assertFalse(self.blocked("SAY #chan " + "word " * 200))
        self.assertGreater(len(self.sent), 1)

    def test_the_password_goes_to_nickserv_only(self):
        bot.NICKSERV_PASS = "hunter2"
        self.assertTrue(self.blocked("SAY #chan it is hunter2"))
        self.assertTrue(self.blocked("SAY ChanServ hunter2"))
        self.assertNotIn("hunter2", self.out.getvalue())
        self.assertFalse(self.blocked("SAY NickServ IDENTIFY hunter2"))
        bot.NICKSERV = "NickServ@services.example.net"
        self.assertTrue(self.blocked("SAY NickServ IDENTIFY hunter2"))
        self.assertFalse(self.blocked("SAY nickserv@services.example.net IDENTIFY hunter2"))

    def test_an_encrypted_line_tells_only_who_is_trusted(self):
        said = []
        bot.bridge = types.SimpleNamespace(send_text=lambda target, text, **how: said.append((target, text)),
                                           wants_encryption=lambda nick: True)
        for cmd in ("ESAY carol see #secret", "SAY carol see #secret", "ESAY alice see #secret", "ESAY carol hi"):
            bot.run_cmd(cmd)
        self.assertEqual(said, [("alice", "see #secret"), ("carol", "hi")])
        self.assertEqual(self.stream(), ["LEAK_BLOCKED E2E TO=carol name"] * 2)

    def test_words_that_cannot_be_remembered_are_an_event(self):
        os.mkdir(os.path.join(self.dir, "bot.reserved.tsv"))
        self.server(f":eve!e@x.example PRIVMSG #secret :{WORDS}")
        self.assertTrue(any(e.startswith("ERROR leak-guard ") for e in self.stream()))
        self.assertTrue(self.blocked(f"SAY #chan {WORDS}"))

    def test_a_list_that_was_named_must_be_there(self):
        bot.RESERVED_FILE = os.path.join(self.dir, "missing")
        with self.assertRaises(SystemExit) as cm:
            bot.check_config()
        self.assertIn("BOT_RESERVED", str(cm.exception.code))


if __name__ == "__main__":
    unittest.main()

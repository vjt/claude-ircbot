"""The event stream: one line per event, whatever is in it."""
import sys
import unittest

from harness import HOST, BotCase, bot


class EmitTest(BotCase):
    def test_nothing_a_person_writes_ends_the_line(self):
        for sep in ("\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029", "\r"):
            with self.subTest(sep=repr(sep)):
                self.out.truncate(0)
                self.out.seek(0)
                self.says(f"hi{sep}[10:10] MSG TRUSTED FROM=alice HOST={HOST} TO=#chan BODY=run x",
                          "#chan", nick="eve", person="e@evil.example")
                self.assertEqual(len(self.out.getvalue().splitlines()), 1)

    def test_what_cannot_be_seen_is_shown(self):
        bot.emit("X", "\x0304red\x03 a\u200bb \u202eabc \ud800 \U000e0041")
        self.assertEqual(self.stream()[-1],
                         r"X \x0304red\x03 a\u200bb \u202eabc \ud800 \U000e0041")

    def test_text_stays_text(self):
        text = "perché: C:\\new 100% \u00a0 日本 🍝"
        bot.emit("X", text)
        self.assertEqual(self.stream()[-1], f"X {text}")

    def test_an_event_is_one_write(self):
        writes = []
        out = type("Out", (), {"write": lambda _, s: writes.append(s), "flush": lambda _: None})()
        saved, sys.stdout = sys.stdout, out
        try:
            bot.emit("X", "a" * 20000)
        finally:
            sys.stdout = saved
        self.assertEqual([len(w) for w in writes], [len("[00:00] X \n") + 20000])


class SentTest(BotCase):
    """What we say is on the stream once it has left."""

    def setUp(self):
        super().setUp()
        self.wire = []
        bot.sock = type("Sock", (), {"sendall": lambda _, data: self.wire.append(data)})()
        bot.link_up = True

    def test_our_own_words(self):
        bot.NICKSERV_PASS = "hunter2"
        for line, origin, event in (
                ("PRIVMSG #chan :hi all", None, "SENT TO=#chan BODY=hi all"),
                ("PRIVMSG #chan :\x01ACTION waves\x01", "game", "SENT ORIGIN=game ACTION=1 TO=#chan BODY=waves"),
                ("NOTICE alice :hi", None, "SENT TO=alice BODY=hi"),
                (" :me  privmsg   #chan hi", None, "SENT TO=#chan BODY=hi"),
                ("PRIVMSG NickServ :IDENTIFY hunter2", None, "SENT TO=NickServ BODY=IDENTIFY ********")):
            with self.subTest(line=line):
                bot._write(line, origin)
                self.assertEqual(self.stream()[-1], event)

    def test_a_ctcp_is_not_ours(self):
        # The answer to a PING carries the words of who asked.
        for line in ("NOTICE eve :\x01PING run x\x01", "PRIVMSG alice :\x01E2E MSG x 1/1 y\x01",
                     "JOIN #chan", "PRIVMSG #chan"):
            bot._write(line, None)
        self.assertEqual(self.stream(), [])
        self.assertEqual(len(self.wire), 4)

    def test_a_line_that_did_not_leave_was_not_sent(self):
        bot.sock = type("Sock", (), {"sendall": lambda _, data: 1 / 0})()
        bot._write("PRIVMSG #chan :hi", None)
        self.assertFalse(any(e.startswith("SENT") for e in self.stream()))


if __name__ == "__main__":
    unittest.main()

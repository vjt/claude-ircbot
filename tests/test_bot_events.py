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


if __name__ == "__main__":
    unittest.main()

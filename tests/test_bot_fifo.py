"""bot.py's command FIFO survives a restart: a writer that opened it while the
bot was down gets the new bot as its reader, instead of waiting forever on an
unlinked inode."""
import os
import stat
import sys
import tempfile
import threading
import unittest

TMP = tempfile.mkdtemp()
for var, name in (("BOT_LOG", "bot.log"), ("BOT_FIFO", "bot.send"), ("BOT_TRUST", "bot.trust"),
                  ("BOT_ENV", "missing.env"), ("BOT_STARTUP", "bot.startup"),
                  ("BOT_RESERVED", "bot.reserved"), ("BOT_RESERVED_STORE", "reserved.tsv"),
                  ("BOT_PUBLIC", "bot.public")):
    os.environ.setdefault(var, os.path.join(TMP, name))
os.environ.setdefault("IRC_HOST", "irc.example.net")
os.environ.setdefault("IRC_NICK", "claude-bot")
os.environ.pop("BOT_E2E_KEY", None)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bot  # noqa: E402


class FifoTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "bot.send")
        self._saved = bot.FIFO
        bot.FIFO = self.path

    def tearDown(self):
        bot.FIFO = self._saved
        if os.path.lexists(self.path):
            os.remove(self.path)
        os.rmdir(self.dir)

    def test_creates_a_private_fifo(self):
        bot.make_fifo()
        st = os.lstat(self.path)
        self.assertTrue(stat.S_ISFIFO(st.st_mode))
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o600)

    def test_keeps_an_existing_fifo(self):
        os.mkfifo(self.path, 0o644)
        inode = os.lstat(self.path).st_ino
        bot.make_fifo()
        st = os.lstat(self.path)
        self.assertEqual(st.st_ino, inode)
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o600)

    def test_replaces_a_regular_file(self):
        with open(self.path, "w") as f:
            f.write("not a fifo\n")
        bot.make_fifo()
        self.assertTrue(stat.S_ISFIFO(os.lstat(self.path).st_mode))

    def test_writer_waiting_across_a_restart_is_delivered(self):
        # The old bot made the FIFO and is gone; a writer is already blocked in open().
        os.mkfifo(self.path, 0o600)
        done = threading.Event()

        def writer():
            with open(self.path, "w") as f:
                f.write("SAY #chan hello\n")
            done.set()

        t = threading.Thread(target=writer, daemon=True)
        t.start()
        bot.make_fifo()  # the new bot starts up
        with open(self.path) as f:
            self.assertEqual(f.readline(), "SAY #chan hello\n")
        self.assertTrue(done.wait(5))


if __name__ == "__main__":
    unittest.main()

"""bot.py's command FIFO: it survives a restart (a writer that opened it while
the bot was down gets the new bot as its reader, instead of waiting forever on
an unlinked inode), and what a writer leaves in it is that writer's command or
nothing."""
import contextlib
import os
import select
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import unittest

from harness import BotCase, bot

SAY = os.path.join(bot.HERE, "bot.say")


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


class CommandsTest(BotCase):
    """The real FIFO, its reader thread, and bot.say."""

    def setUp(self):
        super().setUp()
        self.dir = tempfile.mkdtemp()
        bot.FIFO = os.path.join(self.dir, "bot.send")
        self.ran = []
        bot.run_cmd = self.ran.append
        bot.make_fifo()
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()
        # Kept open, as another writer may: the reader sees no end of file.
        self.fd = os.open(bot.FIFO, os.O_WRONLY)

    def tearDown(self):
        bot.FIFO += ".gone"
        os.close(self.fd)
        self.reader.join(5)
        shutil.rmtree(self.dir)
        super().tearDown()

    def read(self):
        with contextlib.suppress(FileNotFoundError):    # the end of a test
            bot.writer_loop()

    def say(self, text, target="#chan", verb="SAY"):
        return subprocess.run([SAY, "-f", bot.FIFO, "-v", verb, target], input=text,
                              capture_output=True, timeout=20)

    def wait(self, n):
        deadline = time.monotonic() + 10
        while len(self.ran) < n and time.monotonic() < deadline:
            time.sleep(0.01)
        return self.ran

    def test_a_bad_byte_is_one_bad_character(self):
        os.write(self.fd, b"SAY #chan caff\xc3\nSAY #chan again\n")
        self.assertEqual(self.wait(2), ["SAY #chan caff\ufffd", "SAY #chan again"])

    def test_text_never_becomes_a_command(self):
        os.write(self.fd, b"SAY #chan title\rRAW PRIVMSG #other :x\nSAY #chan a\0b\nSAY #chan ok\r\n")
        self.assertEqual(self.wait(1), ["SAY #chan ok"])
        self.assertEqual([e for e in self.stream() if e.startswith("CMD_ERROR")],
                         [f"CMD_ERROR refused a CR or a NUL in it LEN={n}" for n in (38, 14)])

    def test_other_line_separators_are_text(self):
        os.write(self.fd, "SAY #chan a\u2028b\x0bc\x85d\n".encode())
        self.assertEqual(self.wait(1), ["SAY #chan a\u2028b\x0bc\x85d"])

    def test_bot_say_sends_a_command_a_line(self):
        self.assertEqual(self.say("perché 100%\r\n\n  it's\nlast".encode()).returncode, 0)
        self.assertEqual(self.wait(3),
                         ["SAY #chan perché 100%", "SAY #chan   it's", "SAY #chan last"])

    def test_bot_say_ends_what_another_writer_left(self):
        os.write(self.fd, b"SAY #private half")
        self.say(b"hello")
        self.assertEqual(self.wait(2), ["SAY #private half", "SAY #chan hello"])

    def test_bot_say_refuses_what_it_cannot_send_whole(self):
        fits = select.PIPE_BUF - len("\nESAY alice \n")
        for text in (b"a" * (fits + 1), b"title\rRAW QUIT", b"fine\n" + b"a" * 5000):
            with self.subTest(len=len(text)):
                self.assertNotEqual(self.say(text, "alice", "ESAY").returncode, 0)
        self.assertEqual(self.say(b"a" * fits, "alice", "ESAY").returncode, 0)
        self.assertEqual(self.wait(1), ["ESAY alice " + "a" * fits])

    def test_writers_at_once_never_mix(self):
        size = select.PIPE_BUF - len("\nESAY alice \n")
        writers = []
        for verb, target, letter in (("ESAY", "alice", "a"), ("SAY", "#chan", "b")):
            body = os.path.join(self.dir, letter)
            with open(body, "w") as f:
                f.write(letter * (size - 2))
            loop = f"for i in $(seq 25); do '{SAY}' -f '{bot.FIFO}' -v {verb} '{target}' < '{body}'; done"
            writers.append(subprocess.Popen(["bash", "-c", loop]))
        for w in writers:
            self.assertEqual(w.wait(60), 0)
        self.wait(50)
        self.assertEqual({(c.split(" ")[0], frozenset(c.split(" ", 2)[2])) for c in self.ran},
                         {("ESAY", frozenset("a")), ("SAY", frozenset("b"))})
        self.assertEqual(len(self.ran), 50)


if __name__ == "__main__":
    unittest.main()

import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import leak_guard  # noqa: E402
from leak_guard import LeakGuard  # noqa: E402

NET1 = "irc.example.net"
NET2 = "irc.example.org"


class LeakGuardTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        self.reserved = os.path.join(d, "bot.reserved")
        self.store = os.path.join(d, "store.tsv")
        with open(self.reserved, "w") as f:
            f.write(f"# comment\n\n{NET1} #secret\n")
        self.public = os.path.join(d, "bot.public")
        self.t = 1_000_000
        self.net1 = LeakGuard(NET1, self.reserved, self.store, now=lambda: self.t,
                              public_file=self.public)
        self.net2 = LeakGuard(NET2, self.reserved, self.store, now=lambda: self.t,
                              public_file=self.public)

    def declare_public(self, *lines):
        with open(self.public, "a") as f:
            f.writelines(line + "\n" for line in lines)

    def test_name_blocked_elsewhere(self):
        self.assertEqual(self.net1.check("#a", "come detto su #SeCrEt ieri"),
                         "name:#secret")

    def test_name_blocked_cross_network(self):
        self.assertIsNotNone(self.net2.check("#a", "vedi #secret"))

    def test_name_through_colour_codes(self):
        self.assertIsNotNone(self.net1.check("#b", "\x0304#secret\x03"))

    def test_name_word_bounded(self):
        self.assertIsNone(self.net1.check("#a", "#secretstuff e ##secret"))

    def test_name_however_it_is_written(self):
        for text in ("\x04ff0000#secret", "#se\x1ecret", "#sec\x11ret", "#sec\u200bret", "#sec\u00adret",
                     "\uff03secret", "%23secret", "word#secret", "#\uff33ecret", "(#secret)"):
            with self.subTest(text=text):
                self.assertEqual(self.net1.check("#a", text), "name:#secret")

    def test_words_however_they_are_written(self):
        self.net1.record("#secret", "la petizione per So\u00adnic la face\u0301mo domani")
        for text in ("La PETIZIONE per Sonic la fac\u00e9mo domani", "\x02la\x02 peti\x1ezione per \u200bSonic la facémo",
                     "la\tpetizione\u3000per Sonic, la facémo domani"):
            with self.subTest(text=text):
                self.assertEqual(self.net2.check("#a", text), "words:'la petizione per sonic la facémo'")

    def test_text_that_only_looks_encoded_passes(self):
        self.assertIsNone(self.net1.check("#a", "al 100% d'accordo, 50%de sconto su %zz"))

    def test_what_one_reserved_channel_said_is_not_for_another(self):
        with open(self.reserved, "a") as f:
            f.write(f"{NET1} #other\n")
        self.net1.reload()
        self.net1.record("#secret", "la petizione per Sonic la facciamo domani")
        self.assertIsNotNone(self.net1.check("#other", "la petizione per Sonic la facciamo domani"))
        self.assertEqual(self.net1.check("#other", "chiedi su #secret"), "name:#secret")
        self.assertIsNone(self.net1.check("#secret", "la petizione per Sonic la facciamo domani"))
        self.assertIsNone(self.net1.check("#other", "qui su #other si parla"))

    def test_a_store_that_cannot_be_read_lets_nothing_through(self):
        os.mkdir(self.store)
        with self.assertRaises(OSError):
            self.net1.record("#secret", "la petizione per Sonic la facciamo domani")
        self.assertEqual(self.net1.check("#a", "una riga qualunque di sei parole almeno"),
                         "store:IsADirectoryError")

    def test_a_line_of_the_list_that_does_not_parse_is_an_error(self):
        with open(self.reserved, "a") as f:
            f.write("#forgotten\n#also forgotten\nirc.example.net\n")
        with self.assertRaisesRegex(ValueError, ":6: not"):
            self.net1.reload()

    def test_reserved_channel_itself_passes(self):
        self.assertIsNone(self.net1.check("#secret", "qui su #secret si parla"))

    def test_same_name_on_other_network_is_not_ours(self):
        # The other network has no reserved #secret: sending there is not "inside".
        self.assertIsNotNone(self.net2.check("#secret", "ciao #secret"))

    def test_words_recorded_on_one_network_block_on_another(self):
        self.net1.record("#secret", "la petizione per Sonic la facciamo domani sera tardi")
        r = self.net2.check("#a", "ho sentito che la petizione per Sonic la facciamo domani")
        self.assertTrue(r and r.startswith("words:"))

    def test_short_overlap_passes(self):
        self.net1.record("#secret", "la petizione per Sonic la facciamo domani")
        self.assertIsNone(self.net1.check("#a", "la petizione per Sonic"))

    def test_shared_url_prefix_passes(self):
        # One issue link said in a reserved channel must not block every other
        # link to the same repo: "github com alice some repo issues" is a 6-gram.
        self.net1.record("#secret", "guardate https://github.com/alice/some-repo/issues/2641 rotto")
        self.assertIsNone(self.net2.check(
            "#a", "aperta https://github.com/alice/some-repo/issues/2642"))

    def test_same_url_blocked_any_spelling(self):
        # A secret gist URL is a credential: the URL alone is the leak.
        self.net1.record("#secret", "eccolo: https://gist.github.com/alice/0a1b2c3d4e5f.")
        for text in ("gist.github.com/alice/0a1b2c3d4e5f",
                     "(https://GIST.github.com/alice/0a1b2c3d4e5f)",
                     "http://www.gist.github.com/alice/0a1b2c3d4e5f/"):
            r = self.net2.check("#a", text)
            self.assertTrue(r and r.startswith("words:"), text)

    def test_words_around_url_still_count(self):
        self.net1.record("#secret", "dump su https://a.example/x e domani lo cancello senza dirlo")
        r = self.net2.check("#a", "vedi https://b.example/y e domani lo cancello senza dirlo")
        self.assertTrue(r and r.startswith("words:"))

    def test_record_ignores_non_reserved(self):
        self.net1.record("#a", "uno due tre quattro cinque sei sette")
        self.assertIsNone(self.net1.check("#b", "uno due tre quattro cinque sei sette"))

    def test_ttl_expiry(self):
        self.net1.record("#secret", "uno due tre quattro cinque sei sette")
        self.t += leak_guard.TTL + 1
        self.assertIsNone(self.net1.check("#b", "uno due tre quattro cinque sei sette"))

    def test_dm_to_trusted_passes_other_dm_blocked(self):
        text = "in #secret hanno detto uno due tre"
        self.assertIsNone(self.net1.check("alice", text, dm_ok=True))
        self.assertIsNotNone(self.net1.check("random", text, dm_ok=False))

    def test_public_link_passes(self):
        self.net1.record("#secret", "è online: https://game.example.com/ provatelo")
        self.assertIsNotNone(self.net2.check("#a", "ecco https://game.example.com/"))
        self.declare_public("https://game.example.com/")
        self.assertIsNone(self.net2.check("#a", "ecco https://game.example.com/"))

    def test_public_link_frees_only_that_link(self):
        self.net1.record("#secret", "https://game.example.com/ e https://game.example.com/draft")
        self.declare_public("https://game.example.com/")
        self.assertIsNotNone(self.net1.check("#a", "https://game.example.com/draft"))

    def test_public_link_does_not_free_the_words_around_it(self):
        self.net1.record("#secret", "domani sera spegniamo tutto e poi https://game.example.com/")
        self.declare_public("https://game.example.com/")
        self.assertIsNotNone(self.net1.check(
            "#a", "domani sera spegniamo tutto e poi https://game.example.com/"))

    def test_public_text_passes(self):
        text = "Il gioco è online, grazie a chi ha dato una mano: https://game.example.com/"
        self.net1.record("#secret", text)
        self.declare_public(text)
        self.assertIsNone(self.net2.check("#a", text))

    def test_public_never_frees_a_reserved_name(self):
        self.declare_public("se ne parla su #secret da ieri sera")
        self.assertEqual(self.net1.check("#a", "se ne parla su #secret da ieri sera"),
                         "name:#secret")

    def test_public_comment_frees_nothing(self):
        self.net1.record("#secret", "la petizione per Sonic la facciamo domani")
        self.declare_public("# la petizione per Sonic la facciamo domani")
        self.assertIsNotNone(self.net1.check("#a", "la petizione per Sonic la facciamo domani"))

    def test_prune_keeps_window(self):
        self.net1.record("#secret", "vecchio vecchio vecchio vecchio vecchio vecchio")
        self.t += leak_guard.TTL + 1
        old = leak_guard.PRUNE_BYTES
        leak_guard.PRUNE_BYTES = 1
        try:
            self.net1.record("#secret", "nuovo nuovo nuovo nuovo nuovo nuovo")
        finally:
            leak_guard.PRUNE_BYTES = old
        with open(self.store) as f:
            body = f.read()
        self.assertNotIn("vecchio", body)
        self.assertIn("nuovo", body)

    def test_nothing_is_lost_while_another_instance_prunes(self):
        script = ("import sys; sys.path.insert(0, sys.argv[1]); import leak_guard; leak_guard.PRUNE_BYTES = 2000\n"
                  "g = leak_guard.LeakGuard(*sys.argv[2:5])\n"
                  "for i in range(300): g.record('#secret', f'{sys.argv[5]}{i} said')\n")
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        writers = [subprocess.Popen([sys.executable, "-c", script, repo, NET1, self.reserved, self.store, who])
                   for who in "ab"]
        for w in writers:
            self.assertEqual(w.wait(60), 0)
        with open(self.store) as f:
            said = [line.rstrip("\n").split("\t")[-1] for line in f]
        self.assertEqual(sorted(said), sorted(f"{who}{i} said" for who in "ab" for i in range(300)))


if __name__ == "__main__":
    unittest.main()

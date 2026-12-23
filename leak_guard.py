"""Outbound leak guard: what is said in a reserved channel stays there.

The rule can live in the session's standing orders, and a model will still
break it now and then; this is the mechanical half, in the one place every
outbound line passes through.

Two checks, both run on every IRC line we send, whatever its command, against
all it says to anyone outside the reserved channel (bot.py, leaking()):

  1. NAME  — the text names a reserved channel.
  2. WORDS — the text shares a run of NGRAM consecutive words with something
             said in a reserved channel (by anyone, us included) in the last
             TTL seconds.

Both compare text as it reads, not as it is written (plain()). A reserved
channel may hear its own name and words, not another's. When the store cannot be
read nothing goes out: the guard does not know what it would let through.

A hit drops the line. There is no override verb on purpose: an override is
the thing that gets used at 3am on the one line that should not have gone.
What the operator declares public beforehand (`bot.public`: links, the lines
of an announcement) is not a leak, so WORDS ignores it; NAME never does.
Paraphrase gets through — no word-level filter stops it — and so do a sentence
sent in pieces shorter than NGRAM words, letters of another alphabet that look
the same and the bare name without its `#`. That half stays in the session's
standing orders (its CLAUDE.md).

The bot instances (one per network) are separate processes, and the worst
leak is exactly the cross-network one, so the state is on disk: `bot.reserved`
lists the channels, and the instance that sits in one appends what it hears to
a shared store the others read on every check. `bot.reserved` is per
deployment and untracked (a reserved channel's name is itself reserved);
`bot.reserved.example` shows the format.
A person of bot.trust may be told in private, once it is sure who reads: when
the DM goes encrypted, or the bot knows who holds the nick (bot.py, trust_check).
"""

import os
import re
import threading
import time
import unicodedata
from urllib.parse import unquote

NGRAM = 6
TTL = 24 * 3600
# Rewrite the store once it grows past this, keeping only the TTL window.
PRUNE_BYTES = 512 * 1024

_WORD = re.compile(r"\w+", re.UNICODE)
# mIRC colours, the codes with arguments of their own.
_COLOUR = re.compile(r"\x03(\d{1,2}(,\d{1,2})?)?|\x04([0-9a-f]{6}(,[0-9a-f]{6})?)?", re.IGNORECASE)


def plain(text):
    """`text` as it reads: no colours, control or invisible characters, one
    form for each letter, no case, `%23` as the `#` it stands for."""
    text = re.sub(r"[\t\r\n\v\f\x85]", " ", _COLOUR.sub("", unquote(text)))
    text = "".join(c for c in text if unicodedata.category(c) not in ("Cc", "Cf"))
    return unicodedata.normalize("NFKC", text).casefold()


# A URL is one token, not the 6+ words its host and path split into: two links
# to the same repo share "github com <owner> <repo name> issues", and one issue
# link said in a reserved channel would block every other for 24h.
# Bare `host.tld/path` too, the way links get typed on IRC.
_URL = re.compile(r"[a-z][a-z0-9+.-]*://\S+|(?:[\w-]+\.)+[a-z]{2,}/\S*", re.IGNORECASE)
_URL_TAIL = ".,;:!?)]}>\"'»"


def _url_token(url):
    """Same link however it is spelled: no scheme, no www., no trailing slash.

    The `url:` prefix cannot come out of `_WORD`, so shingles() can tell these
    tokens apart.
    """
    u = re.sub(r"^[a-z][a-z0-9+.-]*://", "", url.rstrip(_URL_TAIL))
    return "url:" + u.removeprefix("www.").rstrip("/")


def tokens(text):
    text = plain(text)
    out, pos = [], 0
    for m in _URL.finditer(text):
        out += _WORD.findall(text[pos:m.start()])
        out.append(_url_token(m.group(0)))
        pos = m.end()
    return out + _WORD.findall(text[pos:])


def shingles(text, n=NGRAM):
    """Every run of `n` tokens, plus every URL on its own.

    A URL alone is a match: a secret gist link is a credential, and the line
    that leaks it is often nothing but the link.
    """
    t = tokens(text)
    grams = {" ".join(t[i:i + n]) for i in range(len(t) - n + 1)}
    return grams | {w for w in t if w.startswith("url:")}


def load_reserved(path):
    """`bot.reserved`: one `<irc host> <#channel>` per line.

    Only whole-line comments: a channel name starts with '#', so a trailing
    `# ...` comment cannot be told apart from it. Any other line is an error: a
    channel left out without a word would not be guarded.
    """
    out = set()
    try:
        with open(path) as f:
            for n, line in enumerate(f, 1):
                parts = line.split()
                if parts and not parts[0].startswith("#"):
                    if len(parts) != 2:
                        raise ValueError(f"{path}:{n}: not `<irc host> <#channel>`")
                    out.add((parts[0].lower(), plain(parts[1])))
    except FileNotFoundError:
        pass
    return out


def load_public(path):
    """`bot.public`: one public link or line of text per line, as shingles.

    A link frees that link only, not the words said around it. A comment
    starts with '# ', so a line that opens with a channel name still counts.
    """
    out = set()
    try:
        with open(path) as f:
            for line in f:
                if not line.startswith("# "):
                    out |= shingles(line)
    except FileNotFoundError:
        pass
    return out


class LeakGuard:
    def __init__(self, host, reserved_file, store_file, now=time.time, public_file=None):
        self.host = host.lower()
        self.reserved_file = reserved_file
        self.store_file = store_file
        self.public_file = public_file
        self.now = now
        self.lock = threading.Lock()
        self._heard = {}    # line of the store -> its shingles, for the lines still fresh
        self.reload()

    def reload(self):
        self.reserved = load_reserved(self.reserved_file)
        self.mine = {c for h, c in self.reserved if h == self.host}
        names = sorted({c for _, c in self.reserved}, key=len, reverse=True)
        # `#secretstuff` and `##secret` are other channels.
        self.name_re = re.compile(
            "(?<![#&])(" + "|".join(re.escape(n) for n in names) + r")(?![\w-])"
        ) if names else None

    def record(self, target, text):
        """Remember text said in one of OUR reserved channels. An OSError is the
        caller's to report: what is not in the store is not guarded."""
        if plain(target) not in self.mine or not text:
            return
        line = f"{int(self.now())}\t{self.host}\t{plain(target)}\t" \
               + text.replace("\n", " ").replace("\r", " ") + "\n"
        with self.lock:
            with open(self.store_file, "a", encoding="utf-8", errors="replace") as f:
                f.write(line)
            if os.path.getsize(self.store_file) > PRUNE_BYTES:
                self._prune()

    def _prune(self):
        keep = [ln for ln in self._read_lines() if self._fresh(ln)]
        tmp = self.store_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.writelines(keep)
        os.replace(tmp, self.store_file)

    def _read_lines(self):
        try:
            with open(self.store_file, encoding="utf-8", errors="replace", newline="\n") as f:
                return f.readlines()
        except FileNotFoundError:
            return []       # nothing heard yet

    def _fresh(self, ln):
        try:
            return int(ln.split("\t", 1)[0]) >= self.now() - TTL
        except ValueError:
            return False

    def _recent_shingles(self, target):
        """What was heard lately in the reserved channels, `target` itself
        apart: it may hear its own words again."""
        own = [self.host, target] if target in self.mine else None
        out, heard = set(), {}
        for ln in filter(self._fresh, self._read_lines()):
            _, host, chan, text = (ln.rstrip("\n").split("\t", 3) + [""] * 3)[:4]
            heard[ln] = grams = self._heard.get(ln) or shingles(text)
            if [host, chan] != own:
                out |= grams
        self._heard = heard
        return out

    def check(self, target, text, dm_ok=False):
        """None if `text` may go to `target` ("" for everyone), else a short
        reason string. `dm_ok`: `target` is a person who may be told.

        The reason is for our own event stream: it may quote the matched words,
        so it must never be echoed to a channel.
        """
        if not self.reserved or dm_ok:
            return None
        target = plain(target)
        for m in self.name_re.finditer(plain(text)):
            if not (m[1] == target and target in self.mine):
                return f"name:{m[1]}"
        mine = shingles(text)
        if mine:
            try:
                hit = mine & self._recent_shingles(target)
            except OSError as e:
                return f"store:{type(e).__name__}"
            # Read on a hit only, and every time: a new entry needs no restart.
            if hit and self.public_file:
                hit -= load_public(self.public_file)
            if hit:
                return f"words:{sorted(hit)[0]!r}"
        return None

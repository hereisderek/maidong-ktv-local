"""Pinyin for the app's search box, without a package. Reads pinyin.json (see tools/gen_pinyin.py).

The Maidong app lower-cases "title singer pinyin" and checks that it contains what the user typed, so we put initials
("azxyq") and full pinyin ("aizaixiyuanqian") there. A character with several readings (行: hang, xing) gives
a few variants, separated by spaces, so any of them matches. Without the file everything returns empty strings.
"""
import json
import logging
import os
import re

log = logging.getLogger("service.pinyin")
ASCII_WORD = re.compile(r"[A-Za-z0-9]+")


class Pinyin:
    def __init__(self, path=None):
        path = path or os.path.join(os.path.dirname(os.path.abspath(__file__)), "pinyin.json")
        self.map = {}
        try:
            with open(path, encoding="utf-8") as f:
                self.map = {k: v.split(",") for k, v in json.load(f)["map"].items()}
            log.info("pinyin table: %d characters from %s", len(self.map), path)
        except (OSError, ValueError, KeyError) as e:
            log.warning("pinyin disabled, cannot read %s: %s", path, e)

    @property
    def available(self):
        return bool(self.map)

    def _tokens(self, text):
        """List of readings per token: CJK character -> its readings, ASCII word -> [word]; punctuation is dropped."""
        out, i = [], 0
        while i < len(text):
            ch = text[i]
            if ch in self.map:
                out.append(self.map[ch])
                i += 1
                continue
            m = ASCII_WORD.match(text, i)
            if m:
                out.append([m.group(0).lower()])
                i = m.end()
            else:
                i += 1
        return out

    def variants(self, text, limit=4):
        """(initials, full): space-separated strings with at most `limit` variants each: first readings first,
        then the first reading replaced by an alternative at one polyphonic character at a time."""
        tokens = self._tokens(text) if self.map else []
        if not tokens:
            return "", ""

        def build(pick):
            return [t[pick.get(i, 0)] for i, t in enumerate(tokens)]
        combos = [{}]
        for i, t in enumerate(tokens):
            for alt in range(1, len(t)):
                if len(combos) < limit:
                    combos.append({i: alt})
        initials, full = [], []
        for c in combos:
            parts = build(c)
            ini, fu = "".join(p[0] for p in parts), "".join(parts)
            if ini not in initials:
                initials.append(ini)
            if fu not in full:
                full.append(fu)
        return " ".join(initials), " ".join(full)

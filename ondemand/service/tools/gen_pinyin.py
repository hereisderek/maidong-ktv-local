#!/usr/bin/env python3
"""Generate pinyin.json from Unicode's Unihan data (https://www.unicode.org/Public/UCD/latest/ucd/Unihan.zip).

  python3 tools/gen_pinyin.py /path/to/Unihan_Readings.txt pinyin.json

Output: {"source": "...", "map": {"中": "zhong", "行": "xing,hang,heng", ...}}: toneless readings, the most common first
(kMandarin, then kHanyuPinyin, then kXHC1983), at most MAX_READINGS per character. Unihan is under the Unicode License.
"""
import json
import re
import sys
import unicodedata

MAX_READINGS = 4


def toneless(s):
    s = unicodedata.normalize("NFD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"[^a-z]", "", s.lower())


def main(src, dst):
    readings = {}
    for line in open(src, encoding="utf-8"):
        if line.startswith("#") or "\t" not in line:
            continue
        cp, field, value = line.rstrip("\n").split("\t", 2)
        if field not in ("kMandarin", "kHanyuPinyin", "kXHC1983"):
            continue
        code = int(cp[2:], 16)
        if not (0x3400 <= code <= 0x9FFF):
            continue
        if field == "kHanyuPinyin":
            vals = [v for part in value.split() for v in part.split(":", 1)[-1].split(",")]
        elif field == "kXHC1983":
            vals = [part.split(":", 1)[-1] for part in value.split()]
        else:
            vals = value.split()
        entry = readings.setdefault(chr(code), {})
        rank = {"kMandarin": 0, "kHanyuPinyin": 1, "kXHC1983": 2}[field]
        for v in vals:
            t = toneless(v)
            if t:
                entry.setdefault(t, rank)
    out = {}
    for ch, d in readings.items():
        order = sorted(d, key=lambda r: d[r])[:MAX_READINGS]
        if order:
            out[ch] = ",".join(order)
    with open(dst, "w", encoding="utf-8") as f:
        json.dump({"source": "Unicode Unihan (kMandarin, kHanyuPinyin, kXHC1983)", "map": out}, f, ensure_ascii=False, separators=(",", ":"))
    print(len(out), "characters")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])

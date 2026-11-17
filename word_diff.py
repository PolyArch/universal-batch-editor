#!/usr/bin/env python3
"""Word-level diff for one UBE hunk: which words were kept, removed, added, or moved.

  python3 word_diff.py "old wording here" "new wording here"

prints the ratio and a text rendering:  [-removed-]  {+added+}  <1:moved:1>.
build_review.py imports word_diff() and attaches the result to a hunk as
"diff" when the two versions are similar enough (see --diff-threshold), and
the review page then shows the before/after rows with those marks.

Tokens are words and single punctuation marks; spacing rides along with the
token before it. The alignment is difflib's longest-matching-block recursion,
so a word that appears on both sides but in different places cannot be
aligned by it. Those are then paired greedily, longest run first, and marked as
moves, ignoring capitalization. A single-token move must be a word of at least four characters, so
stray "the" or "," pairs are not called moves.
"""
import difflib, re, sys

TOKEN = re.compile(r"[\w’'-]+\s*|[^\w\s]\s*|\s+")

def tokens(s):
    return [t for t in TOKEN.findall(s.strip()) if t.strip()]

def _mark(kind, n):
    return [kind] * n

def _movable(keys):
    return len(keys) >= 2 or (len(keys) == 1 and len(keys[0]) >= 4 and keys[0][0].isalnum())

def word_diff(old, new):
    """Return {"ratio": r, "old": [[text, kind], ...], "new": [...]}.

    kind is "" (kept), "d" (removed), "i" (added) or "m<n>" (moved, pair n).
    Adjacent tokens of the same kind are merged. ratio counts kept and moved
    tokens as shared: 2 * shared / (len(old) + len(new)).
    """
    ot, nt = tokens(old), tokens(new)
    ok, nk = [t.strip() for t in ot], [t.strip() for t in nt]
    om, nm = ["d"] * len(ot), ["i"] * len(nt)
    sm = difflib.SequenceMatcher(None, ok, nk, autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            om[i1:i2] = _mark("", i2 - i1)
            nm[j1:j2] = _mark("", j2 - j1)
    moves = 0
    while True:
        best = (0, 0, 0)
        for i in range(len(ot)):
            if om[i] != "d":
                continue
            for j in range(len(nt)):
                k = 0
                while i + k < len(ot) and j + k < len(nt) and om[i + k] == "d" and nm[j + k] == "i" and ok[i + k].lower() == nk[j + k].lower():
                    k += 1
                if k > best[0]:
                    best = (k, i, j)
        k, i, j = best
        if not k or not _movable(ok[i:i + k]):
            break
        moves += 1
        om[i:i + k] = _mark(f"m{moves}", k)
        nm[j:j + k] = _mark(f"m{moves}", k)
    shared = sum(1 for m in om if m != "d")
    ratio = 2 * shared / (len(ot) + len(nt)) if ot or nt else 1.0

    def runs(toks, marks):
        out = []
        for t, m in zip(toks, marks):
            if out and out[-1][1] == m:
                out[-1][0] += t
            else:
                out.append([t, m])
        if out:
            out[-1][0] = out[-1][0].rstrip()
        return out
    return {"ratio": round(ratio, 3), "old": runs(ot, om), "new": runs(nt, nm)}

def show(d):
    def fmt(runs, sign):
        s = ""
        for t, k in runs:
            body, sp = t.rstrip(), t[len(t.rstrip()):]
            if k == "":
                s += t
            elif k in ("d", "i"):
                s += f"[{sign}{body}{sign}]{sp}" if k == "d" else f"{{{sign}{body}{sign}}}{sp}"
            else:
                s += f"<{k[1:]}:{body}:{k[1:]}>{sp}"
        return s
    return f"ratio {d['ratio']}\nold: {fmt(d['old'], '-')}\nnew: {fmt(d['new'], '+')}"

if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    print(show(word_diff(sys.argv[1], sys.argv[2])))

#!/usr/bin/env python3
"""Universal Batch Editor (UBE): build an accept/reject review page for a text file (or part of one).

Two modes:

  # 1. Print the text as numbered plain paragraphs, to author hunks against
  python3 build_review.py paras FILE [--format latex|markdown|text] [--range 40:180]

  # 2. Validate a hunks file against those paragraphs and emit the review page
  python3 build_review.py page FILE hunks.json --section "Chapter 2" \
      --doc-id chapter2-clarity --focus "clarity for a non-expert reader" -o review.html

hunks.json is a list of {"para": "p7", "old": "...", "new": "...", "why": "..."}.
In LaTeX, a hunk with "target": "figure" edits a float's SOURCE instead of its
caption text: `old` must occur exactly once in the float body that
`paras --float-source` prints and exactly once in the float's source file. The
float is rendered before and after the edit, and the page lets the reviewer
flip between them, swipe across them, or see a pixel diff.
`old` must occur EXACTLY ONCE in the plain text of its paragraph, hunks in one
paragraph must not overlap, and `new` may be "" for a pure deletion. The script
sorts hunks into document order, numbers them h1..hN, and refuses to build if
any hunk fails to match, so the page can never show a change that is not there.

Formats (auto-detected from the extension unless --format is given):

  text      paragraphs are blank-line separated; nothing else is touched.
  markdown  same, but fenced code blocks stay one paragraph each and are kept
            verbatim; heading markers, emphasis markers and link targets are
            dropped so the reviewer reads prose ([label](url) -> label).
  latex     comment lines and \\if..\\fi blocks are dropped; headings are split
            off and omitted; \\cite{..} -> [refs]; one-argument styling macros
            (\\emph, \\textbf, \\textit, \\texttt, plus any named with
            --unwrap) are unwrapped; $x$ -> x; ~ -> space; -- and --- become
            en and em dashes; \\% -> %; ' -> curly apostrophe; \\ref pointers
            become "Fig. [label]" or the text given in --refs; \\input, \\label
            and \\footnote are dropped; boxed paragraphs are unwrapped.
            Figures, tables, wrapfigures and bare tikzpictures, including
            ones pulled in with \\input, are rendered to images with the
            main file's preamble (latex_figs.py) and shown on the page; the
            float's caption is a paragraph of its own under the image, and
            hunks may edit it. Rendering failures stop the build.

When the old and new wording of a hunk are similar (word_diff.py ratio at least
--diff-threshold, default 0.5), the hunk also carries a word-level diff and the
page shows it as a before/after pair marking removed, added and moved words.

In every format the plain text printed by `paras` is what the reviewer sees and
what `old` must match, character for character.
"""
import argparse, json, os, re, sys
from word_diff import word_diff
import latex_figs

HERE = os.path.dirname(os.path.abspath(__file__))

def read_source(path, line_range):
    lines = open(path, encoding="utf-8").read().split("\n")
    if line_range:
        a, _, b = line_range.partition(":")
        lines = lines[(int(a) - 1 if a else 0):(int(b) if b else None)]
    return "\n".join(lines)

def squash(t):
    return re.sub(r"\s+", " ", t).strip()

def paragraphs_text(src):
    return [squash(p) for p in re.split(r"\n\s*\n", src)]

def paragraphs_markdown(src):
    out, buf, fence = [], [], False
    for line in src.split("\n"):
        if line.lstrip().startswith("```"):
            buf.append(line)
            if fence:
                out.append("\n".join(buf)); buf = []
            fence = not fence
            continue
        if fence:
            buf.append(line); continue
        if not line.strip():
            if buf:
                out.append("\n".join(buf)); buf = []
            continue
        buf.append(line)
    if buf:
        out.append("\n".join(buf))
    res = []
    for p in out:
        if p.lstrip().startswith("```"):
            res.append(p.strip()); continue
        p = re.sub(r"^\s{0,3}#{1,6}\s*", "", p, flags=re.M)             # heading markers
        p = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"[image: \1]", p)          # images
        p = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", p)                     # links -> label
        p = re.sub(r"(\*\*|__)(.+?)\1", r"\2", p)                          # bold
        p = re.sub(r"(?<![\w*])([*_])(?!\s)(.+?)(?<!\s)\1(?![\w*])", r"\2", p)  # emphasis
        p = re.sub(r"`([^`]+)`", r"\1", p)                                 # inline code
        res.append(squash(p))
    return res

def runin_macros(preamble, extra=()):
    """Run-in heading macros and how LaTeX draws them: {name: {bold, italic, punct}}.
    \\paragraph always; plus one-argument macros in the preamble that style #1 and follow it
    with a space command (e.g. \\newcommand{\\inlineheading}[1]{\\textit{\\textbf{#1}}.\\ }); plus --runin names."""
    out = {"paragraph": {"bold": True, "italic": False, "punct": ""}}
    for m in re.finditer(r"\\(?:re)?newcommand\*?\s*\{?\\([A-Za-z]+)\}?\s*\[1\]\s*\{", preamble or ""):
        try:
            body = preamble[m.end():latex_figs.match_brace(preamble, m.end() - 1) - 1]
        except latex_figs.FigureError:
            continue
        tail = re.search(r"#1\}*\s*([.:]?)\s*(\\ |\\quad|\\qquad|\\hspace|~|\\enspace)", body)
        styled = re.search(r"\\(textbf|bfseries|textit|itshape|emph|textsc)", body)
        if (tail and styled) or "\\paragraph" in body:
            out[m.group(1)] = {"bold": bool(re.search(r"\\(textbf|bfseries)", body)) or "\\paragraph" in body,
                               "italic": bool(re.search(r"\\(textit|itshape|emph)", body)), "punct": tail.group(1) if tail else ""}
    for name in extra:
        out.setdefault(name, {"bold": True, "italic": False, "punct": "."})
    return out

def section_counters(main, path, line_range):
    """[section, subsection, subsubsection] counts and appendix flag just before the reviewed text, by
    walking main's \\input/\\include tree in order (no build needed)."""
    if not main:
        return [0, 0, 0], False
    target = os.path.abspath(path)
    root = os.path.dirname(main)
    cnt, app = [0, 0, 0], [False]
    tok = re.compile(r"\\(input|include)\{([^}]*)\}|\\((?:sub)*)section(\*?)\s*(?:\[[^\]]*\])?\s*\{|\\appendix\b")
    def bump(level, star):
        if star: return
        cnt[level] += 1
        for k in range(level + 1, 3): cnt[k] = 0
    def walk(text, depth):
        for m in tok.finditer(text):
            if m.group(1):
                f = latex_figs.resolve_tex(m.group(2), root)
                if not f or depth > 5: continue
                if os.path.abspath(f) == target:
                    pre = read_source(f, (":" + str(int(line_range.partition(":")[0]) - 1)) if line_range and line_range.partition(":")[0] else ":0")
                    walk(latex_figs.strip_comment_lines(pre), 99)
                    return True
                if walk(latex_figs.strip_comment_lines(open(f, encoding="utf-8", errors="replace").read()), depth + 1):
                    return True
            elif m.group(0).startswith("\\appendix"):
                app[0] = True; cnt[0] = 0; cnt[1] = cnt[2] = 0
            else:
                bump(len(m.group(3)) // 3, m.group(4))
        return False
    body = latex_figs.strip_comment_lines(open(main, encoding="utf-8", errors="replace").read())
    walk(body[body.find("\\begin{document}"):], 0)
    return cnt, app[0]

def paragraphs_latex(src, refs, unwrap, runin=None):
    runin = runin or {"paragraph": {"bold": True, "italic": False, "punct": ""}}
    src = re.sub(r"\\if\b.*?\\fi\b", "", src, flags=re.S)
    src = "\n".join(l for l in src.split("\n") if not l.lstrip().startswith("%"))
    src = re.sub(r"\\((?:sub)*)section(\*?)\s*(?:\[[^\]]*\])?\s*\{([^}]*)\}\s*(\\label\{[^}]*\}\s*)?",
                 lambda m: f"\n\n@@UBEH{len(m.group(1)) // 3}{m.group(2)}@@{m.group(3)}\n\n", src)
    src = re.sub(r"\\(%s)\{([^}]*)\}\s*" % "|".join(re.escape(k) for k in runin),
                 lambda m: f"\n\n@@UBERUN:{m.group(1)}@@{m.group(2)}@@ ", src)
    src = re.sub(r"\\begin\{(itemize|enumerate|description)\}|\\end\{(itemize|enumerate|description)\}", "\n\n", src)
    src = re.sub(r"\\item\s*", "\n\n• ", src)
    macros = "|".join(["emph", "textbf", "textit", "texttt", "underline"] + [re.escape(m) for m in unwrap])

    def plain(t):
        t = re.sub(r"(?<!\\)%.*", "", t)
        t = re.sub(r"\\begin\{(equation|align|displaymath)\*?\}.*?\\end\{\1\*?\}", " [equation] ", t, flags=re.S)
        t = re.sub(r"\\input\{[^}]*\}|\\label\{[^}]*\}|\\footnote\{[^}]*\}", "", t)
        t = re.sub(r"\\cite[tp]?\*?(\[[^\]]*\])*\{[^}]*\}", "[refs]", t)
        kinds = r"(Fig\.|Figs\.|Figure|Section|Sec\.|Secs\.|Table|Tab\.|Eq\.|Eqs\.|Algorithm|Listing|Appendix|Chapter)"
        for label, shown in refs.items():
            t = re.sub(kinds + r"~\\ref\{%s\}" % re.escape(label), shown, t)
        t = re.sub(kinds + r"~\\ref\{([^}]*)\}", r"\1 [\2]", t)
        t = re.sub(r"~?\\(eq|page|auto|c)?ref\{([^}]*)\}", r" [\2]", t)
        t = re.sub(r"\\noindent\\fbox\{\\parbox\{[^}]*\}\{%?\s*", "", t)
        for _ in range(3):
            t = re.sub(r"\\(%s)\{([^{}]*)\}" % macros, r"\2", t)
        t = t.replace("\\smallskip", "").replace("\\medskip", "").replace("\\bigskip", "").replace("\\noindent", "")
        for a, b in (("\\times", "×"), ("\\cap", "∩"), ("\\cup", "∪"), ("\\otimes", "⊗"), ("\\oplus", "⊕"),
                     ("\\leq", "≤"), ("\\geq", "≥"), ("\\to", "→"), ("\\approx", "≈")):
            t = t.replace(a, b)
        t = re.sub(r"\\fontsize\{[^}]*\}\{[^}]*\}", "", t)
        sizes = r"tiny|scriptsize|footnotesize|small|normalsize|large|Large|itshape|bfseries|selectfont|centering|raggedright"
        t = re.sub(r"\{\\(%s)\b\s*([^{}]*)\}" % sizes, r"\2", t)
        t = re.sub(r"\\(%s)\b\s*" % sizes, "", t)
        t = re.sub(r"\$([^$]*)\$", r"\1", t)
        t = t.replace("}}", "")
        t = t.replace("~", " ").replace("---", "—").replace("--", "–").replace("\\%", "%").replace("\\&", "&").replace("'", "’")
        return squash(t)

    return [plain(p) for p in re.split(r"\n\s*\n", src)]

def plain_paragraphs(path, fmt, line_range, refs, unwrap, main=None, runin_extra=()):
    """Return ({pid: plain text}, {pid: float dict}, layout). In LaTeX a float's paragraph text is its caption.
    layout lists the page in order: {"para": pid, "runin": {...}?} or {"heading": level, "number", "text", "style"};
    headings and run-in headings are shown as LaTeX draws them but are not part of any paragraph's text."""
    src = read_source(path, line_range)
    floats, runin, counters, appendix, style = [], {}, [0, 0, 0], False, "article"
    if fmt == "latex":
        main = latex_figs.find_main(path, main)
        root = os.path.dirname(main) if main else os.path.dirname(os.path.abspath(path))
        src = re.sub(r"\\if\b.*?\\fi\b", "", latex_figs.strip_comment_lines(src), flags=re.S)
        src, floats = latex_figs.extract_floats(src, root, os.path.relpath(os.path.abspath(path), root))
        nums = latex_figs.label_numbers(main)   # from the paper's .aux: \\ref{fig:x} -> 3
        if nums:
            src = re.sub(r"\\ref\{([^}]*)\}", lambda m: nums.get(m.group(1), m.group(0)), src)
            src = re.sub(r"\\eqref\{([^}]*)\}", lambda m: "(" + nums[m.group(1)] + ")" if m.group(1) in nums else m.group(0), src)
        for f in floats:
            lab = re.search(r"\\label\{([^}]*)\}", f["body"])
            f["number"] = nums.get(lab.group(1)) if lab else None
        for k, f in enumerate(floats):   # caption source rides with the placeholder so plain() cleans it
            src = src.replace(latex_figs.PLACEHOLDER.format(k), latex_figs.PLACEHOLDER.format(k) + " " + " ".join(f["captions"]).replace("\n\n", " "))
        pre = latex_figs.preamble_of(main) if main else ""
        runin = runin_macros(pre, runin_extra)
        paras = paragraphs_latex(src, refs, unwrap, runin)
        counters, appendix = section_counters(main, path, line_range)
        style = "acm" if re.search(r"\\documentclass(\[[^\]]*\])?\{acmart\}", pre) else "article"
    elif fmt == "markdown":
        paras = paragraphs_markdown(src)
    else:
        paras = paragraphs_text(src)
    P, F, layout = {}, {}, []
    for q in paras:
        hm = re.match(r"@@UBEH(\d)(\*?)@@(.*)$", q or "", flags=re.S)
        if hm:
            level, star = int(hm.group(1)), hm.group(2)
            num = ""
            if not star and level < 3:
                counters[level] += 1
                for k in range(level + 1, 3): counters[k] = 0
                first = chr(64 + counters[0]) if appendix else str(counters[0])
                num = ".".join([first] + [str(c) for c in counters[1:level + 1]])
            layout.append({"heading": level, "number": num, "text": hm.group(3).strip(), "style": style})
            continue
        rin = None
        rm = re.match(r"@@UBERUN:([A-Za-z]+)@@(.*?)@@ ?(.*)$", q or "", flags=re.S)
        if rm:
            rin = dict(runin.get(rm.group(1), {"bold": True, "italic": False, "punct": ""}), text=rm.group(2).strip())
            q = rm.group(3)
        m = re.match(r"@@UBEFIG(\d+)@@ ?(.*)$", q or "", flags=re.S)
        if not m and (not q or q == "•") and not rin:
            continue
        pid = f"p{len(P) + 1}"
        if m:
            F[pid] = floats[int(m.group(1))]
            q = m.group(2).strip()
        P[pid] = q
        layout.append(dict({"para": pid}, **({"runin": rin} if rin else {})))
    return P, F, layout

def file_at(body, pos, default):
    """The source file holding body[pos]: floats may span \\input files, marked %UBE-SOURCE <file> ... %UBE-SOURCE-END."""
    stack = [default]
    for m in re.finditer(r"%UBE-SOURCE(-END)?(?: ([^\n]*))?", body[:pos]):
        if m.group(1):
            if len(stack) > 1: stack.pop()
        else:
            stack.append(m.group(2).strip())
    return stack[-1]

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=["paras", "page"])
    ap.add_argument("file")
    ap.add_argument("hunks", nargs="?")
    ap.add_argument("--format", choices=["latex", "markdown", "text"], default=None)
    ap.add_argument("--range", default=None, help="1-based line range START:END of FILE to review (either side optional)")
    ap.add_argument("--section", default=None, help="name of the part under review, shown in the page header")
    ap.add_argument("--focus", default="", help="the review focus, shown at the top of the page and saved with the decisions")
    ap.add_argument("--doc-id", default=None, help="db document id under reviews/; use a FRESH id whenever the hunk set changes")
    ap.add_argument("--title", default="Universal Batch Editor")
    ap.add_argument("--refs", default=None, help='latex only: JSON mapping labels to display text, e.g. {"fig:arch": "Fig. 2"}')
    ap.add_argument("--unwrap", default="", help="latex only: comma-separated extra one-argument macros to unwrap, e.g. revised,added")
    ap.add_argument("--diff-threshold", type=float, default=0.5,
                    help="show the word-level before/after view for a hunk when its word_diff ratio is at least this (0-1); above 1 turns it off")
    ap.add_argument("--main", default=None, help="latex only: the main .tex whose preamble renders figures (default: found by searching up from FILE)")
    ap.add_argument("--engine", default="pdflatex", help="latex only: engine for rendering figures and tables (pdflatex or lualatex)")
    ap.add_argument("--runin", default="", help="latex only: comma-separated extra run-in heading macros (\\paragraph and preamble macros that style their argument are found automatically)")
    ap.add_argument("--float-source", action="store_true", help="latex, paras mode: also print each float's LaTeX body, which figure hunks are written against")
    ap.add_argument("-o", "--out", default="review.html")
    a = ap.parse_args()

    ext = os.path.splitext(a.file)[1].lower()
    fmt = a.format or {".tex": "latex", ".md": "markdown", ".markdown": "markdown", ".mdx": "markdown"}.get(ext, "text")
    refs = json.loads(a.refs) if a.refs else {}
    unwrap = [m for m in a.unwrap.split(",") if m]
    P, F, layout = plain_paragraphs(a.file, fmt, a.range, refs, unwrap, a.main, [m for m in a.runin.split(",") if m])

    if a.mode == "paras":
        print(f"# {a.file} as {fmt}: {len(P)} paragraphs, {sum(len(v.split()) for v in P.values())} words\n")
        runins = {e["para"]: e["runin"] for e in layout if "runin" in e}
        for e in layout:
            if "heading" in e:
                print(f"{'#' * (e['heading'] + 1)} {(e['number'] + ' ') if e['number'] else ''}{e['text']}   [heading, shown as in LaTeX; not editable]\n")
                continue
            k = e["para"]; v = P[k]
            if k in runins:
                print(f"[run-in heading before {k}: {runins[k]['text']}; shown as in LaTeX, not part of the text below]")
            if k in F:
                f = F[k]
                print(f"{k} [{f['kind']} from {f['source']}, shown as a rendered image; the text below is its caption] ({len(v.split())} words)\n{v}\n")
                if a.float_source:
                    print(f"{k} source (for \"target\": \"figure\" hunks; caption and label removed; %UBE-SOURCE marks text from an \\input file):\n" + "\n".join("    " + l for l in f["body"].split("\n")) + "\n")
            else:
                print(f"{k} ({len(v.split())} words)\n{v}\n")
        return 0

    if not a.hunks or not a.doc_id or not a.section:
        ap.error("page mode needs a hunks file, --section, and --doc-id")
    H, errors, spans = json.load(open(a.hunks, encoding="utf-8")), [], {}
    main_tex = latex_figs.find_main(a.file, a.main) if fmt == "latex" else None
    fig_root = os.path.dirname(main_tex) if main_tex else os.path.dirname(os.path.abspath(a.file))
    for i, h in enumerate(H):
        if h.get("target") == "figure":
            f = F.get(h.get("para"))
            if f is None:
                errors.append(f"hunk {i}: figure hunk on {h.get('para')!r}, which is not a LaTeX figure or table"); continue
            n = f["body"].count(h["old"])
            if n != 1:
                errors.append(f"hunk {i} ({h['para']} source): `old` occurs {n} times in the float body, need exactly 1: {h['old'][:60]!r}"); continue
            start = f["body"].index(h["old"])
            if "%UBE-SOURCE" in h["old"]:
                errors.append(f"hunk {i} ({h['para']} source): `old` spans an \\input boundary; keep each figure hunk inside one file"); continue
            h["file"] = file_at(f["body"], start, f["source"])
            n = open(os.path.join(fig_root, h["file"]), encoding="utf-8").read().count(h["old"])
            if n != 1:
                errors.append(f"hunk {i} ({h['para']} source): `old` occurs {n} times in {h['file']}, need exactly 1 so it can be applied: {h['old'][:60]!r}"); continue
            for s0, e0, j in spans.get(h["para"] + ":fig", []):
                if start < e0 and s0 < start + len(h["old"]):
                    errors.append(f"hunk {i} overlaps hunk {j} in the source of {h['para']}; merge them or make them disjoint")
            spans.setdefault(h["para"] + ":fig", []).append((start, start + len(h["old"]), i))
            h["_pos"] = (list(P).index(h["para"]), -1, start)   # figure changes come before caption changes
            continue
        para = P.get(h.get("para"))
        if para is None:
            errors.append(f"hunk {i}: unknown paragraph {h.get('para')!r}"); continue
        n = para.count(h["old"])
        if n != 1:
            errors.append(f"hunk {i} ({h['para']}): `old` occurs {n} times, need exactly 1: {h['old'][:60]!r}"); continue
        start = para.index(h["old"])
        for s0, e0, j in spans.get(h["para"], []):
            if start < e0 and s0 < start + len(h["old"]):
                errors.append(f"hunk {i} overlaps hunk {j} in {h['para']}; merge them or make them disjoint")
        spans.setdefault(h["para"], []).append((start, start + len(h["old"]), i))
        h["_pos"] = (list(P).index(h["para"]), 0, start)
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    H.sort(key=lambda h: h.pop("_pos"))
    for i, h in enumerate(H):
        h["id"] = f"h{i + 1}"
        h.setdefault("why", "")
        if h["old"].strip() and h["new"].strip() and h.get("target") != "figure":
            d = word_diff(h["old"], h["new"])
            if d["ratio"] >= a.diff_threshold:
                h["diff"] = d
    pairs = []   # (hunk, untrimmed before, untrimmed after) for figure hunks
    for h in H:
        if h.get("target") == "figure":
            f = F[h["para"]]
            pairs.append((h, dict(f, notrim=True), dict(f, notrim=True, body=f["body"].replace(h["old"], h["new"], 1))))
    if F:
        try:
            latex_figs.render(list(F.values()) + [x for _, b, c in pairs for x in (b, c)], main_tex, a.engine)
        except latex_figs.FigureError as e:
            if pairs:
                print("(If only a proposed figure version fails, the hunk's `new` source does not compile; fix the hunk.)", file=sys.stderr)
            print("Could not render the figures and tables; fix this rather than publishing without them:\n" + str(e), file=sys.stderr)
            return 1
        for h, b, c in pairs:
            before, after = latex_figs.align_pair(b["cache"], c["cache"])
            if before == after:
                print(f"{h['id']}: the figure change draws nothing different; drop it or fix it", file=sys.stderr)
                return 1
            h["fig"] = {"before": latex_figs.data_uri(before), "after": latex_figs.data_uri(after)}
    paragraphs = []
    for e in layout:
        if "heading" in e:
            paragraphs.append({"id": "", "heading": e["heading"], "number": e["number"], "text": e["text"], "style": e["style"]})
            continue
        k = e["para"]; v = P[k]
        entry = {"id": k, "text": v}
        if "runin" in e:
            entry["runin"] = e["runin"]
        if k in F:
            f = F[k]
            entry.update(img=latex_figs.data_uri(f["png"]), kind=f["kind"] + (" " + f["number"] if f.get("number") else ""), figSource=f["source"])
        paragraphs.append(entry)
    review = {"section": a.section, "docId": a.doc_id, "focus": a.focus, "source": os.path.basename(a.file),
              "paragraphs": paragraphs, "hunks": H}
    tpl = open(os.path.join(HERE, "review-template.html"), encoding="utf-8").read()
    page = tpl.replace("/*__REVIEW_JSON__*/ null", json.dumps(review, ensure_ascii=False, indent=1)).replace("/*__TITLE__*/", a.title)
    open(a.out, "w", encoding="utf-8").write(page)
    if len(page.encode()) > 12_000_000:
        print(f"warning: {a.out} is {len(page.encode()) // 1_000_000} MB; artifacts must stay under 16 MB, so review a smaller range", file=sys.stderr)
    saved = sum(len(h["old"].split()) - len(h["new"].split()) for h in H if h.get("target") != "figure")
    delta = f"{saved} words shorter" if saved >= 0 else f"{-saved} words longer"
    nd = sum(1 for h in H if "diff" in h)
    figs = (f", {len(F)} rendered figures/tables" if F else "") + (f", {len(pairs)} figure changes with before/after renders" if pairs else "")
    print(f"{a.out}: {len(H)} hunks over {len(P)} paragraphs{figs}, {delta} if all accepted, {nd} with a word-level view; db doc reviews/{a.doc_id}")
    return 0

if __name__ == "__main__":
    sys.exit(main())

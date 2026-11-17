#!/usr/bin/env python3
"""Render the figures and tables of a LaTeX source so the review page can show them as images.

build_review.py calls extract_floats() on the reviewed LaTeX, which swaps every
figure, figure*, table, table*, wrapfigure, wraptable and bare tikzpicture for a
placeholder paragraph and returns the float's body and caption. render() then
compiles all bodies in ONE run of the document's own engine, using the main
file's real preamble (its class, packages, colors, TikZ libraries and macros)
plus the preview package, so each float comes out on its own page at the width
it has in the paper, with a wide margin that is then trimmed to the actual ink
(some TikZ drawings spill past their bounding box). The \\bibcite and \\newlabel lines of the main file's .aux
are copied in so citations and cross-references print as in the paper. Pages become trimmed PNGs, cached under
~/.cache/ube/figs keyed on the preamble, the body, and the size and mtime of
every file the body \\includegraphics-es or \\input-s.

For a figure hunk (a proposed edit to the float's LaTeX source), build_review.py renders the
float before and after the edit with "notrim" set and calls align_pair() so the two images share
one crop box and the page can flip, swipe, or pixel-diff between them.

The caption is not drawn into the image; the page shows it as editable text
under the image, so hunks can target it like any other paragraph.

Rendering is not optional: if a float fails to compile, render() raises
FigureError naming the float, its source file, and the LaTeX errors.

Standalone use, to check that a file's figures render:
  python3 latex_figs.py FILE.tex [--main main.tex] [--engine pdflatex] [-o outdir]
"""
import base64, hashlib, json, os, re, shutil, subprocess, sys, tempfile

FLOAT_ENVS = ["figure*", "figure", "table*", "table", "wrapfigure", "wraptable", "tikzpicture"]
BEGIN = re.compile(r"\\begin\{(" + "|".join(re.escape(e) for e in FLOAT_ENVS) + r")\}")
CACHE = os.path.expanduser("~/.cache/ube/figs")
PLACEHOLDER = "@@UBEFIG{}@@"

class FigureError(Exception):
    pass

def strip_comment_lines(src):
    return "\n".join(l for l in src.split("\n") if not l.lstrip().startswith("%"))

def match_brace(s, i):
    """s[i] == '{'; return the index just past its matching '}'."""
    depth = 0
    for j in range(i, len(s)):
        c = s[j]
        if c == "\\":
            continue
        if c == "{" and (j == 0 or s[j - 1] != "\\"):
            depth += 1
        elif c == "}" and (j == 0 or s[j - 1] != "\\"):
            depth -= 1
            if depth == 0:
                return j + 1
    raise FigureError("unbalanced braces near: " + s[i:i + 80])

def env_end(src, name, start):
    """start is just past \\begin{name}; return (end of body, end of \\end{name})."""
    pat = re.compile(r"\\(begin|end)\{" + re.escape(name) + r"\}")
    depth = 1
    for m in pat.finditer(src, start):
        depth += 1 if m.group(1) == "begin" else -1
        if depth == 0:
            return m.start(), m.end()
    raise FigureError(f"\\begin{{{name}}} has no matching \\end")

def find_main(path, explicit=None):
    """The main .tex (has \\documentclass and \\begin{document}); prefer one that inputs `path`."""
    if explicit:
        return os.path.abspath(explicit)
    path = os.path.abspath(path)
    stem = os.path.splitext(os.path.basename(path))[0]
    d, cands = os.path.dirname(path), []
    for _ in range(4):
        for f in sorted(os.listdir(d)):
            if f.endswith(".tex"):
                p = os.path.join(d, f)
                try:
                    t = open(p, encoding="utf-8", errors="replace").read()
                except OSError:
                    continue
                if "\\documentclass" in t and "\\begin{document}" in t:
                    rel = os.path.splitext(os.path.relpath(path, d))[0]
                    score = 2 if re.search(r"\\(input|include)\{(%s|%s)(\.tex)?\}" % (re.escape(rel), re.escape(stem)), strip_comment_lines(t)) else 0
                    score += 1 if f == "main.tex" else 0
                    cands.append((score, p))
        if cands:
            break
        if os.path.dirname(d) == d:
            break
        d = os.path.dirname(d)
    if not cands:
        return None
    cands.sort(key=lambda x: -x[0])
    return cands[0][1]

def resolve_tex(name, root):
    for cand in (name, name + ".tex"):
        p = os.path.join(root, cand)
        if os.path.isfile(p):
            return p
    return None

def inline_float_inputs(src, root, depth=0):
    """Replace \\input{f} with f's text when f contains a float, so the float is found and its caption reviewed."""
    if depth > 3:
        return src
    def sub(m):
        p = resolve_tex(m.group(2), root)
        if not p:
            return m.group(0)
        t = strip_comment_lines(open(p, encoding="utf-8", errors="replace").read())
        if not BEGIN.search(t):
            return m.group(0)
        t = inline_float_inputs(t, root, depth + 1)
        rel = os.path.relpath(p, root)
        return f"\n\n%UBE-SOURCE {rel}\n{t}\n%UBE-SOURCE-END\n\n"
    return re.sub(r"\\(input|include)\{([^}]*)\}", sub, src)

def depth_at(s, pos):
    """How many \\begin{..} are open at pos (subfigures, minipages, tabulars...)."""
    d = 0
    for m in re.finditer(r"\\(begin|end)\{[^}]*\}", s[:pos]):
        d += 1 if m.group(1) == "begin" else -1
    return d

def take_captions(body):
    """Remove the float's own \\caption[..]{..} (not subfigure captions) and \\label{..}; return (body, [caption source], captype)."""
    caps, out, i, captype = [], [], 0, None
    for m in re.finditer(r"\\caption(?:of\{([^}]*)\})?\s*(\[[^\]]*\])?\s*\{", body):
        if m.start() < i or depth_at(body, m.start()) != 0:
            continue
        captype = captype or m.group(1)
        end = match_brace(body, m.end() - 1)
        caps.append(body[m.end():end - 1])
        out.append(body[i:m.start()]); i = end
    out.append(body[i:])
    body = "".join(out)
    return body, caps, captype

def extract_floats(src, root, source_name):
    """Return (src with floats replaced by placeholder paragraphs, [float dicts])."""
    floats, out, pos, cur_src = [], [], 0, source_name
    src = inline_float_inputs(src, root)
    while True:
        m = BEGIN.search(src, pos)
        if not m:
            out.append(src[pos:]); break
        for mm in re.finditer(r"%UBE-SOURCE(-END)?(?: (.*))?", src[pos:m.start()]):
            cur_src = source_name if mm.group(1) else mm.group(2)
        env = m.group(1)
        body_end, blk_end = env_end(src, env, m.end())
        head, j = src[m.end():body_end], 0
        # the environment's own [placement] and {width} arguments
        width = None
        while True:
            h = head[j:]
            sp = len(h) - len(h.lstrip())
            if h.lstrip().startswith("["):
                j += sp + h.lstrip().index("]") + 1
            elif env.startswith("wrap") and h.lstrip().startswith("{"):
                k = j + sp
                e = match_brace(head, k)
                arg = head[k + 1:e - 1]
                if width is None and not re.fullmatch(r"[lrioLRIO]", arg.strip()):
                    width = arg
                elif width is None:
                    pass
                j = e
                if width is not None:
                    break
            else:
                break
        body = head[j:]
        if env == "tikzpicture":
            body, caps, captype = src[m.start():blk_end], [], None
        else:
            body, caps, captype = take_captions(body)
        kind = "table" if env.startswith("table") or env == "wraptable" or captype == "table" else "figure"
        if env in ("figure*", "table*"):
            width = "\\textwidth"
        floats.append({"env": env, "kind": kind, "width": width or "\\columnwidth", "body": body.strip(),
                       "captions": caps, "source": cur_src})
        out.append(src[pos:m.start()] + "\n\n" + PLACEHOLDER.format(len(floats) - 1) + "\n\n")
        pos = blk_end
    text = "".join(out)
    text = re.sub(r"%UBE-SOURCE(-END)?[^\n]*", "", text)
    return text, floats

def preamble_of(main):
    t = open(main, encoding="utf-8", errors="replace").read()
    i = t.find("\\begin{document}")
    if i < 0:
        raise FigureError(f"{main} has no \\begin{{document}}")
    return t[:i]

def label_numbers(main):
    """{label: printed number} from the main file's .aux (\\newlabel{fig:x}{{3}{7}...}); {} if not built yet."""
    if not main:
        return {}
    aux = os.path.splitext(main)[0] + ".aux"
    if not os.path.exists(aux):
        return {}
    out = {}
    for m in re.finditer(r"^\\newlabel\{([^}]*)\}\{\{([^{}]*)\}", open(aux, encoding="utf-8", errors="replace").read(), flags=re.M):
        out[m.group(1)] = m.group(2)
    return out

def graphics_dirs(preamble, root):
    dirs = [root]
    m = re.search(r"\\graphicspath\s*\{((?:\{[^}]*\})+)\}", preamble)
    if m:
        dirs += [os.path.join(root, d) for d in re.findall(r"\{([^}]*)\}", m.group(1))]
    return dirs

def deps_signature(body, dirs):
    sig = []
    for name in re.findall(r"\\(?:includegraphics\*?(?:\[[^\]]*\])?|input|include|lstinputlisting(?:\[[^\]]*\])?)\s*\{([^}]*)\}", body):
        for d in dirs:
            for ext in ("", ".pdf", ".png", ".jpg", ".jpeg", ".eps", ".tex"):
                p = os.path.join(d, name + ext)
                if os.path.isfile(p):
                    st = os.stat(p); sig.append(f"{p}:{st.st_size}:{st.st_mtime_ns}")
    return sig

def wrap(f):
    if f["env"] == "tikzpicture":
        return "\\begin{preview}" + f["body"] + "\\end{preview}"
    cap = "table" if f["kind"] == "table" else "figure"
    return ("\\begin{preview}\\begin{minipage}{%s}\\makeatletter\\def\\@captype{%s}\\makeatother\\centering\n%s\n\\end{minipage}\\end{preview}"
            % (f["width"], cap, f["body"]))

def log_errors(log):
    lines, errs = log.split("\n"), []
    for k, l in enumerate(lines):
        if l.startswith("!") or re.match(r"^\S+\.tex:\d+: ", l):
            errs.append(" ".join(x.strip() for x in lines[k:k + 3] if x.strip()))
    return errs

def compile_pages(preamble, bodies, root, engine, workdir, aux=None):
    tex = (preamble + "\n\\usepackage[active,tightpage]{preview}\n\\setlength\\PreviewBorder{72pt}\n"
           "\\begin{document}\n\\pagestyle{empty}\n" + "\n".join(b + "\\typeout{UBE-SNIPPET-DONE}\n\\clearpage" for b in bodies) + "\n\\end{document}\n")
    job = os.path.join(workdir, "ubefigs.tex")
    if aux and os.path.exists(aux):   # the paper's .aux, so \\cite and \\ref print real numbers
        keep = [l for l in open(aux, encoding="utf-8", errors="replace") if l.startswith(("\\bibcite{", "\\newlabel{"))]
        open(os.path.join(workdir, "ubefigs.aux"), "w", encoding="utf-8").write("\\relax\n" + "".join(keep))
    open(job, "w", encoding="utf-8").write(tex)
    env = dict(os.environ, TEXINPUTS=root + "//:" + os.environ.get("TEXINPUTS", ""))
    r = subprocess.run([engine, "-interaction=nonstopmode", "-output-directory=" + workdir, job],
                       cwd=root, env=env, capture_output=True, text=True, errors="replace", timeout=600)
    log = open(os.path.join(workdir, "ubefigs.log"), encoding="utf-8", errors="replace").read() if os.path.exists(os.path.join(workdir, "ubefigs.log")) else r.stdout
    pdf = os.path.join(workdir, "ubefigs.pdf")
    return pdf, snippet_pages(pdf, log, len(bodies), workdir), log_errors(log)

def snippet_pages(pdf, log, n, workdir):
    """Page numbers holding the n previews. Snippets ship in order before anything a class adds at
    \\end{document} (acmart adds a "Temporary page!"), so they are pages 1..n; a blank one means that
    float drew nothing and is dropped so the caller reports it."""
    shipped = len(re.findall(r"^UBE-SNIPPET-DONE", log, flags=re.M))
    if shipped != n or not os.path.exists(pdf):
        return []
    inked = set(content_pages(pdf, workdir))
    return [k for k in range(1, n + 1) if k in inked]

def content_pages(pdf, workdir):
    """1-based numbers of the non-blank pages."""
    if not os.path.exists(pdf):
        return []
    subprocess.run(["pdftoppm", "-r", "12", "-gray", "-png", pdf, os.path.join(workdir, "thumb")], check=True)
    pages = []
    for f in sorted(os.listdir(workdir)):
        m = re.fullmatch(r"thumb-0*(\d+)\.png", f)
        if m:
            lo = subprocess.run(["convert", os.path.join(workdir, f), "-format", "%[fx:minima]", "info:"], capture_output=True, text=True).stdout.strip()
            if lo and float(lo) < 0.98:
                pages.append(int(m.group(1)))
    return sorted(pages)

def to_png(pdf, page, out, dpi, trim=True):
    base = out[:-4]
    subprocess.run(["pdftoppm", "-f", str(page), "-l", str(page), "-r", str(dpi), "-png", "-singlefile", pdf, base], check=True)
    if trim and shutil.which("convert"):
        subprocess.run(["convert", out, "-trim", "+repage", "-bordercolor", "white", "-border", "10", out], check=True)

def align_pair(before, after):
    """Given two UNTRIMMED renders of one float (before and after a figure hunk), return their PNG bytes
    cropped to the same box so they overlay pixel for pixel. preview pages put the float's top-left
    corner at the same offset and share its width, so padding both to the larger size from the top-left
    and trimming to the union of their ink lines them up."""
    if not shutil.which("convert"):
        raise FigureError("ImageMagick `convert` is needed to compare figure versions")
    with tempfile.TemporaryDirectory(prefix="ubepair-") as wd:
        size = lambda f: [int(x) for x in subprocess.run(["identify", "-format", "%w %h", f], capture_output=True, text=True, check=True).stdout.split()]
        (w1, h1), (w2, h2) = size(before), size(after)
        W, H = max(w1, w2), max(h1, h2)
        pa, pb = os.path.join(wd, "a.png"), os.path.join(wd, "b.png")
        for src, dst in ((before, pa), (after, pb)):
            subprocess.run(["convert", src, "-background", "white", "-gravity", "NorthWest", "-extent", f"{W}x{H}", dst], check=True)
        geo = subprocess.run(["convert", pa, pb, "-compose", "darken", "-composite", "-trim", "-format", "%w %h %X %Y", "info:"],
                             capture_output=True, text=True, check=True).stdout.split()
        w, h, x, y = int(geo[0]), int(geo[1]), int(geo[2]), int(geo[3])
        out = []
        for src in (pa, pb):
            dst = src[:-4] + "-c.png"
            subprocess.run(["convert", src, "-crop", f"{w}x{h}+{x}+{y}", "+repage", "-bordercolor", "white", "-border", "10", dst], check=True)
            out.append(open(dst, "rb").read())
        return out

def render(floats, main, engine="pdflatex", dpi=200):
    """Fill f["png"] (bytes) for every float, compiling only those not already cached."""
    if not main:
        raise FigureError("could not find the main .tex file (with \\documentclass and \\begin{document}); pass --main")
    root = os.path.dirname(os.path.abspath(main))
    pre = preamble_of(main)
    aux = os.path.splitext(main)[0] + ".aux"
    aux_sig = hashlib.sha256(open(aux, "rb").read()).hexdigest() if os.path.exists(aux) else ""
    dirs = graphics_dirs(pre, root)
    os.makedirs(CACHE, exist_ok=True)
    todo = []
    for f in floats:
        key = hashlib.sha256(json.dumps([engine, dpi, pre, aux_sig, wrap(f), deps_signature(f["body"], dirs)] + (["notrim"] if f.get("notrim") else [])).encode()).hexdigest()[:24]
        f["cache"] = os.path.join(CACHE, key + ".png")
        if not os.path.exists(f["cache"]):
            todo.append(f)
    if todo:
        with tempfile.TemporaryDirectory(prefix="ubefigs-") as wd:
            pdf, pages, errs = compile_pages(pre, [wrap(f) for f in todo], root, engine, wd, aux)
            if len(pages) != len(todo) or errs:
                bad = []
                for f in todo:   # compile one at a time to say which float is broken
                    with tempfile.TemporaryDirectory(prefix="ubefig-") as wd1:
                        p1, n1, e1 = compile_pages(pre, [wrap(f)], root, engine, wd1, aux)
                        if len(n1) != 1 or e1:
                            first = f["body"].strip().split("\n")[0][:70]
                            bad.append(f"- {f['kind']} in {f['source']} ({f['env']}, starts {first!r}):\n    " + "\n    ".join(e1[:4] or ["no page produced"]))
                        else:
                            to_png(p1, n1[0], f["cache"], dpi, not f.get("notrim"))
                if bad:
                    raise FigureError(f"{len(bad)} of {len(todo)} floats failed to render with {engine} using the preamble of {main}:\n" + "\n".join(bad))
            else:
                for k, f in enumerate(todo):
                    to_png(pdf, pages[k], f["cache"], dpi, not f.get("notrim"))
    for f in floats:
        f["png"] = open(f["cache"], "rb").read()
    return floats

def data_uri(png):
    return "data:image/png;base64," + base64.b64encode(png).decode()

if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("file"); ap.add_argument("--main"); ap.add_argument("--engine", default="pdflatex"); ap.add_argument("-o", "--out", default=None)
    a = ap.parse_args()
    main = find_main(a.file, a.main)
    root = os.path.dirname(main) if main else os.path.dirname(os.path.abspath(a.file))
    src = strip_comment_lines(open(a.file, encoding="utf-8").read())
    _, fl = extract_floats(src, root, os.path.relpath(os.path.abspath(a.file), root))
    try:
        render(fl, main, a.engine)
    except FigureError as e:
        sys.exit(str(e))
    for k, f in enumerate(fl):
        print(f"{k}: {f['kind']} ({f['env']}) from {f['source']}: {len(f['png']) // 1024} KB, {len(f['captions'])} caption(s) -> {f['cache']}")
        if a.out:
            os.makedirs(a.out, exist_ok=True); shutil.copy(f["cache"], os.path.join(a.out, f"float{k}.png"))

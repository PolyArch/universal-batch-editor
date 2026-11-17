# Universal Batch Editor (UBE) 🍠

A Claude Code skill for **suggested edits with accept/reject**. You give it a review focus, such as `concision`, `cut 15% for length`, or `claims that need evidence`. Claude proposes discrete, numbered changes with a one-line reason each and publishes them as a review page. You accept or reject each change and leave notes, and the page saves as you go. Claude then applies only what you accepted.

It works on LaTeX, Markdown, and plain text. For LaTeX, figures and tables appear as rendered images, not source. A proposed change to a figure's source (a TikZ label, a color, a table cell) shows up as a **Before / After / Swipe / Diff** comparison.

## Install

```sh
git clone https://github.com/PolyArch/universal-batch-editor.git ~/.claude/skills/universal-batch-editor
```

Restart Claude Code. The skill is listed as `universal-batch-editor`, and Claude also uses it on its own when you ask for an edit pass or suggested edits.

For the short `/ube` alias, also install the command file:

```sh
mkdir -p ~/.claude/commands && cp ~/.claude/skills/universal-batch-editor/ube-command.md ~/.claude/commands/ube.md
```

To use it in one project only, clone it into `<project>/.claude/skills/universal-batch-editor` instead.

Update with `git -C ~/.claude/skills/universal-batch-editor pull`.

### Requirements

- Python 3 (standard library only)
- For LaTeX figures: a TeX installation (`pdflatex` or `lualatex`), `pdftoppm` (poppler-utils), and ImageMagick (`convert`, `identify`)
- The review page is published as a claude.ai Artifact with a small database for saving decisions, so your Claude account needs Artifacts

## Use

In Claude Code:

```
/ube concision on 2_background.tex
/universal-batch-editor cut about 200 words from Section 4
/universal-batch-editor terminology consistency
```

Or just ask: "give me suggested edits on the intro for clarity". Open the link Claude gives you, decide each change (decisions save as you go), and tell Claude you're done.

## Files

- `SKILL.md`: the instructions Claude follows
- `build_review.py`: splits a file into numbered paragraphs, validates hunks, and builds the page
- `latex_figs.py`: renders LaTeX floats with the paper's own preamble and aligns before/after renders
- `word_diff.py`: computes the word-level diff shown for similar wording
- `review-template.html`: the review page
- `ube-command.md`: the `/ube` alias; copy it to `~/.claude/commands/ube.md`

## Contributing

Send pull requests to `main`. If you change the page or the build, rebuild a page on a real paper and look at it before pushing.

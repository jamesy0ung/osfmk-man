#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.9"
# dependencies = []
# ///
"""Convert the Mach API HTML man pages from xnu/osfmk/man into man(7) roff pages.

The source pages are hand-written 1990s HTML with unclosed <p>/<dt>/<dd>
tags, unescaped '<' in running text (e.g. <mach/host_info.h>), leftover
roff string escapes (\\*L, \\*V, \\*O), and three Netscape-generated pages
that use <b>/<i>/&nbsp; and explicit </dt></dd>. This script parses them
into a proper tree with HTML implied-close rules, then renders man(7)
macros, preserving the text word for word.

Usage:
    ./html2man.py SRC_DIR DST_DIR

e.g. ./html2man.py /Users/james/projects/source/xnu/osfmk/man man2.new
"""

from __future__ import annotations

import argparse
import re
import sys
from html.parser import HTMLParser
from pathlib import Path

KNOWN_TAGS = (
    "a b blockquote body br dd dl dt h2 h3 h4 head hr html i li meta p pre "
    "strong title ul var"
).split()

# Escape any '<' that does not open a real tag (the pages contain literal
# text like <mach/host_info.h> and <exception type mask, ...>).
_UNKNOWN_LT = re.compile(
    r"<(?!(?:/?(?:%s)[\s>])|!)" % "|".join(KNOWN_TAGS), re.IGNORECASE
)

VOID_TAGS = {"hr", "br", "meta"}

# Tags whose content is skipped entirely.
SKIP_TAGS = {"head", "title", "meta", "hr"}

MAX_WIDTH = 72


class Node:
    __slots__ = ("tag", "children")

    def __init__(self, tag: str):
        self.tag = tag
        self.children: list = []  # Node or str (text)


class TreeBuilder(HTMLParser):
    """Builds a Node tree, applying HTML4 implied-end-tag rules."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("root")
        self.stack = [self.root]

    def _close_implied(self, incoming: str) -> None:
        top = lambda: self.stack[-1].tag
        if incoming in ("dt", "dd"):
            while top() in ("p", "dt", "dd"):
                self.stack.pop()
        elif incoming == "li":
            while top() in ("p", "li"):
                self.stack.pop()
        elif incoming in ("p", "pre", "dl", "ul", "blockquote", "hr"):
            while top() == "p":
                self.stack.pop()
        elif incoming in ("h2", "h3", "h4"):
            # Section headings pop back to the top-level flow.
            while top() not in ("root", "html", "body", "blockquote"):
                self.stack.pop()

    def handle_starttag(self, tag, attrs):
        self._close_implied(tag)
        node = Node(tag)
        self.stack[-1].children.append(node)
        if tag not in VOID_TAGS:
            self.stack.append(node)

    def handle_endtag(self, tag):
        if tag in VOID_TAGS:
            return
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return
        # Unmatched end tag: ignore.

    def handle_data(self, data):
        if data:
            self.stack[-1].children.append(data)


def parse_html(raw: str) -> Node:
    builder = TreeBuilder()
    builder.feed(_UNKNOWN_LT.sub("&lt;", raw))
    builder.close()
    return builder.root


class Roff:
    """Accumulates inline text and emits filled, escaped roff lines."""

    def __init__(self):
        self.lines: list[str] = []
        self.buf: list[str] = []
        self.pending: str | None = None  # macro to emit before next paragraph
        self.fonts: list[str] = []
        # Suppress paragraph macros until content is flushed (used so the
        # first paragraph of a .TP/.IP body follows its tag directly).
        self.suppress = False

    # -- inline ----------------------------------------------------------

    def push_font(self, f: str) -> None:
        self.buf.append("\\f" + f)
        self.fonts.append(f)

    def pop_font(self) -> None:
        if self.fonts:
            self.fonts.pop()
        self.buf.append("\\f" + (self.fonts[-1] if self.fonts else "R"))

    def text(self, s: str) -> None:
        s = s.replace("\xa0", " ")
        # Leftover roff string registers in the HTML: \*L (literal/bold),
        # \*V (variable/italic), \*O (restore previous font).
        for tok in re.split(r"(\\\*[LVO])", s):
            if tok == "\\*L":
                self.push_font("B")
            elif tok == "\\*V":
                self.push_font("I")
            elif tok == "\\*O":
                self.pop_font()
            elif tok:
                self.buf.append(tok.replace("\\", "\\e"))

    # -- block -----------------------------------------------------------

    @staticmethod
    def _protect(line: str) -> str:
        return "\\&" + line if line.startswith((".", "'")) else line

    def flush(self) -> None:
        words = "".join(self.buf).split()
        self.buf = []
        if not words:
            return
        if self.pending and not (
            self.pending == ".PP"
            and self.lines
            and self.lines[-1].startswith((".SH", ".SS"))
        ):
            self.lines.append(self.pending)
        self.pending = None
        self.suppress = False
        line = ""
        for w in words:
            if not line:
                line = w
            elif len(line) + 1 + len(w) <= MAX_WIDTH:
                line += " " + w
            else:
                self.lines.append(self._protect(line))
                line = w
        self.lines.append(self._protect(line))

    def para(self, macro: str) -> None:
        self.flush()
        if not self.suppress:
            self.pending = macro

    def macro(self, m: str) -> None:
        self.flush()
        self.pending = None
        self.suppress = False
        self.lines.append(m)

    def tag_body(self) -> None:
        """The next paragraph is a .TP/.IP body: no macro before it."""
        self.pending = None
        self.suppress = True

    def line_break(self) -> None:
        self.flush()
        if self.lines and not self.lines[-1].startswith("."):
            self.lines.append(".br")

    def verbatim(self, raw: str) -> None:
        lines = [l.rstrip() for l in raw.split("\n")]
        while lines and not lines[0]:
            lines.pop(0)
        while lines and not lines[-1]:
            lines.pop()
        self.lines.extend(self._protect(l) for l in lines)


def render_pre(node: Node, r: Roff) -> None:
    if r.lines and not r.lines[-1].startswith(".SH"):
        r.para(".PP")
    r.macro(".nf")
    # Collect verbatim text with inline fonts, preserving whitespace.
    save_buf, r.buf = r.buf, []
    _walk_inline(node, r)
    raw, r.buf = "".join(r.buf), save_buf
    r.verbatim(raw)
    r.macro(".fi")


def _walk_inline(node: Node, r: Roff) -> None:
    for c in node.children:
        if isinstance(c, str):
            r.text(c)
        elif c.tag in ("strong", "b"):
            r.push_font("B")
            _walk_inline(c, r)
            r.pop_font()
        elif c.tag in ("var", "i"):
            r.push_font("I")
            _walk_inline(c, r)
            r.pop_font()
        elif c.tag == "br":
            r.text("\n")
        elif c.tag not in SKIP_TAGS:
            _walk_inline(c, r)


def flat_text(nodes: list) -> str:
    """Render nodes to a single roff-escaped, space-normalized string."""
    r = Roff()
    for n in nodes:
        render(n, r)
    r.pending = None
    r.flush()
    words = []
    for line in r.lines:
        if line.startswith("."):
            continue
        words.append(line[2:] if line.startswith("\\&") else line)
    return " ".join(" ".join(words).split())


def quote_arg(s: str) -> str:
    return '"%s"' % s.replace('"', "") if (" " in s or not s) else s


def _contains_heading(node: Node) -> bool:
    for c in node.children:
        if isinstance(c, Node) and (
            c.tag in ("h2", "h3", "h4") or _contains_heading(c)
        ):
            return True
    return False


def render(node, r: Roff, para: str = ".PP", depth: int = 0) -> None:
    if isinstance(node, str):
        r.text(node)
        return
    t = node.tag
    if t in SKIP_TAGS:
        return
    if t in ("root", "html", "body", "a"):
        for c in node.children:
            render(c, r, para, depth)
    elif t in ("strong", "b"):
        r.push_font("B")
        for c in node.children:
            render(c, r, para, depth)
        r.pop_font()
    elif t in ("var", "i"):
        r.push_font("I")
        for c in node.children:
            render(c, r, para, depth)
        r.pop_font()
    elif t == "br":
        r.line_break()
    elif t == "p":
        r.para(para)
        for c in node.children:
            render(c, r, para, depth)
        r.para(para)
    elif t in ("h2", "h3"):
        r.macro(".SH " + quote_arg(flat_text(node.children)))
    elif t == "h4":
        r.macro(".SS " + quote_arg(flat_text(node.children)))
    elif t == "pre":
        render_pre(node, r)
    elif t == "blockquote":
        # .SH/.SS implicitly close .RS, so a blockquote containing
        # headings (the index page) cannot be indented as a block.
        if _contains_heading(node) or not flat_text(node.children):
            for c in node.children:
                render(c, r, para, depth)
        else:
            r.macro(".RS")
            for c in node.children:
                render(c, r, para, depth + 1)
            r.macro(".RE")
    elif t in ("dl", "ul"):
        nested = depth > 0
        if nested:
            r.macro(".RS")
        for c in node.children:
            if isinstance(c, Node) and c.tag == "dt":
                r.macro(".TP")
                tag_line = flat_text(c.children)
                if tag_line:
                    r.lines.append(Roff._protect(tag_line))
                r.tag_body()
            elif isinstance(c, Node) and c.tag == "dd":
                for cc in c.children:
                    render(cc, r, ".IP", depth + 1)
                r.para(".IP")
            elif isinstance(c, Node) and c.tag == "li":
                r.macro(".IP \\(bu")
                r.tag_body()
                for cc in c.children:
                    render(cc, r, ".IP", depth + 1)
            else:
                render(c, r, para, depth)
        if nested:
            r.macro(".RE")
        r.para(para)
    else:
        for c in node.children:
            render(c, r, para, depth)


def top_level_flow(root: Node) -> list:
    """Unwrap <html>/<body>, skipping <head>, to get the page's flow nodes."""
    flow = []
    for n in root.children:
        if isinstance(n, Node) and n.tag == "html":
            for m in n.children:
                if isinstance(m, Node) and m.tag == "head":
                    continue
                if isinstance(m, Node) and m.tag == "body":
                    flow.extend(m.children)
                else:
                    flow.append(m)
        else:
            flow.append(n)
    return flow


def find_title(root: Node) -> str:
    stack = [root]
    while stack:
        n = stack.pop()
        if isinstance(n, Node):
            if n.tag == "title":
                return " ".join(flat_text_plain(n).split())
            stack.extend(c for c in n.children if isinstance(c, Node))
    return ""


def flat_text_plain(node: Node) -> str:
    parts = []
    for c in node.children:
        parts.append(c if isinstance(c, str) else flat_text_plain(c))
    return "".join(parts)


# The one-line summary is "<strong>Function</strong> - description".
_SUMMARY_PREFIX = re.compile(r"^\\fB([^\\]+)\\fR\s*-\s*")


def convert(src_file: Path) -> str:
    root = parse_html(src_file.read_text(encoding="iso-8859-1"))
    flow = top_level_flow(root)

    # Split the flow at the headings: h2 (page name), then the part before
    # the first h3 holds the one-line summary.
    name = src_file.stem
    lead: list = []
    body: list = []
    seen_h3 = False
    first_h2 = True
    for n in flow:
        if isinstance(n, Node) and n.tag == "h2" and first_h2:
            name = " ".join(flat_text_plain(n).split()) or name
            first_h2 = False
        elif not seen_h3 and isinstance(n, Node) and n.tag == "h3":
            seen_h3 = True
            body.append(n)
        elif seen_h3:
            body.append(n)
        else:
            lead.append(n)

    summary = flat_text(lead) or find_title(root)
    summary = _SUMMARY_PREFIX.sub("", summary)

    r = Roff()
    r.lines.append(
        '.\\" Generated by html2man.py from %s \\(em do not edit.' % src_file.name
    )
    r.lines.append(
        '.TH %s 2 "" "Mach Kernel Interface" "Mach API"' % name.upper()
    )
    r.macro(".SH NAME")
    r.lines.append(Roff._protect("%s \\- %s" % (name, summary)))
    for n in body:
        render(n, r)
    r.flush()
    return "\n".join(r.lines) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("src", type=Path, help="directory containing the .html man pages")
    ap.add_argument("dst", type=Path, help="directory to write the .2 roff pages into")
    args = ap.parse_args(argv)

    if args.src.resolve() == args.dst.resolve():
        print("src and dst must be different directories", file=sys.stderr)
        return 1
    args.dst.mkdir(parents=True, exist_ok=True)
    sources = sorted(args.src.glob("*.html"))
    if not sources:
        print("no .html files found in %s" % args.src, file=sys.stderr)
        return 1
    for src_file in sources:
        out = args.dst / (src_file.stem + ".2")
        out.write_text(convert(src_file), encoding="utf-8")
    print("converted %d pages -> %s" % (len(sources), args.dst))
    return 0


if __name__ == "__main__":
    sys.exit(main())

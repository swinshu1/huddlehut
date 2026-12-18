"""Render Markdown from board posts and waiting cards for the local viewer."""

import re
from functools import lru_cache
from html import escape
from itertools import pairwise
from urllib.parse import urlsplit

from markdown_it import MarkdownIt
from markdown_it.token import Token


class PostMarkdown(MarkdownIt):
    def validateLink(self, url: str) -> bool:
        try:
            parts = urlsplit(url)
        except ValueError:
            return False
        return parts.scheme in {"http", "https"} and bool(parts.netloc)


def _link_open(renderer, tokens, index, options, env):
    tokens[index].attrSet("target", "_blank")
    tokens[index].attrSet("rel", "noopener noreferrer")
    return renderer.renderToken(tokens, index, options, env)


def _image(renderer, tokens, index, options, env):
    return escape(renderer.renderInlineAsText(tokens[index].children or [], options, env))


# Posts come from other sessions. Keep raw HTML inert and avoid loading remote images.
_MARKDOWN = PostMarkdown("js-default", {"breaks": True})
_MARKDOWN.add_render_rule("link_open", _link_open)
_MARKDOWN.add_render_rule("image", _image)


def _restore_table_breaks(content: str, tokens: list[Token]) -> str:
    """Older servers joined surrounding paragraphs to a table's outer pipes.
    Recover only bordered rows with matching column counts. Leave code and valid tables alone.
    """
    # Match the parser's line numbers, including CRLF and bare CR input.
    lines = re.split(r"\r\n?|\n", content)
    for opening, token in pairwise(tokens):
        if opening.type != "paragraph_open" or opening.level != 0 or not token.map:
            continue
        start, end = token.map
        if end - start < 3 or not re.fullmatch(r"\|(?:[ \t]*:?-+:?[ \t]*\|){2,}", lines[start + 1]):
            continue
        if any(t.type == "code_inline" and "|" in t.content for t in token.children or []):
            continue
        intro, sep, header = lines[start].partition(" |")
        if not sep or not intro.strip() or not header.endswith("|"):
            continue
        width = lines[start + 1].count("|")
        if any(len(re.findall(r"(?<!\\)\|", row)) != width for row in lines[start:end]):
            continue
        if not all(row.startswith("|") and row.endswith("|") for row in lines[start + 2:end - 1]):
            continue
        last, _, tail = lines[end - 1].rpartition("|")
        if not last.startswith("|") or (tail and not tail.startswith(" ")):
            continue
        lines[start] = intro + "\n\n|" + header
        if tail:
            lines[end - 1] = last + "|\n\n" + tail.lstrip()
    return "\n".join(lines)


@lru_cache(maxsize=2048)
def _post_format(content: str) -> tuple[str | None, bool]:
    env = {}
    tokens = _MARKDOWN.parse(content, env)
    if "|" in content and (restored := _restore_table_breaks(content, tokens)) != content:
        env = {}
        tokens = _MARKDOWN.parse(restored, env)
    if not tokens:
        return None, bool(env.get("references"))
    paragraph = [token.type for token in tokens] == ["paragraph_open", "inline", "paragraph_close"]
    if paragraph:
        inline = tokens[1].children or []
        if all(token.type in {"text", "softbreak"} for token in inline):
            text = "".join("\n" if token.type == "softbreak" else token.content for token in inline)
            if text == content.strip():
                return None, False
        structured = "\n" in content or any(token.type not in {"text", "code_inline"} for token in inline)
    else:
        structured = True
    return _MARKDOWN.renderer.render(tokens, _MARKDOWN.options, env), structured


def render_post(content: str) -> str | None:
    """Return formatted HTML when Markdown changed the presentation."""
    return _post_format(content)[0]


def has_structured_markdown(content: str) -> bool:
    """Whether prose cleanup could change Markdown structure."""
    return _post_format(content)[1]


def post_prose(content: str, *, keep_lines: bool = False) -> str:
    """Ignore code. Routing needs line starts, while file claims need distinct blocks."""
    br = "\n" if keep_lines else " "
    separators = {"code_inline": " " if keep_lines else "\0", "softbreak": br, "hardbreak": br}
    return ("\n" if keep_lines else "\0").join(
        "".join(separators.get(child.type, child.content) for child in token.children or [])
        for token in _MARKDOWN.parse(content)
        if token.type == "inline"
    )

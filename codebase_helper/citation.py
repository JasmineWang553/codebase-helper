"""Where a piece of code is, and how to show it with a link to its exact lines on GitHub."""

import re
from dataclasses import dataclass
from urllib.parse import quote


@dataclass(frozen=True)
class Citation:
    """Lines are 1-based and inclusive. The path is relative to the repo root."""

    repo_id: str
    commit: str
    path: str
    start_line: int
    end_line: int


@dataclass(frozen=True)
class Snippet:
    """Some lines of code and where they are."""

    citation: Citation
    text: str


def citation_url(citation: Citation) -> str:
    """A GitHub link to the exact lines, fixed to the indexed commit."""
    path = quote(citation.path, safe="/!~*'()")
    # Without this, GitHub shows rendered documents, which have no line numbers.
    is_document = re.search(r"\.(md|markdown|mdx|rst|adoc|ipynb)$", path, re.IGNORECASE)
    plain = "?plain=1" if is_document else ""
    lines = f"#L{citation.start_line}-L{citation.end_line}"
    return f"https://github.com/{citation.repo_id}/blob/{citation.commit}/{path}{plain}{lines}"


def show_code(snippet: Snippet) -> str:
    """Code as people and AI apps see it: where it is, a link, then numbered lines."""
    citation = snippet.citation
    lines = snippet.text.split("\n")
    numbered = [f"{number}: {line}" for number, line in enumerate(lines, citation.start_line)]
    where = f"{citation.path}:{citation.start_line}-{citation.end_line}"
    return "\n".join([where, citation_url(citation), *numbered])

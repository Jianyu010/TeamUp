"""Check same-page links in the leadership contract (issue #956)."""

import re
from pathlib import Path
from urllib.parse import unquote

_CONTRACT = Path("docs/modules/leadership.md")
_CONTRACT_PATH = Path(__file__).resolve().parents[3] / _CONTRACT
_HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]+(.+?)[ \t]*#*[ \t]*$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_INLINE_CODE = re.compile(r"(`+).*?\1(?!`)")
_LOCAL_LINK = re.compile(r"(?<!!)\[([^\]\n]+)\]\(#([^\s)]+)\)")


def _headings_and_links(markdown):
    anchors = set()
    links = []
    section = None
    fence = None
    for line_number, line in enumerate(markdown.splitlines(), 1):
        marker = _FENCE.match(line)
        if fence:
            if (
                marker
                and marker[1].startswith(fence)
                and not line[marker.end() :].strip()
            ):
                fence = None
            continue
        if marker:
            fence = marker[1]
            continue
        heading = _HEADING.match(line)
        if heading:
            stem = re.sub(r"[^\w -]", "", heading[1].lower()).replace(" ", "-")
            section = stem
            suffix = 1
            while section in anchors:
                section = f"{stem}-{suffix}"
                suffix += 1
            anchors.add(section)
        for label, fragment in _LOCAL_LINK.findall(_INLINE_CODE.sub("", line)):
            links.append((section, line_number, label, unquote(fragment)))
    return anchors, links


def test_leadership_projection_links_authority_to_the_authority_section():
    # #956 brief, Example uses 1.
    _, links = _headings_and_links(_CONTRACT_PATH.read_text(encoding="utf-8"))
    targets = [
        f"#{target}"
        for section, _, label, target in links
        if section == "leadership-projection" and label == "authority"
    ]
    assert targets == ["#authority"], (
        f"Leadership projection's authority link: {targets}"
    )


def test_leadership_contract_has_no_broken_same_page_links():
    # #956 brief, Example uses 2 and 3, scoped by the final line of the Brief.
    anchors, links = _headings_and_links(_CONTRACT_PATH.read_text(encoding="utf-8"))
    broken = [
        f"{_CONTRACT.as_posix()}:{line}: [{label}](#{target}) has no matching heading"
        for _, line, label, target in links
        if target not in anchors
    ]
    assert not broken, "\n".join(broken)

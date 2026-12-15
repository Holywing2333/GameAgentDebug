"""Keep a bounded, extractive view of the public gameplay contract."""

from pathlib import Path
import re


_DOCUMENT_LIMIT = 96_000
_EXCERPT_LIMIT = 4096
_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(\S.*?)\s*#*\s*$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_ACCEPTANCE = re.compile(
    r"\b(?:acceptance|verification|validation|success criteria|expected behavio[u]?r|regressions?)\b"
    r"|验收|验证|预期行为|回归", re.IGNORECASE,
)
_OUTCOME = re.compile(
    r"\b(?:progression|end states?|outcomes?|reproduction|requirements?|scope)\b"
    r"|推进|通关|结局|玩法需求|复现", re.IGNORECASE,
)
_PROGRESSION = re.compile(
    r"\b(?:progression|level transitions?|stage transitions?|end states?)\b"
    r"|关卡推进|关卡切换|阶段转换|结局", re.IGNORECASE,
)


def _headings(lines):
    fence = ""
    for index, line in enumerate(lines):
        boundary = _FENCE.match(line)
        if boundary and not fence:
            fence = boundary[1]
            continue
        if fence:
            if (boundary and boundary[1].startswith(fence) and not boundary[2].strip()):
                fence = ""
            continue
        heading = _HEADING.match(line)
        if heading:
            yield index, len(heading[1]), heading[2]


def _progression_references(headings, document):
    return tuple({"document": document, "heading": title, "line": index + 1}
                 for index, _, title in headings if _PROGRESSION.search(title))[:4]


def progression_sections(text, document):
    """Identify references to authored progression without assuming an engine layout."""
    return _progression_references(_headings(text[:_DOCUMENT_LIMIT].splitlines()), document)


def mechanic_passages(lines, identifiers):
    """Rank literal public requirements by identifier overlap. No inferred obligations.

    Inputs are (line number, text) pairs from a bounded document window.
    Both code identifiers and multiword labels can name a mechanic.
    """
    def terms(text):
        text = re.sub(r"([a-z])([A-Z])", r"\1 \2", text)
        return re.findall(r"[a-z]{3,}|[\u4e00-\u9fff]{2,}", text.casefold())

    labels = [terms(text) for text in identifiers if isinstance(text, str)]
    ignored = {"node", "object", "area", "default", "script", "position", "offset", "scene", "body"}
    words = {term for label in labels for term in label} - ignored
    phrases = {" ".join(label) for label in labels if len(label) > 1 and words.intersection(label)}
    ranked = []
    for number, line in lines:
        tokens = terms(line[:800])
        overlap = words.intersection(tokens)
        if not overlap:
            continue
        sequence = " " + " ".join(tokens) + " "
        exact = any(f" {phrase} " in sequence for phrase in phrases)
        # A table row dedicated to the mechanic outranks mentions in inventories.
        head = line.lstrip().lstrip("|").split("|", 1)[0] if line.lstrip().startswith("|") else ""
        named = bool(words.intersection(terms(head)))
        ranked.append((not named, not exact, -len(overlap), number, line[:480]))
    return [{"line": number, "excerpt": text} for *_, number, text in sorted(ranked)[:3]]


def contract_excerpt(path: Path):
    """Return the excerpt, the literal public prefix, and source progression references."""
    with path.open(encoding="utf-8-sig") as stream:
        text = stream.read(_DOCUMENT_LIMIT + 1)
    prefix = text[:_EXCERPT_LIMIT]
    lines = text[:_DOCUMENT_LIMIT].splitlines()
    headings = list(_headings(lines))
    progression = _progression_references(headings, path.name)
    if len(text) <= _EXCERPT_LIMIT:
        return text, prefix, progression

    sections = []
    for i, (start, depth, title) in enumerate(headings):
        # The document title cannot stand in for a specific outcome section.
        kind = 0 if _ACCEPTANCE.search(title) else 1 if _OUTCOME.search(title) else None
        if kind is None or depth == 1:
            continue
        end = next((headings[j][0] for j in range(i + 1, len(headings)) if headings[j][1] <= depth), len(lines))
        sections.append((kind, start, end))

    footnote = "[Public document excerpt. Inspect omitted lines in the source file.]"
    budget = _EXCERPT_LIMIT - len(footnote) - 2
    if not sections:
        return prefix[:budget] + "\n\n" + footnote, prefix, progression

    # Reserve space for the introduction and distribute the remainder over
    # named sections. Nested headings already represented by a parent are skipped.
    selected = []
    for _, start, end in sorted(sections):
        if any(start < last and first < end for first, last in selected):
            continue
        selected.append((start, end))
        if len(selected) == 4:
            break
    intro = min(first for first, _ in selected)
    if intro > 0:
        selected.insert(0, (0, intro))

    excerpts = []
    for index, (start, end) in enumerate(selected):
        allowance = budget // (len(selected) - index)
        body = []
        length = 0
        for line in lines[start:end]:
            if length + len(line) + 1 > allowance - 32:
                if not body:
                    body.append(line[:max(0, allowance - 35)] + "…")
                break
            body.append(line)
            length += len(line) + 1
        block = f"[Lines {start + 1}–{start + len(body)}]\n" + "\n".join(body).rstrip()
        excerpts.append((start, block))
        budget -= len(block) + 2
    ordered = [block for _, block in sorted(excerpts)]
    return "\n\n".join([*ordered, footnote]), prefix, progression

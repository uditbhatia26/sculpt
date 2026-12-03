"""
Numbers the optimizer may not invent.

Every figure in a draft's claims (bullets, summary, descriptions) must already appear in the
candidate's own material: the original resume or the profile pool. This check costs no model
call; the workflow sends a draft back for another attempt when it fails, and warns the user
if the result it returns still has a figure the check couldn't find in their material.

Deliberately lenient so it doesn't cry wolf: a figure passes if its value appears anywhere in
the source ("40%" passes when the source says "40 users"), "10K" matches "10,000", and numbers
glued to letters (S3, EC2, Web3, 3D, 2nd) are names, not figures.
"""
import re
from typing import Any, Iterable, List, Set

import yaml

# A number standing on its own, with an optional unit; not part of a word or a version string
_FIGURE = re.compile(
    r"(?<![A-Za-z0-9.])(\d+(?:[.,]\d+)*)\s*(%|percent\b|k\b|m\b|mm\b|bn\b|x\b)?(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_SCALE = {"k": 1_000, "m": 1_000_000, "mm": 1_000_000, "bn": 1_000_000_000}
# Phrases with digits that are not claims
_NOT_FIGURES = re.compile(r"\b24\s*[/x]\s*7\b", re.IGNORECASE)

# Sections and fields that hold facts restored or checked elsewhere, or names rather than claims
_SKIP_SECTIONS = {"education", "contact", "technical_skills", "skills", "certifications", "name", "links"}
_SKIP_FIELDS = {
    "period", "date", "dates", "start_date", "end_date", "duration", "year", "graduation_date",
    "location", "phone", "email", "url", "link", "links", "github", "linkedin", "portfolio", "website",
    "cgpa", "gpa", "percentage", "stack", "technologies", "tech_stack", "name", "company", "institution",
}


def _plain(number: str) -> str:
    """'10,000' -> '10000', '3.50' -> '3.5'."""
    n = number.replace(",", "")
    if "." in n:
        n = n.rstrip("0").rstrip(".")
    return n or "0"


def _values(number: str, unit: str) -> Set[str]:
    """Every spelling of one figure that counts as a match: '10K' -> {'10', '10000'}."""
    plain = _plain(number)
    out = {plain}
    scale = _SCALE.get((unit or "").lower())
    try:
        value = float(plain)
    except ValueError:
        return out
    if scale:
        out.add(_plain(f"{value * scale:f}"))
    elif value >= 1_000:                       # '10000' also matches '10K' and '10M' styles
        for s in (1_000, 1_000_000):
            if value % s == 0:
                out.add(_plain(f"{value / s:f}"))
    return out


def _figures(text: str) -> List[tuple]:
    text = _NOT_FIGURES.sub(" ", text or "")
    return [(m.group(0).strip(), _values(m.group(1), m.group(2))) for m in _FIGURE.finditer(text)]


def source_values(*texts: str) -> Set[str]:
    """Every figure value present in the candidate's own material."""
    out: Set[str] = set()
    for t in texts:
        for _, values in _figures(t):
            out |= values
    return out


def _walk_claims(node: Any, out: List[str], top: bool = False) -> None:
    if isinstance(node, dict):
        for k, v in node.items():
            key = str(k).lower()
            if (top and key in _SKIP_SECTIONS) or key in _SKIP_FIELDS:
                continue
            _walk_claims(v, out)
    elif isinstance(node, (list, tuple)):
        for v in node:
            _walk_claims(v, out)
    elif node is not None and not isinstance(node, bool):
        out.append(str(node))


def claim_texts(resume_yaml: str) -> List[str]:
    """The free-text claims of a resume: bullets, summary, descriptions."""
    try:
        data = yaml.safe_load(resume_yaml or "")
    except yaml.YAMLError:
        return [resume_yaml or ""]
    out: List[str] = []
    _walk_claims(data, out, top=True)
    return out


def unverified_figures(draft_yaml: str, original_yaml: str, extra_sources: Iterable[str] = ()) -> List[str]:
    """Figures in the draft's claims that appear nowhere in the original resume or the extra
    sources (the profile pool). In order of first appearance, without repeats."""
    known = source_values(original_yaml or "", *extra_sources)
    found: List[str] = []
    seen: Set[str] = set()
    for text in claim_texts(draft_yaml):
        for shown, values in _figures(text):
            if values & known or shown.lower() in seen:
                continue
            seen.add(shown.lower())
            found.append(shown)
    return found

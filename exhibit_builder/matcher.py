"""Matches files of the client folder to Exhibit List lines.

Rule-based and fully explainable: every assignment carries a score, a confidence level
and a human-readable reason. An AI step can later plug in for the unmatched / low-confidence rest.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import math

from .indexer import detect_kind, find_dates, tokens
from .models import DocInfo, ExhibitEntry, ExhibitList
from .russian import folder_hints, phon

ROLE_ORDER = {"original": 0, "translation": 1, "certificate": 2}   # firm-level setting later
HIGH, MEDIUM = 0.8, 0.5
MIN_RAW = 0.6            # minimum share of distinctive title words found in the document
KIND_BONUS = 0.3
SUGGEST_RAW = 0.3        # below MIN_RAW but still worth suggesting to a human


@dataclass
class Assignment:
    exhibit_id: str
    doc: DocInfo
    role: str                # original / translation / certificate
    score: float
    confidence: str          # high / medium
    reason: str


@dataclass
class Excluded:
    doc: DocInfo
    code: str                # DUPLICATE_FILE / FOREIGN_NAME / UNSUPPORTED_FORMAT
    reason: str


@dataclass
class Unmatched:
    doc: DocInfo
    reason: str
    low_confidence: bool = False


@dataclass
class MatchResult:
    assignments: List[Assignment] = field(default_factory=list)
    excluded: List[Excluded] = field(default_factory=list)
    unmatched: List[Unmatched] = field(default_factory=list)
    order: dict = field(default_factory=dict)       # exhibit id -> file names in the order a person set

    def for_exhibit(self, eid: str) -> List[Assignment]:
        """Originals, then translations, then certificates; inside each kind the order a person set by hand
        (files not mentioned come after, by name)."""
        items = [a for a in self.assignments if a.exhibit_id == eid]
        manual = {rel: i for i, rel in enumerate(self.order.get(eid, []))}
        return sorted(items, key=lambda a: (ROLE_ORDER[a.role], manual.get(a.doc.rel, 10 ** 9), a.doc.name))

    def roles(self, eid: str) -> set:
        return {a.role for a in self.assignments if a.exhibit_id == eid}


def _share(a: set, b: set) -> float:
    return len(a & b) / len(a) if a else 0.0


GENERIC = {"article", "articles", "letter", "letters", "certificate", "agreement", "contract",
           "passport", "recommendation", "diploma", "award", "copy", "page", "pages", "list",
           "document", "documents", "report", "statement", "evidence", "proof", "photo",
           "dated", "webpage", "website", "web", "publication", "official", "issued", "reused",
           "version", "english", "ukrainian", "signed", "editorial", "feature", "referenced",
           "information", "photographs", "screenshots", "confirming", "participation", "source"}


PHOTO_RE = re.compile(r"\b(photograph|photo|screenshot|picture)s?\b", re.I)
MULTI_RE = re.compile(r"\b(photograph|photo|screenshot|document|letter|page|record|certificate|publication)s\b", re.I)
LEFTOVER_RAW = 0.2       # least overlap with a title for a 'best remaining fit' placement
CLOSE = 0.1              # another file for the same line must score this close to the best one
FOLDER_BOOST = 0.15      # the client's folder points to this section of the list


def _sections(exlist: ExhibitList) -> list:
    """[(section id, section title, words of the section and of all its lines)] for the folder hints."""
    out = []
    for e in exlist.entries:
        if e.level == 1:
            words = set(tokens(e.title))
            for x in exlist.entries:
                if x.id.startswith(e.id + "."):
                    words |= tokens(x.title)
            out.append((e.id, e.title, words - GENERIC_FOLDER))
    return out


GENERIC_FOLDER = {"evidence", "additional", "professional", "level", "claimed", "stand", "alone", "criteria", "criterion"}


def _section_id(eid: str) -> str:
    return str(eid).split(".")[0]


def _stem(name: str) -> str:
    """A file name without extension and without 'translation' markers: the original and its translation meet."""
    n = name.rsplit(".", 1)[0].lower()
    n = re.sub(r"\b(translation|translated|transl|english|eng|en|перевод|анг|англ)\b", " ", n)
    return re.sub(r"[^a-zа-я0-9]+", "", n)


def _weights(entries) -> Dict[str, float]:
    """Words that occur in many Exhibit List lines (an event, a magazine) tell lines apart poorly."""
    df: Dict[str, int] = {}
    for e in entries:
        for w in tokens(e.title) - GENERIC:
            df[w] = df.get(w, 0) + 1
    n = max(len(entries), 1)
    return {w: math.log(1 + n / c) for w, c in df.items()}


def _date_check(entry: ExhibitEntry, doc: DocInfo) -> Optional[bool]:
    """True: the document carries the date the line names. False: it carries other dates only.
    None: the line names no date, or the document shows none."""
    want = find_dates(entry.title)
    if not want or not doc.dates:
        return None
    return bool(want & doc.dates) or any(w[0] in {d[0] for d in doc.dates} and w[1] == 0 for w in want)


def _score(entry: ExhibitEntry, doc: DocInfo, weights: Dict[str, float] = None) -> Tuple[float, float]:
    """Returns (score with kind bonus, raw weighted word overlap).

    Generic type words ("article", "letter", "dated") say little: the distinctive words
    (names, titles, places) decide, rarer words count more, and a date named in the line
    must agree with the dates in the document. If the title is only generic words
    (e.g. "Passport of the beneficiary") the document type decides.
    """
    t = tokens(entry.title)
    same_kind = doc.kind != "other" and doc.kind == detect_kind(entry.title)
    distinctive = t - GENERIC
    if not distinctive:
        raw = 0.85 if same_kind else _share(t, doc.tokens)
        return raw, raw
    w = weights or {}
    total = sum(w.get(x, 1.0) for x in distinctive)
    have, sounds = _doc_words(doc)
    found = sum(w.get(x, 1.0) for x in distinctive if x in have or (len(x) >= 5 and phon(x) in sounds))
    raw = found / total if total else 0.0
    if PHOTO_RE.search(entry.title) and len(doc.text) > 1500 and not doc.ocr:
        raw *= 0.4                    # a long text article is not a set of photographs
    dc = _date_check(entry, doc)
    if dc is False:
        raw *= 0.5                    # the document is dated differently from what the line says
    elif dc is True:
        raw = min(1.0, raw + 0.15)
    head = tokens(doc.text[:300] + " " + doc.name.rsplit(".", 1)[0])
    raw_head = _share(distinctive, head)          # the headline of the document names the same things
    score = raw + (KIND_BONUS if same_kind else 0.0) + 0.25 * raw_head
    return score, min(1.0, raw)


def _doc_words(doc: DocInfo):
    """The words of a document (with English words and Latin spellings found for its Russian words),
    and their sound keys, so that 'Rozenwald' meets 'Rozenvald'. Computed once per document."""
    c = getattr(doc, "_words", None)
    if c is None:
        have = doc.tokens | getattr(doc, "xtokens", set())
        c = (have, {phon(w) for w in have if len(w) >= 5})
        try:
            doc._words = c
        except Exception:
            pass
    return c


def _copy_like(name: str) -> bool:
    n = name.lower()
    return any(w in n for w in ("copy", "copy)", "(1)", "(2)", "- copy", "_copy", "дубль", "копия"))


PACKAGE_MIN_PAGES = 150
_USCIS_RE = re.compile(r"\bForm I-\d{3}\b|Citizenship and Immigration Services|Department of Homeland Security")
_TOC_RE = re.compile(r"(?i)\btable of contents\b|\bexhibit list\b|\bindex of exhibits\b|\blist of exhibits\b")
_DIVIDER_RE = re.compile(r"(?im)^\s*EXHIBIT\s+[A-Z0-9][\w.-]*\s*$")
_PACKAGE_NAME_RE = re.compile(r"(?i)petition|package|filing|filed|i-?140|i-?129|i-?485|(?<![a-z])rfe(?![a-z])|переподач|петици|пакет")


def prior_package(d: DocInfo) -> Optional[str]:
    """A whole petition package filed earlier (often by another firm): hundreds of pages with USCIS forms,
    a table of contents or exhibit dividers. Its text mentions every exhibit, so word matching would drop
    the entire package into one exhibit. Returns the reason, or None for an ordinary document."""
    if d.pages < PACKAGE_MIN_PAGES:
        return None
    signs = []
    if _USCIS_RE.search(d.text):
        signs.append("USCIS forms")
    if _TOC_RE.search(d.text):
        signs.append("a table of contents")
    if len(_DIVIDER_RE.findall(d.text)) >= 2:
        signs.append("exhibit dividers")
    if _PACKAGE_NAME_RE.search(d.name):
        signs.append("the file name")
    if not signs:
        return None
    return "looks like a previously filed petition package (%d pages; %s); add it by hand only if an exhibit " \
           "really is the whole earlier filing" % (d.pages, ", ".join(signs))


def match(exlist: ExhibitList, docs: List[DocInfo], extra_surnames=()) -> MatchResult:
    res = MatchResult()
    surnames = {s.lower() for s in extra_surnames}
    if exlist.surname:
        surnames.add(exlist.surname.lower())

    # 1. unreadable formats
    active: List[DocInfo] = []
    for d in docs:
        if d.error:
            res.excluded.append(Excluded(d, "UNSUPPORTED_FORMAT", d.error))
        else:
            active.append(d)

    # 2. duplicates (same text or same bytes): keep one, the one that does not look like a copy
    groups: Dict[str, List[DocInfo]] = {}
    for d in active:
        groups.setdefault(d.text_hash or d.file_hash, []).append(d)
    kept: List[DocInfo] = []
    for g in groups.values():
        g.sort(key=lambda d: (_copy_like(d.name), len(d.name), d.name))
        kept.append(g[0])
        for dup in g[1:]:
            res.excluded.append(Excluded(dup, "DUPLICATE_FILE", "identical to " + g[0].name))
    active = sorted(kept, key=lambda d: d.rel)

    # 3. documents of another person (ID documents with a different surname)
    people_ok: List[DocInfo] = []
    for d in active:
        if surnames and d.surname_field and d.surname_field.lower() not in surnames:
            res.excluded.append(Excluded(
                d, "FOREIGN_NAME",
                "ID document of %s, not a participant of this case" % d.surname_field))
        else:
            people_ok.append(d)
    active = []
    for d in people_ok:
        why = prior_package(d)
        if why:
            res.excluded.append(Excluded(d, "PRIOR_PACKAGE", why))
        else:
            active.append(d)

    leaves = exlist.leaves()
    weights = _weights(leaves)
    hints = folder_hints([d.rel for d in active], _sections(exlist))      # file -> section its folder points to

    def sc(e: ExhibitEntry, d: DocInfo):
        score, raw = _score(e, d, weights)
        if hints.get(d.rel) == _section_id(e.id) and raw > 0:
            # same folder, same section: weaker word evidence is enough, but never 'high' on that alone
            score, raw = min(score + FOLDER_BOOST, max(score, HIGH - 0.01)), min(1.0, raw + FOLDER_BOOST)
        return score, raw
    originals = [d for d in active if not d.is_translation and not d.is_certificate]
    assigned: Dict[str, Assignment] = {}      # doc.rel -> original assignment

    # 4. originals by content (Cyrillic documents are linked in step 5)
    for d in originals:
        if d.lang == "ru":
            continue                         # foreign-language files are linked in steps 5 and 5a
        all_ranked = sorted(((*sc(e, d), e) for e in leaves), key=lambda x: (-x[1], -x[0]))
        ranked = sorted((r for r in all_ranked if r[1] >= MIN_RAW and r[0] >= MEDIUM),
                        key=lambda x: -x[0])
        if not ranked:
            # not sure enough to place it, but worth a hint for the person checking
            if all_ranked and all_ranked[0][1] >= SUGGEST_RAW and \
                    (len(all_ranked) == 1 or all_ranked[0][1] - all_ranked[1][1] >= 0.1):
                top = all_ranked[0]
                res.unmatched.append(Unmatched(
                    d, "possibly Exhibit %s (%d%% of its words found); confirm manually"
                    % (top[2].id, round(top[1] * 100)), low_confidence=True))
                assigned[d.rel] = None
            continue
        best, raw, entry = ranked[0]
        if len(ranked) > 1 and best - ranked[1][0] < 0.1:
            res.unmatched.append(Unmatched(
                d, "fits both Exhibit %s and Exhibit %s equally; choose manually"
                % (entry.id, ranked[1][2].id), low_confidence=True))
            assigned[d.rel] = None
            continue
        a = Assignment(entry.id, d, "original", round(best, 2),
                       "high" if best >= HIGH else "medium",
                       "title words found in the document (%d%%), document type '%s'"
                       % (round(raw * 100), d.kind))
        res.assignments.append(a)
        assigned[d.rel] = a

    # 4b. one best file per line: a weaker file claiming the same line is left for a person
    by_entry: Dict[str, List[Assignment]] = {}
    for a in res.assignments:
        if a.role == "original":
            by_entry.setdefault(a.exhibit_id, []).append(a)
    titles = {e.id: e.title for e in leaves}
    for eid, items in by_entry.items():
        if len(items) < 2:
            continue
        top = max(a.score for a in items)
        multi = bool(MULTI_RE.search(titles.get(eid, "")))
        close = [a for a in items if a.score >= top - CLOSE]
        for a in items:
            weaker = a.score < top - CLOSE
            tie = (not multi) and len(close) > 1 and a in close
            if weaker or tie:
                res.assignments.remove(a)
                why = ("a better-fitting file exists for Exhibit %s" if weaker else
                       "several files fit Exhibit %s equally") % eid
                res.unmatched.append(Unmatched(a.doc, why + "; confirm manually", low_confidence=True))
                assigned[a.doc.rel] = None

    # 4c. what is left: a file and a line that choose each other, even on weak evidence
    for _round in range(5):                      # each round may free the next best pair
        placed_entries = {a.exhibit_id for a in res.assignments if a.role == "original"}
        left_docs = [d for d in originals if d.lang != "ru" and assigned.get(d.rel) is None]
        left_entries = [e for e in leaves if e.id not in placed_entries]
        if not (left_docs and left_entries):
            break
        grid = {(d.rel, e.id): sc(e, d) for d in left_docs for e in left_entries}
        best_for_doc = {d.rel: max(left_entries, key=lambda e: grid[(d.rel, e.id)][0]) for d in left_docs}
        best_for_entry = {e.id: max(left_docs, key=lambda d: grid[(d.rel, e.id)][0]) for e in left_entries}
        added = False
        for d in left_docs:
            e = best_for_doc[d.rel]
            score, raw = grid[(d.rel, e.id)]
            if best_for_entry[e.id] is d and raw >= LEFTOVER_RAW:
                a = Assignment(e.id, d, "original", round(min(score, 0.7), 2), "medium",
                               "best remaining fit (%d%% of title words); confirm" % round(raw * 100))
                res.assignments.append(a)
                assigned[d.rel] = a
                res.unmatched = [u for u in res.unmatched if u.doc is not d]
                added = True
        if not added:
            break

    # 5. foreign-language originals: join the exhibit of the document sharing names/dates with them
    for d in originals:
        if d.lang != "ru" or assigned.get(d.rel) is not None:
            continue
        best_a, best_v = None, 0.0
        for a in [x for x in res.assignments if x.role == "original" and x.doc.lang != "ru"]:
            shared = len(d.tokens & a.doc.tokens)
            v = _share(d.tokens, a.doc.tokens)
            if shared >= 3 and v > best_v:
                best_a, best_v = a, v
        if best_a and best_v >= 0.6:
            a = Assignment(best_a.exhibit_id, d, "original", round(best_v, 2), "medium",
                           "foreign-language original; shares names and dates with " + best_a.doc.name)
            res.assignments.append(a)
            assigned[d.rel] = a
            res.unmatched = [u for u in res.unmatched if u.doc is not d]

    # 5a. foreign-language originals still without a place: by the names and words they share with a
    # line (glossary + spelling of names), only into a line that has no file yet or that takes many files
    filled = {a.exhibit_id for a in res.assignments if a.role == "original"}
    for d in originals:
        if d.lang != "ru" or assigned.get(d.rel) is not None:
            continue
        ranked = sorted(((*sc(e, d), e) for e in leaves
                         if e.id not in filled or MULTI_RE.search(e.title)), key=lambda x: (-x[1], -x[0]))
        if not ranked or ranked[0][1] < MIN_RAW or ranked[0][0] < MEDIUM:
            continue
        if len(ranked) > 1 and ranked[0][0] - ranked[1][0] < CLOSE:
            continue
        score, raw, entry = ranked[0]
        a = Assignment(entry.id, d, "original", round(min(score, 0.7), 2), "medium",
                       "title words found in the document (%d%%), document type '%s'" % (round(raw * 100), d.kind))
        res.assignments.append(a)
        assigned[d.rel] = a
        filled.add(entry.id)
        res.unmatched = [u for u in res.unmatched if u.doc is not d]

    # 5b. English files from the client's folder of translations: when a placed foreign-language original
    # has the same name or the same names and dates, the file is that original's translation
    ru_placed = [a for a in res.assignments if a.role == "original" and a.doc.lang == "ru"]
    for d in originals:
        if not d.in_translation_folder or d.lang == "ru" or not ru_placed:
            continue
        best_a, best_v = None, 0.0
        for a in ru_placed:
            v = _share(d.tokens, a.doc.tokens)
            if _stem(a.doc.name) and _stem(a.doc.name) == _stem(d.name):
                v = max(v, 0.9)
            if v > best_v:
                best_a, best_v = a, v
        if best_a and best_v >= 0.6:
            res.assignments = [x for x in res.assignments if x.doc is not d]
            res.unmatched = [u for u in res.unmatched if u.doc is not d]
            res.assignments.append(Assignment(
                best_a.exhibit_id, d, "translation", round(best_v, 2),
                "high" if best_v >= HIGH else "medium", "translation of " + best_a.doc.name))
            assigned[d.rel] = res.assignments[-1]

    for d in originals:
        if d.rel not in assigned:
            res.unmatched.append(Unmatched(d, "no Exhibit List line fits this file"))

    # 6. translations: attach to the exhibit of the original they translate
    orig_assignments = [a for a in res.assignments if a.role == "original"]
    for d in [x for x in active if x.is_translation]:
        best_a, best_v = None, 0.0
        for a in orig_assignments:
            v = _share(d.tokens, a.doc.tokens)
            if _stem(a.doc.name) and _stem(a.doc.name) == _stem(d.name):
                v = max(v, 0.9)               # same file name apart from 'translation' markers
            if v > best_v:
                best_a, best_v = a, v
        if best_a and best_v >= 0.6:
            res.assignments.append(Assignment(
                best_a.exhibit_id, d, "translation", round(best_v, 2),
                "high" if best_v >= HIGH else "medium",
                "translation of " + best_a.doc.name))
        else:
            res.unmatched.append(Unmatched(d, "translation without a recognisable original"))

    # 7. translator's certificates: one certificate may cover many translations
    tr_by_ex: Dict[str, set] = {}
    for a in res.assignments:
        if a.role == "translation":
            tr_by_ex.setdefault(a.exhibit_id, set()).update(a.doc.tokens)
    for c in [x for x in active if x.is_certificate]:
        combined = "combined" in c.name.lower()
        covered = [eid for eid, toks in tr_by_ex.items() if combined or _share(toks, c.tokens) >= 0.5]
        if not covered:
            res.unmatched.append(Unmatched(c, "certificate is not linked to any translation"))
        for eid in covered:
            res.assignments.append(Assignment(
                eid, c, "certificate", 1.0, "high" if not combined else "medium",
                "combined certificate" if combined else "certificate mentions the translated document"))
    return res

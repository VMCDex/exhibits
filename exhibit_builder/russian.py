"""Help for Russian-language files and folders, with no outside service: spelling of names in Latin
letters, a small glossary of document words, and the meaning of a client's folder names."""
from __future__ import annotations

import re
from functools import lru_cache
from typing import Dict, Iterable, List, Optional, Set

_TR = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
               ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "i", "k", "l", "m", "n", "o", "p", "r", "s",
                "t", "u", "f", "kh", "ts", "ch", "sh", "shch", "", "y", "", "e", "yu", "ya"]))
CYR_WORD = re.compile(r"[А-Яа-яЁё]{3,}")

# word beginnings (Russian) -> English words that Exhibit List titles use
GLOSS: Dict[str, str] = {
    "письм": "letter", "рекомендательн": "recommendation letter", "рекомендац": "recommendation",
    "диплом": "diploma degree", "сертификат": "certificate", "свидетельств": "certificate",
    "договор": "agreement contract", "контракт": "contract agreement", "соглашени": "agreement",
    "стать": "article", "публикац": "publication article", "награ": "award", "премия": "award prize",
    "членств": "membership member", "жюри": "judge judging", "судь": "judge", "эксперт": "expert opinion",
    "мнени": "opinion", "зарплат": "salary compensation", "вознагражд": "compensation remuneration",
    "паспорт": "passport", "справк": "confirmation letter", "приказ": "order", "должност": "position role",
    "руковод": "leading role", "организац": "organization", "компани": "company", "проект": "project",
    "интервью": "interview", "пресс": "press media", "сми": "media", "журнал": "magazine journal",
    "конференц": "conference", "выступлен": "speech presentation", "патент": "patent", "грант": "grant",
    "стипенди": "scholarship", "университет": "university", "образован": "education degree",
    "резюме": "cv resume", "вклад": "contribution", "исследован": "research", "научн": "scholarly scientific",
    "академическ": "scholarly academic", "цитирован": "citation", "рецензи": "review peer", "отзыв": "review",
    "членск": "membership", "ассоциац": "association", "лидирующ": "leading", "роль": "role",
    "благодарност": "appreciation gratitude", "фото": "photo photograph", "скриншот": "screenshot",
    "выписк": "statement extract", "счет": "invoice account", "счёт": "invoice account",
    "налог": "tax", "доход": "income", "выручк": "revenue", "рейтинг": "ranking rating",
    "рекомендательное": "recommendation letter", "заключени": "opinion conclusion",
}

# folder names that hold work in progress: they say nothing about where a file belongs
WORK_FOLDER = re.compile(r"перевод|translat|signature|на подпись|rfe|photo|фото|final|черновик|draft|cv\b|архив|archive|старое|old\b", re.I)


@lru_cache(maxsize=20000)
def translit(word: str) -> str:
    return "".join(_TR.get(c, c) for c in word.lower())


@lru_cache(maxsize=50000)
def phon(word: str) -> str:
    """A rough sound key, so that 'Rozenwald' and 'Rozenvald', or 'Beliaeva' and 'Belyaeva', meet."""
    w = word.lower()
    for a, b in (("shch", "s"), ("sch", "s"), ("sh", "s"), ("zh", "z"), ("ch", "c"), ("kh", "h"), ("ph", "f"),
                 ("ts", "c"), ("ck", "k"), ("w", "v"), ("ya", "ia"), ("yu", "iu"), ("ye", "ie"), ("yo", "io"),
                 ("y", "i"), ("j", "i"), ("q", "k"), ("x", "ks")):
        w = w.replace(a, b)
    w = re.sub(r"c(?![eiy])", "k", w)
    w = re.sub(r"(.)\1+", r"\1", w)
    return w


def glossary_words(text: str) -> Set[str]:
    out: Set[str] = set()
    for m in CYR_WORD.finditer(text.lower()):
        w = m.group(0)
        for stem, en in GLOSS.items():
            if w.startswith(stem):
                out.update(en.split())
    return out


def extra_tokens(text: str, limit: int = 6000) -> Set[str]:
    """English words for the Russian words of a text (glossary) and the Latin spelling of its names."""
    text = text[:limit]
    out = glossary_words(text)
    for m in CYR_WORD.finditer(text):
        t = translit(m.group(0))
        if len(t) >= 4:
            out.add(t)
    return out


ROMAN = ["", "i", "ii", "iii", "iv", "v", "vi", "vii", "viii", "ix", "x", "xi", "xii", "xiii", "xiv"]


def section_of_folder(part: str, sections: List[tuple]) -> Optional[str]:
    """Which Exhibit List section a client's folder name points to.
    `sections` = [(section id, section title, set of words of the section and all its lines)].
    Returns None when the folder is a work folder or the answer is not clear."""
    name = part.strip()
    if not name or WORK_FOLDER.search(name):
        return None
    m = re.match(r"(\d{1,2})\s*[.)]", name)
    if m and 0 < int(m.group(1)) < len(ROMAN):
        roman = "(%s)" % ROMAN[int(m.group(1))]
        hit = [sid for sid, title, _ in sections if roman in title.lower()]
        if len(hit) == 1:
            return hit[0]
    words = glossary_words(name)
    if not words:
        return None
    scored = sorted(((len(words & vocab), sid) for sid, _, vocab in sections), reverse=True)
    if scored and scored[0][0] >= 1 and (len(scored) == 1 or scored[0][0] > scored[1][0]):
        return scored[0][1]
    return None


def folder_hints(rels: Iterable[str], sections: List[tuple]) -> Dict[str, str]:
    """file path -> section id, from the first folder on the way down that points to a section."""
    cache: Dict[str, Optional[str]] = {}
    out: Dict[str, str] = {}
    for rel in rels:
        for part in rel.split("/")[:-1]:
            if part not in cache:
                cache[part] = section_of_folder(part, sections)
            if cache[part]:
                out[rel] = cache[part]
                break
    return out

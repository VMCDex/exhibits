from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Set


@dataclass
class ExhibitEntry:
    """One line of the Exhibit List."""

    id: str                      # "1", "4.3", "RFE-12"
    title: str                   # cleaned title, without the "(with translation...)" part
    raw_title: str = ""
    level: int = 1               # 1 for "4", 2 for "4.3"
    needs_translation: bool = False
    needs_certificate: bool = False
    previously_submitted: Optional[str] = None   # "previously submitted as Exhibit N"
    is_heading: bool = False     # has sub-exhibits, holds no documents itself
    refers_to: Optional[str] = None   # "2.5": this line re-uses a document listed as Exhibit 2.5

    @property
    def label(self) -> str:
        if self.refers_to:
            return "Exhibit %s (cross-reference)" % self.refers_to
        return "Exhibit " + self.id


@dataclass
class ExhibitList:
    entries: List[ExhibitEntry] = field(default_factory=list)
    header: str = ""
    surname: str = ""
    given_name: str = ""
    case_type: str = ""
    warnings: List[str] = field(default_factory=list)   # problems found in the list itself

    def leaves(self) -> List[ExhibitEntry]:
        return [e for e in self.entries if not e.is_heading and not e.refers_to]


@dataclass
class DocInfo:
    """One file found in the client folder."""

    path: Path
    rel: str
    name: str
    pages: int = 0
    file_hash: str = ""
    text_hash: str = ""
    text: str = ""
    tokens: Set[str] = field(default_factory=set)
    lang: str = "en"             # "en" or "ru" (any Cyrillic-dominant text)
    kind: str = "other"          # passport / letter / contract / article / certificate / other
    is_translation: bool = False
    is_certificate: bool = False  # translator's certificate
    has_text: bool = True
    surname_field: str = ""      # value of "Surname:" on ID documents
    error: str = ""              # unsupported / unreadable
    converted_from: str = ""     # "Word" when this PDF was made from a .docx
    dates: Set[tuple] = field(default_factory=set)   # (year, month) pairs found in the text and file name
    ocr: bool = False            # text was recognized from a scan or photo
    xtokens: Set[str] = field(default_factory=set)   # English words and Latin spellings found for Russian words
    in_translation_folder: bool = False   # lies in the client's folder of finished translations

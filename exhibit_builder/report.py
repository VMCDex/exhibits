"""The QC report: a PDF for the lawyer (Russian and English), plus matches.json for programs.

Messages of the checks are written in English by the matcher and by qc.py; for the Russian report they are
translated here by the same patterns that the web page uses."""
from __future__ import annotations

import json
import os
import re
import tempfile
from collections import Counter
from html import escape
from pathlib import Path
from typing import List

import fitz

from .matcher import MatchResult
from .models import ExhibitList
from .qc import Finding, has_critical, unconfirmed

CONF_RU = {"high": "высокая", "medium": "средняя", "low": "низкая"}
KIND_RU = {"passport": "паспорт", "letter": "письмо", "contract": "договор", "article": "статья",
           "certificate": "сертификат/диплом", "other": "прочее"}
CODE_RU = {"MISSING_DOCUMENT": "нет документа", "TRANSLATION_MISSING": "нет перевода",
           "CERTIFICATE_MISSING": "нет сертификата переводчика", "LOW_CONFIDENCE": "нужно подтвердить",
           "UNMATCHED_FILE": "файл не размещён", "DUPLICATE_FILE": "дубликаты файлов",
           "FOREIGN_NAME": "документ другого человека", "UNSUPPORTED_FORMAT": "формат не поддерживается",
           "MANUAL_EXCLUDED": "убрано вручную", "PRIOR_PACKAGE": "прошлый поданный пакет", "NEEDS_OCR": "не распознан скан",
           "OCR_USED": "текст распознан автоматически", "CONVERTED": "файл преобразован",
           "PREVIOUSLY_SUBMITTED": "подавался ранее", "DUPLICATE_EXHIBIT_ID": "повтор номера в списке",
           "LIST_NUMBERING": "нумерация списка", "AI_STEP": "шаг с ИИ"}
SEV = {"ru": {"critical": "критично", "warning": "внимание", "info": "к сведению"},
       "en": {"critical": "critical", "warning": "warning", "info": "info"}}
ROLE = {"ru": {"original": "оригинал", "translation": "перевод", "certificate": "сертификат переводчика",
               "document": "документ"},
        "en": {}}

# English message pattern -> Russian text (same wording as the page)
_RU = [
    (r"^Exhibit number (.+) appears (\d+) times in the Exhibit List$", lambda m: "Номер %s встречается в списке %s раз(а)" % m.groups()),
    (r"^(Exhibit \S+): previously submitted as Exhibit (\S+); document not needed$", lambda m: "%s: подавался ранее как Exhibit %s; документ не нужен" % m.groups()),
    (r"^(Exhibit \S+) \((.*)\): no document found in the client folder$", lambda m: "%s (%s): в папке клиента документ не найден" % m.groups()),
    (r"^(Exhibit \S+): (.*) matched with (\w+) confidence \((.*)\)\. Confirm manually\.$",
     lambda m: "%s: «%s» подобран, уверенность: %s (%s). Подтвердите вручную." % (m[1], m[2], CONF_RU.get(m[3], m[3]), ru(m[4]))),
    (r"^(Exhibit \S+): (foreign-language document|document) has no English translation$",
     lambda m: "%s: %s нет английского перевода" % (m[1], "у документа" if m[2] == "document" else "у документа на иностранном языке")),
    (r"^(Exhibit \S+): no translator's certificate$", lambda m: "%s: нет сертификата переводчика" % m[1]),
    (r"^foreign-language document has no English translation$", lambda m: "у документа на иностранном языке нет английского перевода"),
    (r"^document has no English translation$", lambda m: "у документа нет английского перевода"),
    (r"^no translator's certificate$", lambda m: "нет сертификата переводчика"),
    (r"^(.*) is a duplicate \(identical to (.*)\); excluded from the package$", lambda m: "%s — дубликат (идентичен «%s»); в пакет не войдёт" % m.groups()),
    (r"^(.*) was excluded: ID document of (.*), not a participant of this case$", lambda m: "%s исключён: документ другого человека (%s), не участника этого дела" % m.groups()),
    (r"^(.*) cannot be processed: (.*)$", lambda m: "%s нельзя обработать: %s" % (m[1], ru(m[2]))),
    (r"^(.*) was left out of the package: excluded by a person$", lambda m: "%s убран из пакета вручную" % m[1]),
    (r"^(.*) has no text layer \(scan/photo\) and could not be recognized; place it by hand$", lambda m: "%s: нет текстового слоя (скан/фото), распознать не удалось; разместите вручную" % m[1]),
    (r"^(.*): text recognized automatically from a scan/photo; names and dates may contain errors$", lambda m: "%s: текст распознан автоматически со скана/фото; в именах и датах возможны ошибки" % m[1]),
    (r"^(.*): converted from (\w+); check that the layout looks right$",
     lambda m: "%s: преобразован из %s; проверьте, что вид документа верный" % (m[1], {"Photo": "фото"}.get(m[2], m[2]))),
    (r"^title words found in the document \((\d+)%\), document type '(\w+)'$", lambda m: "слова из названия найдены в документе (%s%%), тип документа: %s" % (m[1], KIND_RU.get(m[2], m[2]))),
    (r"^best remaining fit \((\d+)% of title words\); confirm$", lambda m: "лучшее из оставшихся совпадений (%s%% слов названия); подтвердите" % m[1]),
    (r"^foreign-language original; shares names and dates with (.*)$", lambda m: "оригинал на иностранном языке; общие имена и даты с «%s»" % m[1]),
    (r"^translation of (.*)$", lambda m: "перевод документа «%s»" % m[1]),
    (r"^certificate mentions the translated document$", lambda m: "сертификат ссылается на переведённый документ"),
    (r"^combined certificate$", lambda m: "общий сертификат на несколько переводов"),
    (r"^placed by a person$", lambda m: "размещено человеком"),
    (r"^(.*) \(confirmed by a person\)$", lambda m: "%s (подтверждено человеком)" % ru(m[1])),
    (r"^possibly Exhibit (\S+) \((\d+)% of its words found\); confirm manually$", lambda m: "возможно, Exhibit %s (найдено %s%% слов); подтвердите вручную" % m.groups()),
    (r"^fits both Exhibit (\S+) and Exhibit (\S+) equally; choose manually$", lambda m: "одинаково подходит и в Exhibit %s, и в Exhibit %s; выберите вручную" % m.groups()),
    (r"^a better-fitting file exists for Exhibit (\S+); confirm manually$", lambda m: "для Exhibit %s есть файл, который подходит лучше; подтвердите вручную" % m[1]),
    (r"^several files fit Exhibit (\S+) equally; confirm manually$", lambda m: "несколько файлов одинаково подходят в Exhibit %s; подтвердите вручную" % m[1]),
    (r"^no Exhibit List line fits this file$", lambda m: "ни одна строка списка не подходит к этому файлу"),
    (r"^translation without a recognisable original$", lambda m: "перевод, для которого не найден оригинал"),
    (r"^certificate is not linked to any translation$", lambda m: "сертификат не привязан ни к одному переводу"),
    (r"^excluded by a person$", lambda m: "убран из пакета человеком"),
    (r"^(.*) was not placed: (looks like a previously filed petition package.*)$", lambda m: "%s не размещён: %s" % (m[1], ru(m[2]))),
    (r"^looks like a previously filed petition package \((\d+) pages; (.*)\); add it by hand only if an exhibit really is the whole earlier filing$",
     lambda m: "похоже на ранее поданный пакет петиции (%s стр.; признаки: %s); добавляйте вручную, только если exhibit — это вся прошлая подача" % (m[1], m[2].replace("USCIS forms", "формы USCIS").replace("a table of contents", "оглавление").replace("exhibit dividers", "разделители exhibit").replace("the file name", "имя файла"))),
    (r"^identical to (.*)$", lambda m: "идентичен «%s»" % m[1]),
    (r"^ID document of (.*), not a participant of this case$", lambda m: "документ другого человека (%s), не участника этого дела" % m[1]),
    (r"^manual placement refers to an unknown exhibit$", lambda m: "ручное размещение указывает на несуществующий exhibit"),
    (r"^PDF is password-protected$", lambda m: "PDF защищён паролем"),
    (r"^format (\S+) is not supported yet; convert to PDF$", lambda m: "формат %s пока не поддерживается; сохраните как PDF" % m[1]),
    (r"^cannot read file: (.*)$", lambda m: "файл не читается: %s" % m[1]),
    (r"^cannot convert (.*)$", lambda m: "не удалось преобразовать %s" % m[1]),
]
_RU = [(re.compile(rx), fn) for rx, fn in _RU]


def ru(msg: str) -> str:
    """Russian text of a check message; text with no known pattern is kept as it is."""
    for rx, fn in _RU:
        m = rx.match(msg or "")
        if m:
            return fn(m)
    return msg


_NOTE_RU = [
    (re.compile(r"^(.*): page\(s\) (.*) turned upright$"), lambda m: "%s: страницы %s повёрнуты как надо" % m.groups()),
    (re.compile(r"^(.*): (\d+) empty page\(s\) removed \(page (.*) of the original\)$"),
     lambda m: "%s: убрано пустых страниц: %s (страницы %s оригинала)" % m.groups()),
]


def _note(n: str, lang: str) -> str:
    if lang == "ru":
        for rx, fn in _NOTE_RU:
            m = rx.match(n)
            if m:
                return fn(m)
    return n


FONT_DIR = "/System/Library/Fonts/Supplemental"
FONTS = [("Arial.ttf", "Arial Bold.ttf"), ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                                           "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")]

T = {"ru": {"title": "Отчёт проверки пакета", "case": "Дело", "result": "Итог", "pages": "Страниц в пакете",
            "draft_crit": "ЧЕРНОВИК: сначала нужно исправить критичные проблемы",
            "draft_open": "ЧЕРНОВИК: файлов, размещённых с средней или низкой уверенностью и ждущих подтверждения человеком: %d",
            "final": "Итоговый пакет собран", "draft_unapproved": "ЧЕРНОВИК: раскладку ещё не утвердил адвокат", "findings": "Замечания", "none": "Замечаний нет.",
            "level": "Важность", "kind": "Тип", "exhibit": "Exhibit", "msg": "Что не так",
            "changes": "Что изменено в документах при сборке", "ocr": "Текст со сканов и фото распознан и добавлен невидимым слоем на страниц: %d. По пакету работает поиск.",
            "contents": "Что в пакете", "page": "стр.", "left_out": "Файлы, не вошедшие в пакет", "unmatched": "не размещён",
            "info_only": "Сведения без действий (по файлам)", "parts": "Пакет разбит на части (номера страниц сквозные по всему пакету)", "part_line": "Часть %d: страницы %d–%d, %.1f МБ",
            "checklist": "QC-чеклист", "check": "Проверка", "yes": "да", "no": "НЕТ",
            "c_present": "Все exhibit'ы из списка присутствуют и идут по порядку",
            "c_numbers": "Номера в оглавлении, разделителях и штампах совпадают",
            "c_translations": "У каждого иностранного документа есть перевод и сертификат переводчика",
            "c_pages": "Нет нечитаемых страниц (перевёрнутые повёрнуты, пустые убраны автоматически)",
            "c_foreign": "В пакете нет документов с чужим именем и дублей (убраны автоматически)",
            "c_size": "Размер частей в пределах лимита", "c_approved": "Раскладку утвердил адвокат",
            "nocase": "(в списке exhibit'ов нет заголовка)", "conf": "уверенность"},
     "en": {"title": "Package QC report", "case": "Case", "result": "Result", "pages": "Pages in the package",
            "draft_crit": "DRAFT only: critical problems must be fixed before the final package",
            "draft_open": "DRAFT only: %d file(s) placed with medium or low confidence must be confirmed by a person",
            "final": "Final package built", "draft_unapproved": "DRAFT only: the arrangement has not been approved by a lawyer yet", "findings": "Findings", "none": "No problems found.",
            "level": "Level", "kind": "Type", "exhibit": "Exhibit", "msg": "Message",
            "changes": "Changes made to documents while assembling", "ocr": "Text was recognised and added invisibly to %d scanned or photographed page(s); the PDF can be searched.",
            "contents": "Package contents", "page": "page", "left_out": "Files not in the package", "unmatched": "not matched",
            "info_only": "Information only (files)", "parts": "The package is split into parts (page numbers run through the whole package)", "part_line": "Part %d: pages %d-%d, %.1f MB",
            "checklist": "QC checklist", "check": "Check", "yes": "yes", "no": "NO",
            "c_present": "Every exhibit of the list is present and in order",
            "c_numbers": "Numbers in the contents, dividers and stamps agree",
            "c_translations": "Every foreign-language document has a translation and a translator's certificate",
            "c_pages": "No unreadable pages (sideways pages turned, empty ones removed automatically)",
            "c_foreign": "No other person's documents and no duplicates in the package (removed automatically)",
            "c_size": "Size of the parts is within the limit", "c_approved": "The arrangement is approved by a lawyer",
            "nocase": "(no header in Exhibit List)", "conf": "confidence"}}

CSS = """
body { font-size: 9.5pt; color: #1b2430; }
h1 { font-size: 19pt; margin: 0 0 6pt 0; color: #14304f; }
h2 { font-size: 13pt; margin: 14pt 0 4pt 0; color: #14304f; border-bottom: 1pt solid #c8d1dc; }
p { margin: 2pt 0; }
table { width: 100%; border-collapse: collapse; margin-top: 3pt; }
th { text-align: left; background: #e8eef5; padding: 3pt; font-weight: bold; }
td { padding: 3pt; border-bottom: 0.5pt solid #d9e0e8; vertical-align: top; }
.crit { color: #b3261e; font-weight: bold; }
.warn { color: #9a6700; font-weight: bold; }
.info { color: #3b6ea8; }
.draft { color: #b3261e; font-weight: bold; }
.ok { color: #1d6b3a; font-weight: bold; }
.muted { color: #5b6773; }
.ex { margin-top: 5pt; font-weight: bold; }
li { margin: 1pt 0; }
"""


def _fonts_dir(work: Path):
    """Copies the fonts into `work` under fixed names; returns True when a font with Cyrillic was found."""
    for reg, bold in FONTS:
        reg = reg if os.path.isabs(reg) else os.path.join(FONT_DIR, reg)
        bold = bold if os.path.isabs(bold) else os.path.join(FONT_DIR, bold)
        if os.path.exists(reg):
            import shutil
            shutil.copy(reg, work / "f-regular.ttf")
            shutil.copy(bold if os.path.exists(bold) else reg, work / "f-bold.ttf")
            return True
    return False


def checklist(findings, res, build, approved: bool, max_bytes: int) -> list:
    """The QC checklist of the ТЗ (3.6): [(state, key, detail)], state True / False / None (not applicable)."""
    codes = Counter(f.code for f in findings)
    fixed = len(getattr(build, "notes", []))
    errs = getattr(build, "numbering_errors", [])
    parts = getattr(build, "parts", [])
    out = [
        (not codes["MISSING_DOCUMENT"] and not codes["DUPLICATE_EXHIBIT_ID"], "c_present",
         "%d" % codes["MISSING_DOCUMENT"] if codes["MISSING_DOCUMENT"] else ""),
        (not errs, "c_numbers", "; ".join(errs[:3])),
        (not codes["TRANSLATION_MISSING"] and not codes["CERTIFICATE_MISSING"], "c_translations",
         "%d" % (codes["TRANSLATION_MISSING"] + codes["CERTIFICATE_MISSING"])
         if codes["TRANSLATION_MISSING"] + codes["CERTIFICATE_MISSING"] else ""),
        (not codes["NEEDS_OCR"] and not codes["UNSUPPORTED_FORMAT"], "c_pages",
         ("%d" % fixed) if fixed else ""),
        (True, "c_foreign", "%d" % (codes["FOREIGN_NAME"] + codes["DUPLICATE_FILE"])),
    ]
    if max_bytes:
        over = getattr(build, "oversized", [])
        out.append((not over, "c_size", ", ".join(over[:5]) if over else "%d" % len(parts)))
    else:
        out.append((None, "c_size", ""))
    out.append((bool(approved), "c_approved", ""))
    return out


def esc(text) -> str:
    """HTML-safe text in which a long path may wrap after / _ . - (otherwise it is cut at the page edge)."""
    return re.sub(r"([/_.\-])(?=\w)", "\\1\u200b", escape(str(text)))


def _html(lang, exlist, res, findings, build, approved: bool = True, max_bytes: int = 0) -> str:
    t = T[lang]
    tx = ru if lang == "ru" else (lambda s: s)
    h = ["<h1>%s</h1>" % t["title"]]
    h.append("<p><b>%s:</b> %s</p>" % (t["case"], esc(exlist.header or t["nocase"])))
    crit, open_n = has_critical(findings), unconfirmed(res)
    if crit:
        h.append('<p><b>%s:</b> <span class="draft">%s</span></p>' % (t["result"], t["draft_crit"]))
    elif open_n:
        h.append('<p><b>%s:</b> <span class="draft">%s</span></p>' % (t["result"], t["draft_open"] % open_n))
    elif not approved:
        h.append('<p><b>%s:</b> <span class="draft">%s</span></p>' % (t["result"], t["draft_unapproved"]))
    else:
        h.append('<p><b>%s:</b> <span class="ok">%s</span></p>' % (t["result"], t["final"]))
    h.append("<p><b>%s:</b> %d</p>" % (t["pages"], build.total_pages))
    parts = getattr(build, "parts", [])
    if len(parts) > 1:
        h.append("<p><b>%s:</b></p><ul>" % t["parts"])
        for i, p in enumerate(parts, 1):
            h.append("<li>%s</li>" % (t["part_line"] % (i, p["first_page"], p["last_page"], p["size"] / 1048576)))
        h.append("</ul>")
    h.append("<h2>%s</h2><table><tr><th style=\"width:8%%\"></th><th>%s</th></tr>" % (t["checklist"], t["check"]))
    for ok, key, detail in checklist(findings, res, build, approved, max_bytes):
        mark = (t["yes"], "ok") if ok else ((t["no"], "crit") if ok is False else ("—", "muted"))
        h.append('<tr><td class="%s">%s</td><td>%s%s</td></tr>' % (
            mark[1], mark[0], escape(t[key]), (" <span class=\"muted\">(%s)</span>" % esc(detail)) if detail else ""))
    h.append("</table>")

    h.append("<h2>%s</h2>" % t["findings"])
    shown = [f for f in findings if f.severity != "info"]
    infos = [f for f in findings if f.severity == "info"]
    if shown:
        cls = {"critical": "crit", "warning": "warn", "info": "info"}
        h.append('<table><tr><th style="width:11%%">%s</th><th style="width:26%%">%s</th><th style="width:9%%">%s</th><th>%s</th></tr>'
                 % (t["level"], t["kind"], t["exhibit"], t["msg"]))
        for f in shown:
            code = CODE_RU.get(f.code, f.code.replace("_", " ").lower()) if lang == "ru" else f.code.replace("_", " ").lower()
            h.append('<tr><td class="%s">%s</td><td>%s</td><td>%s</td><td>%s</td></tr>'
                     % (cls.get(f.severity, "info"), SEV[lang].get(f.severity, f.severity), esc(code),
                        esc(f.exhibit_id or ""),
                        esc(re.sub(r"^Exhibit \S+: ", "", tx(f.message)) if f.exhibit_id else tx(f.message))))
        h.append("</table>")
    else:
        h.append("<p>%s</p>" % t["none"])
    if infos:
        from collections import Counter
        h.append("<p class=\"muted\">%s: %s</p>" % (t["info_only"], "; ".join(
            "%s — %d" % (CODE_RU.get(c, c.replace("_", " ").lower()) if lang == "ru" else c.replace("_", " ").lower(), n)
            for c, n in Counter(f.code for f in infos).items())))

    notes = getattr(build, "notes", [])
    if notes:
        h.append("<h2>%s</h2><ul>" % t["changes"])
        h += ["<li>%s</li>" % esc(_note(n, lang)) for n in notes]
        h.append("</ul>")
    if getattr(build, "searchable_pages", 0):
        h.append("<p>%s</p>" % (t["ocr"] % build.searchable_pages))

    h.append("<h2>%s</h2>" % t["contents"])
    start = dict(build.starts)
    for e in exlist.entries:
        h.append('<p class="ex">%s <span class="muted">(%s %s)</span> %s</p>'
                 % (esc(e.label), t["page"], start.get(e.id, "?"), esc(e.title)))
        items = res.for_exhibit(e.id)
        if items:
            h.append("<ul>")
            for a in items:
                role = ROLE[lang].get(a.role, a.role)
                h.append('<li>%s: %s <span class="muted">(%s: %s, %.2f) %s</span></li>'
                         % (esc(role), esc(a.doc.rel), t["conf"], CONF_RU.get(a.confidence, a.confidence) if lang == "ru" else a.confidence,
                            a.score, esc(tx(a.reason))))
            h.append("</ul>")
    if res.excluded or res.unmatched:
        h.append("<h2>%s</h2><ul>" % t["left_out"])
        for x in res.excluded:
            h.append("<li>%s: %s <span class=\"muted\">(%s)</span></li>"
                     % (esc(x.doc.rel), esc(CODE_RU.get(x.code, x.code) if lang == "ru" else x.code), esc(tx(x.reason))))
        for u in res.unmatched:
            h.append("<li>%s: %s <span class=\"muted\">(%s)</span></li>" % (esc(u.doc.rel), t["unmatched"], esc(tx(u.reason))))
        h.append("</ul>")
    return "\n".join(h)


def _pdf(path: Path, html: str) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        css = CSS
        if _fonts_dir(work):
            css = ("@font-face { font-family: rf; src: url(f-regular.ttf); } "
                   "@font-face { font-family: rf; font-weight: bold; src: url(f-bold.ttf); } "
                   "* { font-family: rf; } ") + CSS
        story = fitz.Story(html=html, user_css=css, archive=fitz.Archive(str(work)))
        writer = fitz.DocumentWriter(str(path))
        page = fitz.paper_rect("letter")
        where = page + (48, 48, -48, -48)
        more = True
        while more:
            dev = writer.begin_page(page)
            more, _ = story.place(where)
            story.draw(dev)
            writer.end_page()
        writer.close()


def write_report(out_dir: Path, exlist: ExhibitList, res: MatchResult,
                 findings: List[Finding], build, approved: bool = True, max_bytes: int = 0) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    for lang in ("ru", "en"):
        _pdf(out_dir / ("QC_Report_%s.pdf" % lang), _html(lang, exlist, res, findings, build, approved, max_bytes))

    data = {
        "draft": build.draft,
        "pages": build.total_pages,
        "findings": [f.__dict__ for f in findings],
        "assignments": [{"exhibit": a.exhibit_id, "file": a.doc.rel, "role": a.role,
                         "confidence": a.confidence, "score": a.score, "reason": a.reason}
                        for a in res.assignments],
    }
    (out_dir / "matches.json").write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

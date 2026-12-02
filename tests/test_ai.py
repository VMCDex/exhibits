import json
from types import SimpleNamespace

import fitz

from exhibit_builder import ai_matcher
from exhibit_builder.cli import run


class FakeClient:
    """Stands in for anthropic.Anthropic(): no network, no key, no cost."""

    def __init__(self, placements=None, stop_reason="end_turn", text=None):
        self.calls = []
        self._text = text if text is not None else json.dumps({"placements": placements or []})
        self._stop = stop_reason
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.calls.append(kw)
        return SimpleNamespace(stop_reason=self._stop,
                               content=[SimpleNamespace(type="text", text=self._text)])


def _pdf(path, text):
    d = fitz.open()
    d.new_page().insert_text((72, 72), text)
    d.save(str(path))


def _case(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    _pdf(docs / "a1.pdf", "PASSPORT Surname: IVANOVA Given names: ANNA")
    _pdf(docs / "mystery.pdf", "GALA 2025 ceremony schedule and seating plan")
    _pdf(docs / "petrov.pdf", "PASSPORT Surname: PETROV Given names: SERGEI")     # foreign, must not be sent
    lst = tmp_path / "list.txt"
    lst.write_text("EXHIBIT LIST — Ivanova, Anna — O-1B\n\nExhibit 1 Passport of the beneficiary\n"
                   "Exhibit 2 Evening of recognition program booklet\n", encoding="utf-8")
    return docs, lst


def test_ai_off_by_default(tmp_path):
    docs, lst = _case(tmp_path)
    client = FakeClient()
    ex, res, findings, info = run(docs, lst, tmp_path / "out", ai_client=client)
    assert client.calls == []
    assert [u.doc.name for u in res.unmatched] == ["mystery.pdf"]


def test_ai_placement_is_applied_but_never_high_confidence(tmp_path):
    docs, lst = _case(tmp_path)
    client = FakeClient([{"file": "mystery.pdf", "exhibit_id": "2", "role": "original",
                          "confidence": "high", "reason": "programme of the awards evening"}])
    ex, res, findings, info = run(docs, lst, tmp_path / "out", ai=True, ai_client=client)
    a = [x for x in res.assignments if x.doc.name == "mystery.pdf"][0]
    assert a.exhibit_id == "2" and a.confidence == "medium" and a.reason.startswith("AI:")
    assert any(f.code == "LOW_CONFIDENCE" and "mystery.pdf" in f.file for f in findings)   # person must confirm
    assert not res.unmatched


def test_only_unplaced_files_are_sent_and_only_an_excerpt(tmp_path):
    docs, lst = _case(tmp_path)
    client = FakeClient()
    run(docs, lst, tmp_path / "out", ai=True, ai_client=client)
    sent = client.calls[0]["messages"][0]["content"]
    payload = json.loads(sent)
    assert [f["file"] for f in payload["files"]] == ["mystery.pdf"]
    assert "PETROV" not in sent and "IVANOVA" not in sent          # excluded / already placed files stay local
    assert len(payload["exhibit_list"]) == 2


def test_invented_ids_guesses_and_unknown_files_are_rejected(tmp_path):
    docs, lst = _case(tmp_path)
    for bad in (
        {"file": "mystery.pdf", "exhibit_id": "99", "role": "original", "confidence": "high", "reason": "x"},
        {"file": "mystery.pdf", "exhibit_id": "2", "role": "original", "confidence": "low", "reason": "x"},
        {"file": "mystery.pdf", "exhibit_id": None, "role": "original", "confidence": "high", "reason": "x"},
        {"file": "other.pdf", "exhibit_id": "2", "role": "original", "confidence": "high", "reason": "x"},
    ):
        ex, res, findings, info = run(docs, lst, tmp_path / "out", ai=True, ai_client=FakeClient([bad]))
        assert [u.doc.name for u in res.unmatched] == ["mystery.pdf"], bad


def test_refusal_and_garbage_answers_change_nothing(tmp_path):
    docs, lst = _case(tmp_path)
    for client in (FakeClient(stop_reason="refusal"), FakeClient(text="not json")):
        ex, res, findings, info = run(docs, lst, tmp_path / "out", ai=True, ai_client=client)
        assert [u.doc.name for u in res.unmatched] == ["mystery.pdf"]


def test_missing_api_key_is_reported_not_fatal(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    docs, lst = _case(tmp_path)
    ex, res, findings, info = run(docs, lst, tmp_path / "out", ai=True)
    assert any(f.code == "AI_STEP" and "ANTHROPIC_API_KEY" in f.message for f in findings)
    assert info.path.endswith(".pdf")

"""The offline review must catch missing scripted questions before serving the UI."""
from pathlib import Path
from runpy import run_path

import pytest


def test_preview_questions_match_product_cards(monkeypatch):
    skill = Path(__file__).resolve().parents[1] / ".agents/skills/house-review"
    preview = run_path(str(skill / "scripts/preview.py"))
    cards = (skill / "references/reviewers.md").read_text(encoding="utf-8")
    check = preview["check_questions"]
    check(cards + "\n## H4 Interview\n問「只給面試官」")
    for role in ("P2", "P4"):
        with pytest.raises(ValueError, match=role):
            check(cards.replace(f"## {role} ", "## Missing "))
    question = "房價真的漲，還是新建案占比改變？"
    with pytest.raises(ValueError, match=question):
        check(cards.replace(f"問「{question}」", ""))
    monkeypatch.delitem(preview["QUESTIONS"], question)
    with pytest.raises(ValueError, match=f"P3.*{question}"):
        check(cards)

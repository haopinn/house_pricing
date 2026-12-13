"""Checks that the product cards' scripted questions match the demo, then serves the demo.
Runs inside a clean git archive with PYTHONPATH=.:tests.
"""
import re
from pathlib import Path

from scripts.demo import QUESTIONS, main


def check_questions(cards):
    errors = []
    required = set()
    sections = re.split(r"^## ", cards, flags=re.MULTILINE)[1:]
    for role in ("P1", "P2", "P3", "P4"):
        matches = [section for section in sections if section.startswith(role + " ")]
        if len(matches) != 1:
            errors.append(f"{role} 角色卡缺少或重複")
            continue
        questions = set(re.findall(r"問「([^」\n]+)」", matches[0]))
        if not questions:
            errors.append(f"{role} 未指定試用問題")
        required.update(questions)
        errors.extend(f"{role} 缺少解析：{q}" for q in sorted(questions - QUESTIONS.keys()))
    errors.extend(f"產品角色卡缺少問題：{q}" for q in sorted(QUESTIONS.keys() - required))
    if errors:
        raise ValueError("\n".join(errors))


if __name__ == "__main__":
    cards = Path(__file__).resolve().parents[1] / "references" / "reviewers.md"
    check_questions(cards.read_text(encoding="utf-8"))
    main()

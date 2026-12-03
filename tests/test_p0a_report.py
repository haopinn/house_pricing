from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape


TEMPLATE_DIR = Path(__file__).resolve().parents[1] / "app" / "templates"
environment = Environment(
    loader=FileSystemLoader(TEMPLATE_DIR),
    autoescape=select_autoescape(("html",)),
)


def render_report():
    return environment.get_template("p0a_report.html").render(
        report={
            "scope": "合成範圍",
            "release": "2025Q1（r4）",
            "snapshot": "synthetic-fingerprint",
            "coverage": "1 / 3（33.33%）",
            "unit": "元/m²",
            "quarters": [
                {"quarter": 1, "n": 0, "median": "無資料"},
                {"quarter": 4, "n": 1, "median": "100.5"},
            ],
            "warnings": ["合成警示"],
        }
    )


def test_report_renders_coverage_quarters_and_unit():
    html = render_report()

    assert "1 / 3（33.33%）" in html
    assert "Q1" in html and "無資料" in html
    assert "Q4" in html and "100.5" in html
    assert "元/m²" in html
    assert "有效單價成交的門牌定位覆蓋率" in html
    assert '<table>' in html and '<thead>' in html and '<tbody>' in html
    assert 'scope="col"' in html and 'scope="row"' in html


def test_report_escapes_values_and_has_no_executable_or_external_resources():
    html = environment.get_template("p0a_report.html").render(
        report={
            "scope": "<img src=x onerror=alert(1)>",
            "release": "r4",
            "snapshot": "snapshot",
            "coverage": "無資料",
            "unit": "元/m²",
            "quarters": [],
            "warnings": ["<script>alert(1)</script>"],
        }
    )

    assert "&lt;img src=x onerror=alert(1)&gt;" in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "<script" not in html
    assert "<link" not in html
    assert "http://" not in html and "https://" not in html

"""The public demo must keep serving the numbers its own self-check expects."""
import app.p0b as p0b
from scripts.demo import build, check


def test_demo_serves_its_documented_numbers(tmp_path, monkeypatch):
    monkeypatch.setattr(p0b, "taipei_today", p0b.taipei_today)  # build() overwrites this global; restore it after the test
    check(build(tmp_path))

import unicodedata
import unittest

from hypothesis import example, given, settings, strategies as st

from scripts.geocode_moa_locations import classify
from scripts.geocode_moa_parcels import parcel_id
from scripts.geocode_tgos import normalize_address


ADDRESS = st.from_regex(
    r"(臺北市|台北市|新北市)(大安區|板橋區)?[一-龥]{1,4}(路|街)([一二三]段)?[0-9]{1,3}號([0-9]{1,2}樓)?",
    fullmatch=True,
)
PARCEL = st.from_regex(
    r"(臺北市|台北市)?(大安區)?[一-龥]{1,4}段([一二]小段)?[0-9]{1,4}(-[0-9]{1,3})?(地號|號)?",
    fullmatch=True,
)
AREA = st.sampled_from(["臺北市", "台北市", "新北市", "澎湖縣"])
DISTRICT = st.sampled_from(["大安區", "板橋區", "馬公市", ""])


def swap(text):
    return text.translate(str.maketrans("台臺", "臺台"))


class NormalizeAddressTests(unittest.TestCase):
    @given(st.text())
    @example("O¯")
    @example("A￣")
    def test_normalize_address_is_idempotent_and_compact(self, text):
        out = normalize_address(text)
        self.assertEqual(normalize_address(out), out)
        self.assertEqual(out, "".join(out.split()))
        self.assertEqual(unicodedata.normalize("NFKC", out), out)


class ParcelIdTests(unittest.TestCase):
    @given(st.text())
    def test_parcel_id_output_is_already_normalized(self, text):
        self.assertEqual(normalize_address(parcel_id(text)), parcel_id(text))


class ClassifyTests(unittest.TestCase):
    @settings(max_examples=300)
    @given(st.one_of(st.none(), st.text(), ADDRESS, PARCEL), AREA, DISTRICT)
    def test_classify_returns_consistent_kind_and_key(self, raw, area, district):
        kind, key = classify(raw, area, district)
        self.assertIn(kind, {"address", "parcel", "review", "excluded"})
        self.assertEqual(key is None, kind in {"review", "excluded"})

    @settings(max_examples=300)
    @given(st.one_of(st.none(), st.text(), ADDRESS, PARCEL), AREA, DISTRICT)
    def test_classify_is_stable_under_normalization(self, raw, area, district):
        self.assertEqual(
            classify(normalize_address(raw or ""), area, district),
            classify(raw or "", area, district),
        )

    @settings(max_examples=300)
    @given(st.one_of(st.none(), st.text(), ADDRESS, PARCEL), AREA, DISTRICT)
    def test_classify_kind_ignores_taiwan_spelling(self, raw, area, district):
        self.assertEqual(
            classify(raw, area, district)[0],
            classify(raw, swap(area), swap(district))[0],
        )

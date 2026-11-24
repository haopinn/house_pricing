from __future__ import annotations

import csv
import io
import json
import tempfile
import unittest
import urllib.request
import zipfile
from pathlib import Path
from unittest.mock import patch

from scripts.download_lvr_sales import ArchiveValidationError, download_latest, validate_archive


def make_archive(*, missing_csv: bool = False, bad_data_width: bool = False) -> bytes:
    output = io.BytesIO()
    listed_name = "absent.csv" if missing_csv else "sales.csv"
    sales_rows = [
        ["鄉鎮市區", "交易標的"],
        ["district", "transaction sign"],
        ["大安區", "房地(土地+建物)"],
    ]
    if bad_data_width:
        sales_rows[-1] = ["大安區"]

    manifest = io.StringIO(newline="")
    writer = csv.writer(manifest)
    writer.writerow(["name", "schema", "description"])
    writer.writerow([listed_name, "schema-main.csv", "synthetic fixture"])
    writer.writerow(["build_time.xml", "schema-time.csv", "period fixture"])

    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.csv", manifest.getvalue().encode("utf-8"))
        archive.writestr("schema-main.csv", "name,title\n鄉鎮市區,鄉鎮市區\n交易標的,交易標的\n")
        archive.writestr("schema-time.csv", "name,title\nlvr_time,案件資料期程\n")
        archive.writestr("sales.csv", "\n".join(",".join(row) for row in sales_rows) + "\n")
        archive.writestr("build_time.xml", "<?xml version='1.0'?><root><period>fixture</period></root>")
    return output.getvalue()


class FakeResponse(io.BytesIO):
    def __init__(self, content: bytes):
        super().__init__(content)
        self.status = 200
        self.headers = {
            "Content-Type": "application/zip",
            "Content-Length": str(len(content)),
            "ETag": '"fixture"',
            "Last-Modified": "Tue, 24 Nov 2026 00:00:00 GMT",
        }

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()


class DownloadArchiveTests(unittest.TestCase):
    def test_valid_archive_counts_data_without_treating_header_alias_as_data(self):
        result = validate_archive(io.BytesIO(make_archive()))
        self.assertEqual(result["manifest_row_count"], 2)
        self.assertEqual(result["data_files_by_type"], {"csv": 1, "xml": 1})
        self.assertEqual(result["csv_data_rows_by_table"], {"main": 1})
        self.assertEqual(result["schema_field_counts"]["schema-main.csv"], 2)

    def test_missing_manifest_file_fails_closed(self):
        with self.assertRaisesRegex(ArchiveValidationError, "absent from ZIP"):
            validate_archive(io.BytesIO(make_archive(missing_csv=True)))

    def test_malformed_csv_row_width_fails_closed(self):
        with self.assertRaisesRegex(ArchiveValidationError, "line 3 has 1 columns"):
            validate_archive(io.BytesIO(make_archive(bad_data_width=True)))

    def test_download_is_content_addressed_and_repeat_is_noop(self):
        payload = make_archive()
        with tempfile.TemporaryDirectory() as directory, patch.object(
            urllib.request, "urlopen", side_effect=[FakeResponse(payload), FakeResponse(payload)]
        ):
            first = download_latest("https://example.test/sales.zip", Path(directory))
            second = download_latest("https://example.test/sales.zip", Path(directory))
            self.assertEqual(first["status"], "downloaded")
            self.assertEqual(second["status"], "unchanged")
            self.assertEqual(first["sha256"], second["sha256"])
            self.assertTrue(Path(first["archive_path"]).is_file())
            metadata = json.loads(Path(first["metadata_path"]).read_text(encoding="utf-8"))
            self.assertEqual(metadata["sha256"], first["sha256"])
            self.assertEqual(len(list(Path(directory).glob("*.zip"))), 1)
            self.assertEqual(list(Path(directory).glob("*.part")), [])

    def test_existing_content_addressed_file_corruption_is_detected(self):
        payload = make_archive()
        with tempfile.TemporaryDirectory() as directory, patch.object(
            urllib.request, "urlopen", side_effect=[FakeResponse(payload), FakeResponse(payload)]
        ):
            first = download_latest("https://example.test/sales.zip", Path(directory))
            Path(first["archive_path"]).write_bytes(b"corrupt")
            with self.assertRaisesRegex(RuntimeError, "existing content-addressed archive is corrupt"):
                download_latest("https://example.test/sales.zip", Path(directory))


if __name__ == "__main__":
    unittest.main()

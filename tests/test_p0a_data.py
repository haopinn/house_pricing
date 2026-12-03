import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import polars as pl
import pytest

from scripts.p0a_data import FILES, digest, load_slice, pin, summarize


def fixture(tmp_path: Path):
    main = tmp_path / 'main.parquet'
    rows = []
    for key, price in [('01', '100'), ('1', '200'), ('03', '300'), ('04', '0'), ('05', None)]:
        rows.append({'鄉鎮市區': '中山區', '交易標的': '房地(土地+建物)', '交易年月日': '1111001',
                     '建物型態': '', '總價元': '1000', '單價元平方公尺': price, '編號': '', '移轉編號': '',
                     'source_release_id': 'r', 'source_row_id': key, 'source_row_number': 1,
                     'source_file': 'x', 'source_area_description': '臺北市不動產買賣',
                     'parser_version': '1', 'ingested_at_utc': 'now'})
    rows.append({**rows[0], 'source_row_id': '06', '交易年月日': '1110230'})
    pl.DataFrame(rows).write_parquet(main)
    snapshot = tmp_path / 'snapshot'
    snapshot.mkdir()
    pl.DataFrame({'source_release_id': ['r', 'r'], 'source_row_id': ['01', '1'],
                  'location_key': ['a', 'b'], 'input_status': ['queued', 'queued']}).write_parquet(snapshot / 'links.parquet')
    pl.DataFrame({'location_key': ['a', 'b'], 'method': ['address', 'parcel'],
                  'status': ['matched', 'parcel_center'], 'wkid': [4326, 4326],
                  'longitude': [121.234567, 121.3], 'latitude': [25.123456, 25.2],
                  }).write_parquet(snapshot / 'geocodes.parquet')
    refresh(snapshot)
    return main, snapshot


def refresh(snapshot):
    (snapshot / 'manifest.json').write_text(json.dumps({name: digest(snapshot / name) for name in FILES}))


def test_cohort_coverage_and_empty_quarters(tmp_path):
    main, snapshot = fixture(tmp_path)
    result = summarize(main, snapshot, 'r')
    assert result['valid_price_geocode_coverage'] == {'matched_address': 1, 'eligible': 3, 'ratio': 1/3, 'in_scope_before_price_filter': 5}
    assert result['quarters'][3] == {'quarter': 4, 'n': 1, 'median': 100}
    assert result['quarters'][0] == {'quarter': 1, 'n': 0, 'median': None}
    assert result['quality'] == {'invalid_date_candidates': 1, 'invalid_price_2022': 2}
    geo = pl.read_parquet(snapshot / 'geocodes.parquet').with_columns(pl.lit('address').alias('method'), pl.lit('matched').alias('status'))
    geo.write_parquet(snapshot / 'geocodes.parquet')
    refresh(snapshot)
    result = summarize(main, snapshot, 'r')
    assert result['quarters'][3] == {'quarter': 4, 'n': 2, 'median': 150}


def test_slice_has_exactly_one_point_and_rejects_swapped_axes(tmp_path):
    main, snapshot = fixture(tmp_path)
    summary, points = load_slice(main, snapshot, 'r')
    assert summary == summarize(main, snapshot, 'r')
    assert points == [(121.234567, 25.123456)]
    path = snapshot / 'geocodes.parquet'
    pl.read_parquet(path).with_columns(
        pl.col('longitude').alias('latitude'), pl.col('latitude').alias('longitude'),
    ).write_parquet(path)
    refresh(snapshot)
    with pytest.raises(ValueError, match='Invalid matched coordinate'):
        load_slice(main, snapshot, 'r')


def test_duplicate_keys_and_hash_mismatch_fail(tmp_path):
    main, snapshot = fixture(tmp_path)
    links = pl.read_parquet(snapshot / 'links.parquet')
    pl.concat([links, links.head(1)]).write_parquet(snapshot / 'links.parquet')
    with pytest.raises(ValueError, match='hashes'):
        summarize(main, snapshot, 'r')
    refresh(snapshot)
    with pytest.raises(ValueError, match='Duplicate keys'):
        summarize(main, snapshot, 'r')


def test_duplicate_transaction_and_geocode_keys(tmp_path):
    main, snapshot = fixture(tmp_path)
    rows = pl.read_parquet(main)
    pl.concat([rows, rows.head(1)]).write_parquet(main)
    with pytest.raises(ValueError, match='Duplicate keys in staged'):
        summarize(main, snapshot, 'r')
    rows.write_parquet(main)
    geo = pl.read_parquet(snapshot / 'geocodes.parquet')
    pl.concat([geo, geo.head(1)]).write_parquet(snapshot / 'geocodes.parquet')
    refresh(snapshot)
    with pytest.raises(ValueError, match='Duplicate keys in geo'):
        summarize(main, snapshot, 'r')


def test_pin_immutable_private_snapshot(tmp_path, monkeypatch):
    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE locations (location_key TEXT, method TEXT, status TEXT, longitude REAL, latitude REAL, checked_epoch REAL)')
    db.execute('CREATE TABLE source_links (source_release_id TEXT, source_row_id TEXT, location_key TEXT, input_status TEXT)')
    db.execute("INSERT INTO locations VALUES ('a', 'address', 'matched', 121, 25, 1)")
    db.execute("INSERT INTO source_links VALUES ('r', '01', 'a', 'queued')")
    db.execute("INSERT INTO locations VALUES ('b', 'address', 'matched', 121, 25, 1)")
    db.execute("INSERT INTO source_links VALUES ('other', '02', 'b', 'queued')")

    @contextmanager
    def fake_snapshot(_):
        yield db
    monkeypatch.setattr('scripts.p0a_data.read_snapshot', fake_snapshot)
    path = tmp_path / 'pinned'
    pin(tmp_path / 'state', path, 'r')
    assert pl.read_parquet(path / 'links.parquet')['source_release_id'].to_list() == ['r']
    assert pl.read_parquet(path / 'geocodes.parquet')['location_key'].to_list() == ['a']
    assert path.stat().st_mode & 0o077 == 0
    assert all((path / name).stat().st_mode & 0o077 == 0 for name in [*FILES, 'manifest.json'])
    assert json.loads((path / 'manifest.json').read_text()) == {name: digest(path / name) for name in FILES}
    with pytest.raises(FileExistsError):
        pin(tmp_path / 'state', path, 'r')
    db.close()

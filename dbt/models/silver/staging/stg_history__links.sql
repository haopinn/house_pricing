-- 2017-2022 history rows whose exact address reuses a current, district-checked MOA building match.
{{ silver_build_file('history_links', [('release', 'VARCHAR'), ('row_id', 'VARCHAR'), ('location_key', 'VARCHAR'),
    ('path_order', 'BIGINT'), ('row_order', 'BIGINT')]) }}

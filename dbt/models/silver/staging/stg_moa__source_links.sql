-- Queue links from a release row to the address it was geocoded by.
{{ silver_build_file('moa_source_links', [('source_release_id', 'VARCHAR'), ('source_row_id', 'VARCHAR'),
    ('location_key', 'VARCHAR')]) }}

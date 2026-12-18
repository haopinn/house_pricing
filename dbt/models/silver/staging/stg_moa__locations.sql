-- MOA geocode results from one committed read of the queue state.
{{ silver_build_file('moa_locations', [('location_key', 'VARCHAR'), ('method', 'VARCHAR'), ('status', 'VARCHAR'),
    ('longitude', 'DOUBLE'), ('latitude', 'DOUBLE'), ('checked_epoch', 'DOUBLE')]) }}

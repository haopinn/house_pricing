-- The village each geocoded point fell in, per boundary version (cached by the geocoder).
{{ silver_build_file('moa_location_villages', [('location_key', 'VARCHAR'), ('boundary_sha256', 'VARCHAR'),
    ('longitude', 'DOUBLE'), ('latitude', 'DOUBLE'), ('village_code', 'VARCHAR'), ('status', 'VARCHAR')]) }}

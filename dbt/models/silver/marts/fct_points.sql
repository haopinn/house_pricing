-- Every release row with a point (queue geocodes first, then reused history matches), for training frames that
-- locate deals of more than one deal book.
select release, row_id, location_key, longitude, latitude, source
from {{ ref('int_points') }}
order by release, row_id

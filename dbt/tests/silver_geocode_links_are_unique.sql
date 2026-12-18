-- A release row has at most one matched address link (the Python reader failed closed on duplicates).
select l.source_release_id, l.source_row_id
from {{ ref('stg_moa__source_links') }} l
join {{ ref('stg_moa__locations') }} g using (location_key)
where g.status = 'matched' and g.method = 'address'
group by l.source_release_id, l.source_row_id
having count(*) > 1

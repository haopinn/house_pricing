-- One point per release row: matched address geocodes of queued rows first, then reused history matches.
with matched as (
    select * from {{ ref('stg_moa__locations') }}
    where status = 'matched' and method = 'address' and longitude is not null and latitude is not null
),

current as (
    select l.source_release_id as release, l.source_row_id as row_id, l.location_key, m.longitude, m.latitude
    from {{ ref('stg_moa__source_links') }} l
    join matched m using (location_key)
),

history as (
    select h.release, h.row_id, h.location_key, m.longitude, m.latitude,
        row_number() over (partition by h.release, h.row_id order by h.path_order, h.row_order) as nth
    from {{ ref('stg_history__links') }} h
    join matched m using (location_key)
    where not exists (select 1 from current c where c.release = h.release and c.row_id = h.row_id)
)

select release, row_id, location_key, longitude, latitude, 'queue' as source from current
union all
select release, row_id, location_key, longitude, latitude, 'history' from history where nth = 1

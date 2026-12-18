-- Deals with a point: the first release occurrence (by release, row) that has one supplies it, with the village the
-- geocoder cached for this boundary version. Coordinates stay WGS84; the app projects them once per build.
with ranked as (
    select m.deal_id, p.release, p.row_id, p.location_key, p.longitude, p.latitude, p.source,
        row_number() over (partition by m.deal_id order by m.release, m.row_id) as nth
    from {{ ref('fct_deal_members') }} m
    join {{ ref('int_points') }} p on p.release = m.release and p.row_id = m.row_id
),

-- Points shared by 5 or more distinct matched address locations: the road centre, not the building.
shared as (
    select longitude, latitude
    from {{ ref('stg_moa__locations') }}
    where status = 'matched' and method = 'address' and longitude is not null and latitude is not null
    group by longitude, latitude
    having count(distinct location_key) >= 5
)

select r.deal_id, r.release, r.row_id, r.location_key, r.longitude, r.latitude, r.source,
    v.village_code, v.status as village_status,
    case when s.longitude is not null then 'road_center' else 'building' end as precision,
    'moa' as provider
from ranked r
left join {{ ref('stg_moa__location_villages') }} v
    on v.location_key = r.location_key and v.longitude = r.longitude and v.latitude = r.latitude
   and v.boundary_sha256 = '{{ var("silver_boundary_sha", "") }}'
left join shared s on s.longitude = r.longitude and s.latitude = r.latitude
where r.nth = 1
order by r.deal_id

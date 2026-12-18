-- A cancelled or conflicting record never becomes a deal.
select market, county, record_id from {{ ref('int_deals__deduped') }}
where final_reason in ('cancelled', 'conflict') and deal_id is not null

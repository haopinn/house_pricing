-- Cleaning flags (the deal book's clean=True path): special transactions and impossible unit prices are left out,
-- and a special note in any release of a record leaves out every release of it (leave_out_special).
with candidates as (
    -- presale contracts come from the presale registers, so the sales rows that turn out to be presale are dropped
    select * from {{ ref('int_deals__candidates') }}
    where not (market_input = 'sales' and kind = 'presale')
),

cleaned as (
    select c.*,
        case
            when c.base_reason is not null then c.base_reason
            when c.special then 'special'
            when c.price_wan_ping < r.low or c.price_wan_ping > r.high then 'price_range'
        end as clean_reason
    from candidates c
    left join {{ ref('silver_price_ranges') }} r
        on r.kind = case when c.kind = 'rent_reported' then 'rent' else c.kind end
),

flagged_records as (
    select distinct market, county, record_id from cleaned where special and record_id <> ''
)

select c.*,
    case when c.clean_reason is null and f.record_id is not null then 'special' else c.clean_reason end as reason
from cleaned c
left join flagged_records f using (market, county, record_id)

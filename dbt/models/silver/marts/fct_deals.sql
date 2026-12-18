-- One row per deal (DealBook.deals), ordered by deal_id.
select deal_id, county, town, building_type, trade_date, total_wan, price_wan_ping, area_ping, rooms, age_years, kind,
    market, record_id
from {{ ref('int_deals__deduped') }}
where final_reason is null
order by deal_id

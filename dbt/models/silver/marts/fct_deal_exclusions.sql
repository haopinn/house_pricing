-- Records left out as special transactions or impossible unit prices (DealBook.excluded): one row per record that
-- did not become a deal, taken from its first release in input order.
select kind, county, town, building_type, trade_date, reason
from (
    select *, final_reason as reason,
        row_number() over (partition by market, county, record_id order by input_index, file_row_number) as nth
    from {{ ref('int_deals__deduped') }}
    where final_reason in ('special', 'price_range') and deal_id is null
)
where nth = 1
order by market, county, record_id

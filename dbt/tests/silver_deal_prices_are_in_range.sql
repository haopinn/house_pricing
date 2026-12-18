select d.deal_id from {{ ref('fct_deals') }} d
join {{ ref('silver_price_ranges') }} r on r.kind = case when d.kind = 'rent_reported' then 'rent' else d.kind end
where d.price_wan_ping < r.low or d.price_wan_ping > r.high

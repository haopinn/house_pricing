select d.deal_id from {{ ref('fct_deals') }} d
left join {{ ref('fct_deal_members') }} m using (deal_id)
where m.deal_id is null

-- A release row belongs to at most one deal.
select release, row_id from {{ ref('fct_deal_members') }} group by release, row_id having count(*) > 1

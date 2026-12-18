-- De-duplication neither drops nor adds candidate rows, and each record yields at most one deal.
select 'rows' as check_name from (select count(*) as n from {{ ref('int_deals__flagged') }}) f,
    (select count(*) as n from {{ ref('int_deals__deduped') }}) d where f.n <> d.n
union all
select 'deals' from (select count(*) as n from {{ ref('fct_deals') }}) a,
    (select count(distinct (market, county, record_id)) as n from {{ ref('int_deals__deduped') }}
     where final_reason is null) b where a.n <> b.n

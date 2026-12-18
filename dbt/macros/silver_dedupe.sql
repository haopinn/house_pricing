{#- _select: one deal per (market, county, record_id). A cancelled release blocks the record, differing contents
    make it a conflict, otherwise the first release wins (verified lease, release date, release, row) and the rest are
    duplicates. Winners get deal_id in (market, county, record_id) order; every row of a deal's record carries it. -#}
{% macro silver_dedupe(rows_sql) %}
with rows as ({{ rows_sql }}),

records as (
    select market, county, record_id,
        bool_or(reason = 'cancelled') as any_cancelled,
        count(distinct signature) filter (where reason is null) as signatures
    from rows
    where reason is null or reason = 'cancelled'
    group by market, county, record_id
),

ranked as (
    select r.*, g.any_cancelled, g.signatures,
        case when r.reason is null then row_number() over (
            partition by r.market, r.county, r.record_id, r.reason is null
            order by r.kind = 'rent_reported', r.released, r.release, r.row_id) end as rank_in_record
    from rows r
    left join records g using (market, county, record_id)
),

decided as (
    select *,
        case
            when reason is not null then reason
            when any_cancelled then 'cancelled'
            when signatures > 1 then 'conflict'
            when rank_in_record > 1 then 'duplicate'
        end as final_reason
    from ranked
),

winners as (
    select market, county, record_id, row_number() over (order by market, county, record_id) as deal_id
    from decided
    where final_reason is null
)

select d.*, w.deal_id
from decided d
left join winners w using (market, county, record_id)
{% endmacro %}

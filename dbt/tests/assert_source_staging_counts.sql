with comparisons as (
    select
        'main' as table_name,
        (select count(*) from {{ source('lvr_raw', 'main') }}) as source_rows,
        (select count(*) from {{ ref('stg_lvr__main') }}) as staging_rows
    union all
    select
        'build',
        (select count(*) from {{ source('lvr_raw', 'build') }}),
        (select count(*) from {{ ref('stg_lvr__build') }})
    union all
    select
        'land',
        (select count(*) from {{ source('lvr_raw', 'land') }}),
        (select count(*) from {{ ref('stg_lvr__land') }})
    union all
    select
        'park',
        (select count(*) from {{ source('lvr_raw', 'park') }}),
        (select count(*) from {{ ref('stg_lvr__park') }})
)
select *
from comparisons
where source_rows <> staging_rows

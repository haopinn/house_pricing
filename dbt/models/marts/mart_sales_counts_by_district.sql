select
    district,
    transaction_object,
    building_type,
    count(*) as transaction_rows,
    count(total_price_ntd) as rows_with_parseable_total_price,
    count(*) - count(total_price_ntd) as rows_without_parseable_total_price
from {{ ref('stg_lvr__main') }}
group by district, transaction_object, building_type

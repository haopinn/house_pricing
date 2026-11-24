select
    "鄉鎮市區" as district,
    nullif(trim("交易標的"), '') as transaction_object,
    nullif(trim("交易年月日"), '') as trade_date_roc_raw,
    nullif(trim("建物型態"), '') as building_type,
    nullif(trim("總價元"), '') as total_price_ntd_raw,
    try_cast(nullif(replace(trim("總價元"), ',', ''), '') as bigint) as total_price_ntd,
    nullif(trim("單價元平方公尺"), '') as reported_unit_price_ntd_per_sqm_raw,
    try_cast(nullif(replace(trim("單價元平方公尺"), ',', ''), '') as double)
        as reported_unit_price_ntd_per_sqm,
    nullif(trim("編號"), '') as lvr_record_number,
    nullif(trim("移轉編號"), '') as transfer_number,
    source_release_id,
    source_row_id,
    source_row_number,
    source_file,
    source_area_description,
    parser_version,
    ingested_at_utc
from {{ source('lvr_raw', 'main') }}

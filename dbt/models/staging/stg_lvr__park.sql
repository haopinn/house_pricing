select
    nullif(trim("編號"), '') as lvr_record_number,
    nullif(trim("車位類別"), '') as parking_type,
    nullif(trim("車位價格"), '') as parking_price_ntd_raw,
    try_cast(nullif(replace(trim("車位價格"), ',', ''), '') as bigint) as parking_price_ntd,
    nullif(trim("車位面積平方公尺"), '') as parking_area_sqm_raw,
    try_cast(nullif(replace(trim("車位面積平方公尺"), ',', ''), '') as double) as parking_area_sqm,
    source_release_id,
    source_row_id,
    source_row_number,
    source_file,
    source_area_description,
    parser_version,
    ingested_at_utc
from {{ source('lvr_raw', 'park') }}

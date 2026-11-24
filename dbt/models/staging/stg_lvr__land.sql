select
    nullif(trim("編號"), '') as lvr_record_number,
    nullif(trim("土地移轉面積平方公尺"), '') as land_transfer_area_sqm_raw,
    try_cast(nullif(replace(trim("土地移轉面積平方公尺"), ',', ''), '') as double)
        as land_transfer_area_sqm,
    nullif(trim("使用分區或編定"), '') as land_use_zone_raw,
    source_release_id,
    source_row_id,
    source_row_number,
    source_file,
    source_area_description,
    parser_version,
    ingested_at_utc
from {{ source('lvr_raw', 'land') }}

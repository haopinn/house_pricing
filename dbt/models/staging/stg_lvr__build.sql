select
    nullif(trim("編號"), '') as lvr_record_number,
    nullif(trim("屋齡"), '') as reported_building_age_raw,
    try_cast(nullif(trim("屋齡"), '') as double) as reported_building_age_years,
    nullif(trim("建物移轉面積平方公尺"), '') as building_transfer_area_sqm_raw,
    try_cast(nullif(replace(trim("建物移轉面積平方公尺"), ',', ''), '') as double)
        as building_transfer_area_sqm,
    nullif(trim("主要用途"), '') as main_purpose,
    nullif(trim("建物分層"), '') as floor_description,
    source_release_id,
    source_row_id,
    source_row_number,
    source_file,
    source_area_description,
    parser_version,
    ingested_at_utc
from {{ source('lvr_raw', 'build') }}

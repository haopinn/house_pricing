-- Release occurrences of the uncleaned deals.
select deal_id, release, row_id
from {{ ref('int_deals__uncleaned_deduped') }}
where deal_id is not null and (final_reason is null or final_reason = 'duplicate')
order by deal_id, release, row_id

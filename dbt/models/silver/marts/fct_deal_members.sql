-- Every release occurrence of a deal (DealBook.members): the winner and its duplicates.
select deal_id, release, row_id
from {{ ref('int_deals__deduped') }}
where deal_id is not null and (final_reason is null or final_reason = 'duplicate')
order by deal_id, release, row_id

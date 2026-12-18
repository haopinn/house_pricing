-- The cleaned deal book after de-duplication: one row per candidate with its final reason and its record's deal_id.
{{ silver_dedupe("select * from " ~ ref('int_deals__flagged')) }}

-- The deal book without cleaning (clean=False): sales releases only, presale rows kept, no special or price checks.
-- Training compares models on what an uncleaned online model saw.
{{ silver_dedupe("select *, base_reason as reason from " ~ ref('int_deals__candidates') ~ " where market_input = 'sales'") }}

select kind, year, deals, located from {{ ref('dq_release_summary') }}
where located > deals

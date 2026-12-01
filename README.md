# trend-radar

Weekly attention probe for Hugo's Trend Radar. Every Sunday a GitHub Action pulls,
for each trend in `probes.json`:

- **Wikipedia** daily pageviews (six 28-day windows, acceleration verdict) and the week's biggest risers
- **Google Trends** weekly interest over 12 months (best effort: Google throttles cloud IPs)
- **Reddit**: disabled (Reddit closed logged-out and new API access in 2026); code kept for `REDDIT_CLIENT_ID` / `REDDIT_CLIENT_SECRET` secrets

Output: `data/attention.json`, read by the Claude Trend Radar run about two hours later.

Edit `probes.json` to add or change what is tracked. Optional repository secrets
`REDDIT_CLIENT_ID` / `REDDIT_CLIENT_SECRET` switch Reddit to its OAuth API if the public endpoint gets blocked.
Run it by hand from the Actions tab (workflow "attention-probe", Run workflow).

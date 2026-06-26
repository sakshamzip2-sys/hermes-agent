---
name: x-analytics
description: X/Twitter performance analytics and reporting workflow. References x-read for data fetching.
tags: [x, twitter, analytics, reporting, metrics, performance, growth]
version: 1.0.0
---

# X/Twitter — Analytics & Reporting

Track and report on X/Twitter performance metrics using OpenCLI data fetching.

## When to Use This Skill

- Generating performance reports
- Tracking follower growth over time
- Analyzing tweet engagement rates
- Identifying top-performing content
- Benchmarking against competitors
- Weekly/monthly growth reporting

## Prerequisites

- OpenCLI installed and authenticated
- Data commands: see **x-read** (owns `tweets`, `profile`, `likes`, `followers`, `following`)
- Chrome lifecycle: see **x-post § Chrome Lifecycle**

## Metrics Framework

### Account-Level Metrics
| Metric | Source Command (see x-read) |
|---|---|
| Follower count | `opencli twitter profile -f json` |
| Following count | `opencli twitter profile -f json` |
| Total tweets | `opencli twitter profile -f json` |
| Follow-back ratio | following_count / followers_count |

### Tweet-Level Metrics
| Metric | Source Command (see x-read) |
|---|---|
| Likes per tweet | `opencli twitter tweets username -f json` |
| Retweets per tweet | `opencli twitter tweets username -f json` |
| Replies per tweet | `opencli twitter tweets username -f json` |
| Engagement rate | (likes + retweets + replies) / followers |

## Reporting Scripts

### Daily Snapshot

```bash
#!/bin/bash
# /root/.hermes/scripts/x-daily-snapshot.sh

REPORT_DIR="/root/.hermes/reports/x-analytics"
TODAY=$(date +%Y-%m-%d)
mkdir -p "$REPORT_DIR"

# Fetch profile stats (see x-read for command)
profile=$(opencli twitter profile -f json 2>&1)
followers=$(echo "$profile" | jq -r '.followers_count // 0')
following=$(echo "$profile" | jq -r '.following_count // 0')
tweets=$(echo "$profile" | jq -r '.tweet_count // 0')

# Fetch recent tweets for engagement data
recent=$(opencli twitter tweets --limit 10 -f json 2>&1)
avg_likes=$(echo "$recent" | jq '[.[].likes // 0] | add / length | floor')
avg_retweets=$(echo "$recent" | jq '[.[].retweets // 0] | add / length | floor')
avg_replies=$(echo "$recent" | jq '[.[].replies // 0] | add / length | floor')

# Save snapshot
cat > "$REPORT_DIR/$TODAY.json" << EOF
{
  "date": "$TODAY",
  "followers": $followers,
  "following": $following,
  "total_tweets": $tweets,
  "ratio": $(echo "scale=2; $following / $followers" | bc 2>/dev/null || echo "0"),
  "avg_likes_last10": $avg_likes,
  "avg_retweets_last10": $avg_retweets,
  "avg_replies_last10": $avg_replies,
  "engagement_rate": $(echo "scale=4; ($avg_likes + $avg_retweets + $avg_replies) / $followers" | bc 2>/dev/null || echo "0")
}
EOF

echo "Snapshot saved: $REPORT_DIR/$TODAY.json"
```

### Weekly Report

```bash
#!/bin/bash
# /root/.hermes/scripts/x-weekly-report.sh

REPORT_DIR="/root/.hermes/reports/x-analytics"
TODAY=$(date +%Y-%m-%d)
WEEK_AGO=$(date -d "7 days ago" +%Y-%m-%d 2>/dev/null || date -v-7d +%Y-%m-%d)

# Compare today vs 7 days ago
today_data="$REPORT_DIR/$TODAY.json"
week_ago_data="$REPORT_DIR/$WEEK_AGO.json"

if [ ! -f "$today_data" ]; then
  bash /root/.hermes/scripts/x-daily-snapshot.sh
fi

if [ ! -f "$week_ago_data" ]; then
  echo "No data from $WEEK_AGO — cannot compute weekly delta"
  exit 0
fi

# Calculate deltas
followers_now=$(jq -r '.followers' "$today_data")
followers_then=$(jq -r '.followers' "$week_ago_data")
follower_growth=$((followers_now - followers_then))

echo "=== Weekly X/Twitter Report ($WEEK_AGO → $TODAY) ==="
echo "Followers: $followers_then → $followers_now (+$follower_growth)"
echo "Avg Likes (last 10): $(jq -r '.avg_likes_last10' "$today_data")"
echo "Avg RTs (last 10): $(jq -r '.avg_retweets_last10' "$today_data")"
echo "Engagement Rate: $(jq -r '.engagement_rate' "$today_data")"
```

### Top Performing Tweets

```bash
#!/bin/bash
# Find your best-performing recent tweets

# Fetch last 50 tweets (see x-read)
tweets=$(opencli twitter tweets --limit 50 -f json 2>&1)

echo "=== Top 5 Tweets by Engagement ==="
echo "$tweets" | jq -r '
  sort_by(-(.likes + .retweets + .replies)) |
  .[0:5] |
  .[] |
  "[\(.likes)♥ \(.retweets)🔁 \(.replies)💬] \(.text[0:80])... → \(.url)"
'
```

## Competitor Analysis

```bash
#!/bin/bash
# Compare your stats against competitors

COMPETITORS="competitor1,competitor2,competitor3"

echo "=== Competitor Benchmark ==="
echo "Account | Followers | Following | Avg Likes"
echo "--------|-----------|-----------|----------"

# Your stats
profile=$(opencli twitter profile -f json)
tweets=$(opencli twitter tweets --limit 10 -f json)
my_likes=$(echo "$tweets" | jq '[.[].likes] | add / length | floor')
echo "@thearchitsakri | $(echo "$profile" | jq -r '.followers_count') | $(echo "$profile" | jq -r '.following_count') | $my_likes"

# Competitor stats (see x-read for profile/tweets commands)
IFS=',' read -ra COMPS <<< "$COMPETITORS"
for comp in "${COMPS[@]}"; do
  sleep 10  # Rate limit spacing
  comp_profile=$(opencli twitter profile "$comp" -f json 2>&1)
  comp_tweets=$(opencli twitter tweets "$comp" --limit 10 -f json 2>&1)
  comp_likes=$(echo "$comp_tweets" | jq '[.[].likes // 0] | add / length | floor' 2>/dev/null || echo "0")
  echo "@$comp | $(echo "$comp_profile" | jq -r '.followers_count // "?"') | $(echo "$comp_profile" | jq -r '.following_count // "?"') | $comp_likes"
done
```

## Cron Scheduling

```bash
# Daily snapshot at 11pm
0 23 * * * /bin/bash /root/.hermes/scripts/x-daily-snapshot.sh

# Weekly report every Sunday at 10am
0 10 * * 0 /bin/bash /root/.hermes/scripts/x-weekly-report.sh
```

## Key Performance Indicators

### Growth KPIs
- **Follower growth rate:** (new followers this week) / (total followers) × 100
- **Net growth:** new followers - unfollowers
- **Follow-back rate:** new followers from your follows / total new follows

### Engagement KPIs
- **Engagement rate:** (likes + RTs + replies) / followers per tweet
- **Good:** > 2% engagement rate
- **Great:** > 5% engagement rate
- **Viral:** > 10% engagement rate

### Content KPIs
- **Best-performing format:** threads vs singles vs quotes
- **Best posting time:** correlate post time with engagement
- **Topic performance:** which subjects get most engagement

## Pitfalls

1. **Data is point-in-time** — `tweets` returns current engagement counts, not historical. Snapshot daily for trends.
2. **Follower count fluctuates** — don't panic over daily drops of 1-5. Look at weekly trends.
3. **Rate limits on bulk fetching** — space out profile + tweets calls for competitors. 10 seconds between each.
4. **Engagement rate denominator** — use follower count at time of posting, not current (approximation is fine for trends).
5. **Command reference** — this skill defines reporting *workflows*. For actual data fetching commands, see **x-read**.
6. **Chrome lifecycle** — see x-post § Chrome Lifecycle for browser troubleshooting.

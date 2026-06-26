---
name: ig-analytics
description: Instagram performance analytics and reporting workflow. References ig-read for data fetching.
tags: [instagram, analytics, reporting, metrics, performance, growth]
version: 1.0.0
---

# Instagram — Analytics & Reporting

Track and report on Instagram performance metrics using OpenCLI data fetching.

## When to Use This Skill

- Generating performance reports
- Tracking follower growth over time
- Analyzing post engagement rates
- Identifying top-performing content
- Benchmarking against competitors
- Weekly/monthly growth reporting

## Prerequisites

- OpenCLI installed and authenticated
- Data commands: see **ig-read** (owns `profile`, `user`, `followers`, `following`, `explore`)
- Chrome lifecycle: see **x-post § Chrome Lifecycle**

## Metrics Framework

### Account-Level Metrics
| Metric | Source Command (see ig-read) |
|---|---|
| Follower count | `opencli instagram profile username -f json` |
| Following count | `opencli instagram profile username -f json` |
| Total posts | `opencli instagram profile username -f json` |
| Follow-back ratio | following / followers |

### Post-Level Metrics
| Metric | Source Command (see ig-read) |
|---|---|
| Likes per post | `opencli instagram user username -f json` |
| Comments per post | `opencli instagram user username -f json` |
| Engagement rate | (likes + comments) / followers per post |
| Content type performance | Compare by type field (image/video/carousel) |

## Reporting Scripts

### Daily Snapshot

```bash
#!/bin/bash
# /root/.hermes/scripts/ig-daily-snapshot.sh

REPORT_DIR="/root/.hermes/reports/ig-analytics"
TODAY=$(date +%Y-%m-%d)
mkdir -p "$REPORT_DIR"

# Fetch profile stats (see ig-read)
profile=$(opencli instagram profile thearchitsakri -f json 2>&1)
followers=$(echo "$profile" | python3 -c "import sys,json; print(json.load(sys.stdin)[0].get('followers',0))")
following=$(echo "$profile" | python3 -c "import sys,json; print(json.load(sys.stdin)[0].get('following',0))")
posts=$(echo "$profile" | python3 -c "import sys,json; print(json.load(sys.stdin)[0].get('posts',0))")

# Fetch recent posts for engagement data (see ig-read)
recent=$(opencli instagram user thearchitsakri --limit 12 -f json 2>&1)
engagement=$(echo "$recent" | python3 -c "
import sys, json
posts = json.load(sys.stdin)
if not posts:
    print('{\"avg_likes\":0,\"avg_comments\":0}')
else:
    avg_l = sum(p.get('likes',0) for p in posts) // len(posts)
    avg_c = sum(p.get('comments',0) for p in posts) // len(posts)
    print(json.dumps({'avg_likes': avg_l, 'avg_comments': avg_c}))
")
avg_likes=$(echo "$engagement" | python3 -c "import sys,json; print(json.load(sys.stdin)['avg_likes'])")
avg_comments=$(echo "$engagement" | python3 -c "import sys,json; print(json.load(sys.stdin)['avg_comments'])")

# Save snapshot
cat > "$REPORT_DIR/$TODAY.json" << EOF
{
  "date": "$TODAY",
  "followers": $followers,
  "following": $following,
  "total_posts": $posts,
  "ratio": $(python3 -c "print(round($following / $followers, 2) if $followers > 0 else 0)"),
  "avg_likes_last12": $avg_likes,
  "avg_comments_last12": $avg_comments,
  "engagement_rate": $(python3 -c "print(round(($avg_likes + $avg_comments) / $followers, 4) if $followers > 0 else 0)")
}
EOF

echo "Snapshot saved: $REPORT_DIR/$TODAY.json"
```

### Weekly Report

```bash
#!/bin/bash
# /root/.hermes/scripts/ig-weekly-report.sh

REPORT_DIR="/root/.hermes/reports/ig-analytics"
TODAY=$(date +%Y-%m-%d)
WEEK_AGO=$(date -d "7 days ago" +%Y-%m-%d 2>/dev/null || date -v-7d +%Y-%m-%d)

today_data="$REPORT_DIR/$TODAY.json"
week_ago_data="$REPORT_DIR/$WEEK_AGO.json"

if [ ! -f "$today_data" ]; then
  bash /root/.hermes/scripts/ig-daily-snapshot.sh
fi

if [ ! -f "$week_ago_data" ]; then
  echo "No data from $WEEK_AGO — cannot compute weekly delta"
  exit 0
fi

followers_now=$(python3 -c "import json; print(json.load(open('$today_data'))['followers'])")
followers_then=$(python3 -c "import json; print(json.load(open('$week_ago_data'))['followers'])")
follower_growth=$((followers_now - followers_then))

echo "=== Weekly Instagram Report ($WEEK_AGO -> $TODAY) ==="
echo "Followers: $followers_then -> $followers_now (+$follower_growth)"
echo "Avg Likes (last 12): $(python3 -c "import json; print(json.load(open('$today_data'))['avg_likes_last12'])")"
echo "Avg Comments (last 12): $(python3 -c "import json; print(json.load(open('$today_data'))['avg_comments_last12'])")"
echo "Engagement Rate: $(python3 -c "import json; print(json.load(open('$today_data'))['engagement_rate'])")"
```

### Top Performing Posts

```bash
#!/bin/bash
# Find best-performing recent posts

posts=$(opencli instagram user thearchitsakri --limit 30 -f json 2>&1)

echo "=== Top 5 Posts by Engagement ==="
echo "$posts" | python3 -c "
import sys, json
posts = json.load(sys.stdin)
posts.sort(key=lambda p: p.get('likes',0) + p.get('comments',0), reverse=True)
for p in posts[:5]:
    eng = p.get('likes',0) + p.get('comments',0)
    cap = (p.get('caption','') or '')[:60]
    print(f'{p.get(\"likes\",0)} likes {p.get(\"comments\",0)} comments | {p.get(\"type\",\"?\")} | {cap}...')
"
```

### Content Type Breakdown

```bash
#!/bin/bash
# Which content type performs best?

posts=$(opencli instagram user thearchitsakri --limit 30 -f json 2>&1)

echo "=== Performance by Content Type ==="
echo "$posts" | python3 -c "
import sys, json
from collections import defaultdict
posts = json.load(sys.stdin)
types = defaultdict(lambda: {'count': 0, 'likes': 0, 'comments': 0})
for p in posts:
    t = p.get('type', 'unknown')
    types[t]['count'] += 1
    types[t]['likes'] += p.get('likes', 0)
    types[t]['comments'] += p.get('comments', 0)
print(f'{\"Type\":<12} {\"Count\":<8} {\"Avg Likes\":<12} {\"Avg Comments\":<12}')
print('-' * 44)
for t, d in sorted(types.items()):
    avg_l = d['likes'] // d['count'] if d['count'] else 0
    avg_c = d['comments'] // d['count'] if d['count'] else 0
    print(f'{t:<12} {d[\"count\"]:<8} {avg_l:<12} {avg_c:<12}')
"
```

## Competitor Analysis

```bash
#!/bin/bash
COMPETITORS="competitor1,competitor2,competitor3"

echo "=== Instagram Competitor Benchmark ==="
echo "Account | Followers | Following | Posts | Avg Likes"
echo "--------|-----------|-----------|-------|----------"

# Your stats
profile=$(opencli instagram profile thearchitsakri -f json)
posts=$(opencli instagram user thearchitsakri --limit 12 -f json)
my_likes=$(echo "$posts" | python3 -c "import sys,json; p=json.load(sys.stdin); print(sum(x.get('likes',0) for x in p)//len(p) if p else 0)")
echo "$profile" | python3 -c "
import sys,json
d=json.load(sys.stdin)[0]
print(f'@thearchitsakri | {d[\"followers\"]} | {d[\"following\"]} | {d[\"posts\"]} | $my_likes')
" 2>/dev/null

IFS=',' read -ra COMPS <<< "$COMPETITORS"
for comp in "${COMPS[@]}"; do
  sleep 15  # Rate limit spacing
  comp_profile=$(opencli instagram profile "$comp" -f json 2>&1)
  comp_posts=$(opencli instagram user "$comp" --limit 12 -f json 2>&1)
  comp_likes=$(echo "$comp_posts" | python3 -c "import sys,json; p=json.load(sys.stdin); print(sum(x.get('likes',0) for x in p)//len(p) if p else 0)" 2>/dev/null)
  echo "$comp_profile" | python3 -c "
import sys,json
d=json.load(sys.stdin)[0]
print(f'@$comp | {d[\"followers\"]} | {d[\"following\"]} | {d[\"posts\"]} | $comp_likes')
" 2>/dev/null
done
```

## Cron Scheduling

```bash
# Daily snapshot at 11pm
0 23 * * * /bin/bash /root/.hermes/scripts/ig-daily-snapshot.sh

# Weekly report every Sunday at 10:30am (staggered from X report)
30 10 * * 0 /bin/bash /root/.hermes/scripts/ig-weekly-report.sh
```

## Key Performance Indicators

### Engagement KPIs
- **Good:** > 3% engagement rate
- **Great:** > 6% engagement rate
- **Viral:** > 10% engagement rate

(Instagram engagement rates are typically higher than X/Twitter)

### Growth KPIs
- **Follower growth rate:** (new followers this week) / total followers x 100
- **Content type winner:** which format (reel/carousel/image) gets highest engagement
- **Best posting time:** correlate post date/time with engagement

## Pitfalls

1. **No jq on this VM** — use `python3 -c "import json..."` for JSON processing instead.
2. **Data is point-in-time** — `user` returns current like/comment counts. Snapshot daily for trends.
3. **Rate limits on bulk fetching** — space profile + user calls for competitors 15 seconds apart.
4. **Private accounts** — competitor analysis only works for public accounts.
5. **Engagement rate denominator** — use follower count at time of snapshot, not current.
6. **Command reference** — this skill defines reporting *workflows*. For data fetching commands, see **ig-read**.
7. **Chrome lifecycle** — see x-post § Chrome Lifecycle for browser troubleshooting.

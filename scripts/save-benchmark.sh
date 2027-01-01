#!/usr/bin/env bash
# Keep the last complete report if a benchmark fails.
set -eu

report=$1
mkdir -p "$(dirname "$report")"
temp=$(mktemp "$report.XXXXXX")
trap 'rm -f "$temp"' EXIT
./scripts/benchmark.sh > "$temp"
summary=$(grep -m 1 "Reqs/sec" "$temp")
chmod 644 "$temp"
mv "$temp" "$report"

echo "✅ Results saved to $report"
echo ""
echo "=== ROOT RPS ==="
echo "$summary"

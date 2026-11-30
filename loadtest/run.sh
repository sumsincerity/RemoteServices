#!/usr/bin/env bash
set -euo pipefail

results="${LOADTEST_RESULTS:-loadtest/results}"
mkdir -p "$results"
jmeter -n -t loadtest/converter.jmx -l "$results/results.jtl" \
  -j "$results/jmeter.log" -e -o "$results/html" "$@"
python3 loadtest/check_results.py "$results/results.jtl"

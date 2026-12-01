#!/usr/bin/env bash
set -uo pipefail
cd hindsight-api-slim
uv sync --frozen --group dev --extra all >/dev/null 2>&1
free -m
( while true; do echo "MEM $(date +%T) $(free -m | awk '/Mem/{print "used="$3" avail="$7}') top=$(ps -eo rss --sort=-rss | sed -n 2,3p | tr '\n' ' ')n=$(pgrep -fc 'exec.eval.sys.stdin')"; sleep 20; done ) &
uv run --frozen --extra all pytest -n 4 -m "not oracle and not hs_llm_mat and not hs_llm_core and not integration and not slow" --deselect tests/test_fact_extraction_output_ratio.py --deselect tests/test_fact_extraction_analysis.py::test_fact_extraction_basic_analysis --ignore=tests/test_curation_batch.py --ignore=tests/test_guarded_curation.py -p no:cacheprovider 2>&1 | grep -v 'PASSED\|^tests/' | tail -60
echo exit=${PIPESTATUS[0]}


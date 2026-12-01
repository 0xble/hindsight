#!/usr/bin/env bash
set -uo pipefail
cd hindsight-api-slim
uv sync --frozen --group dev --extra all >/dev/null 2>&1
nproc; free -m; ulimit -a | head -20
( while true; do echo "== $(date +%T) $(free -m | awk '/Mem/{print "used="$3" avail="$7}') procs=$(ps -eo rss,cmd --sort=-rss | head -4 | cut -c1-110 | tr '\n' '|')"; sleep 3; done ) &
uv run --frozen --extra all pytest -m "not oracle and not hs_llm_mat and not hs_llm_core and not integration and not slow" tests/test_pdf_ocr.py tests/test_pages.py tests/test_parser_empty_output.py -p no:cacheprovider 2>&1 | grep -v PASSED | tail -60
echo exit=${PIPESTATUS[0]}
sudo dmesg 2>/dev/null | tail -20


# Baseline plan (baseline/single_agent.py)

One plain Python script, no A2A, no LLM, no SQLite memory. It logs in as one PRACTICE pilot and loops
N times: read status; if ore >= threshold sell all of it, otherwise mine. Every step is written to
logs/baseline_events.jsonl. We run it for the same number of actions as the MAS on a practice pilot and
compare credits earned, ore mined, errors, and what happens after a failure (the baseline has no
recovery, no duplicate protection and no restart memory). Results go into the report.

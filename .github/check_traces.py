# ci check: did the test run's traces reach jaeger?
# usage: python3 .github/check_traces.py http://localhost:16686 agenteval-tests
import json
import sys
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta

jaeger, service = sys.argv[1], sys.argv[2]
now = datetime.now(UTC)
query = urllib.parse.urlencode(
    {
        "query.service_name": service,
        "query.start_time_min": (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "query.start_time_max": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "query.num_traces": 100,
    }
)
with urllib.request.urlopen(f"{jaeger}/api/v3/traces?{query}", timeout=30) as response:
    data = json.load(response)

spans = [
    span
    for resource in data["result"]["resourceSpans"]
    for scope in resource["scopeSpans"]
    for span in scope["spans"]
]
scenarios = {s["traceId"] for s in spans if s["name"].startswith("scenario ")}
print(f"{len(scenarios)} scenario traces and {len(spans)} spans from {service} in jaeger")
sys.exit(0 if scenarios else 1)

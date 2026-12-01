import json
from collections import defaultdict
from datetime import datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
LOG_DIR = ROOT / "logs"


def percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(round((len(ordered) - 1) * fraction)))
    return ordered[index]


def read_events() -> list[dict]:
    events = []
    for path in LOG_DIR.glob("*.log*"):
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(event, dict):
                    events.append(event)
        except OSError:
            continue
    return events


def analyze(events: list[dict]) -> dict:
    durations: dict[str, list[float]] = defaultdict(list)
    failures: dict[str, int] = defaultdict(int)
    cache_hits = 0
    cache_misses = 0
    retries_saved = 0
    cost_by_day: dict[str, float] = defaultdict(float)
    for event in events:
        stage = str(event.get("stage", "unknown"))
        duration = event.get("duration_ms")
        if isinstance(duration, (int, float)):
            durations[stage].append(float(duration))
        kind = event.get("kind")
        status = event.get("status")
        if kind and status == "failed":
            failures[str(kind)] += 1
        if event.get("status") == "retry":
            retries_saved += 1
        if event.get("cached") is True:
            cache_hits += 1
        if event.get("stage") == "gateway" and event.get("cached") is False:
            cache_misses += 1
        cost = event.get("cost")
        if isinstance(cost, (int, float)):
            request_id = str(event.get("request_id", ""))
            day = "unknown"
            if len(request_id) == 36:
                day = datetime.now().date().isoformat()
            cost_by_day[day] += float(cost)
    duration_summary = {
        stage: {
            "p50_ms": percentile(values, 0.50),
            "p95_ms": percentile(values, 0.95),
            "count": len(values),
        }
        for stage, values in durations.items()
    }
    return {
        "duration_by_stage": duration_summary,
        "failures_by_kind": dict(failures),
        "retry_events": retries_saved,
        "cache": {
            "hits": cache_hits,
            "misses": cache_misses,
        },
        "cost_by_day": dict(cost_by_day),
    }


def main() -> None:
    report = analyze(read_events())
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

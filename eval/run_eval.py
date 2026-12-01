import argparse
import json
import logging
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from app.ai.orchestration import AIOrchestrator
from app.errors import AppError
from app.gateways.llm_gateway import LLMGateway
from app.models import ProviderRequest, SyllabusExtraction
from app.providers.factory import create_provider
from app.settings import Settings
from app.storage import SQLiteStorage
from app.telemetry import configure_logging


ROOT = Path(__file__).resolve().parents[1]


def run(
    repeats: int = 3,
    case_ids: set[str] | None = None,
    run_suffix: str | None = None,
) -> dict[str, object]:
    cases = json.loads((ROOT / "eval" / "cases.json").read_text(encoding="utf-8"))
    if case_ids is not None:
        cases = [case for case in cases if case["case_id"] in case_ids]
    now = datetime.now(timezone.utc)
    with tempfile.TemporaryDirectory(prefix="smart-syllabus-eval-") as temp_dir:
        temporary_path = Path(temp_dir)
        settings = Settings(
            llm_provider="mock",
            llm_model="mock-syllabus-v1",
            llm_api_key=None,
            llm_timeout_s=30,
            db_path=temporary_path / "eval.sqlite3",
            log_file=temporary_path / "eval.log",
            app_version="eval",
            mock_delay_ms=0,
            mock_failure_rate=0,
            mock_failure_kind="unavailable",
        )
        configure_logging(settings.log_file)
        try:
            storage = SQLiteStorage(settings.db_path)
            orchestrator = AIOrchestrator(
                LLMGateway(create_provider(settings), storage, settings),
                settings,
            )
            results = []
            for case in cases:
                expected = SyllabusExtraction.model_validate(
                    {
                        **case["expected"],
                        "completeness": case.get("completeness", "complete"),
                        "missing_information": case.get("missing_information", []),
                    }
                )
                passed = 0
                errors = []
                for repetition in range(repeats):
                    try:
                        actual = orchestrator.extract(
                            ProviderRequest(
                                request_id=f"eval-{case['case_id']}-{repetition + 1}",
                                source_text=case["source_text"],
                                case_id=case["case_id"],
                                model=settings.llm_model,
                            )
                        )
                        if actual == expected:
                            passed += 1
                        else:
                            errors.append("result_mismatch")
                    except AppError as exc:
                        errors.append(exc.kind)
                results.append(
                    {
                        "case_id": case["case_id"],
                        "kind": case.get("kind", "normal"),
                        "repetitions": repeats,
                        "passed": passed,
                        "failures": errors,
                    }
                )
        finally:
            logger = logging.getLogger("smart_syllabus")
            for handler in logger.handlers[:]:
                logger.removeHandler(handler)
                handler.close()
    kinds: dict[str, dict[str, int]] = {}
    for result in results:
        summary = kinds.setdefault(result["kind"], {"passed": 0, "total": 0})
        summary["passed"] += result["passed"]
        summary["total"] += result["repetitions"]
    return {
        "label": (
            f"{settings.llm_model}-v1-{now.date().isoformat()}"
            + (f"-{run_suffix}" if run_suffix else "")
        ),
        "model": settings.llm_model,
        "prompt_template_version": "v1",
        "run_date": now.isoformat(),
        "repetitions_per_case": repeats,
        "summary_by_kind": kinds,
        "cases": results,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--initial", action="store_true")
    args = parser.parse_args()
    report = run(
        case_ids={"intro-course", "project-course"} if args.initial else None,
        run_suffix="initial" if args.initial else None,
    )
    destination = ROOT / "eval" / "runs" / f"{report['label']}.json"
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(destination)

"""Verify benchmark questions, evidence quotes, metrics and benchmark/run.py."""

import importlib.util
import io
import json
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from datetime import date
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.test import SimpleTestCase

from app.rag.corpus import load_registry
from app.rag.evaluation import (
    compute_metrics,
    count_quotes,
    recall_at_k,
    reciprocal_rank,
)

ROOT = Path(settings.BASE_DIR)
QUESTIONS = ROOT / "benchmark" / "questions.jsonl"
REFUSAL = "В документах нет этой информации"


def load_run_module():
    """Import benchmark/run.py, which is a script outside the app package.

    Returns:
        The loaded module object.
    """
    spec = importlib.util.spec_from_file_location(
        "benchmark_run", ROOT / "benchmark" / "run.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read_questions() -> list[dict]:
    """Read all benchmark questions.

    Returns:
        Question objects in file order.
    """
    lines = QUESTIONS.read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def record(qtype: str, relevant: list[str], retrieved: list[str], **extra) -> dict:
    """Build a result record for metric tests.

    Args:
        qtype: ``regular`` or ``trap``.
        relevant: Relevant document IDs.
        retrieved: Retrieved document IDs in rank order.
        **extra: Answer fields such as ``refused`` or ``verdict``.

    Returns:
        A record in the benchmark result format.
    """
    return {
        "type": qtype,
        "relevant_ids": relevant,
        "retrieved": [{"doc_id": d, "score": 1.0} for d in retrieved],
        "refused": extra.get("refused"),
        "verdict": extra.get("verdict"),
    }


class QuestionFileTests(SimpleTestCase):
    """benchmark/questions.jsonl follows the KT2 format."""

    def test_composition_and_fields(self):
        """15 questions: 10 regular with ≥3 known relevant IDs and 5 traps."""
        questions = read_questions()
        known = {e["id"] for e in load_registry()}
        self.assertEqual(
            [q["id"] for q in questions], [f"Q{i:02d}" for i in range(1, 16)]
        )
        self.assertEqual(sum(q["type"] == "regular" for q in questions), 10)
        self.assertEqual(sum(q["type"] == "trap" for q in questions), 5)
        for q in questions:
            with self.subTest(q["id"]):
                self.assertEqual(
                    set(q),
                    {"id", "question", "relevant_ids", "expected_answer", "type"},
                )
                self.assertTrue(q["question"].strip())
                if q["type"] == "regular":
                    self.assertGreaterEqual(len(set(q["relevant_ids"])), 3)
                    self.assertEqual(
                        len(set(q["relevant_ids"])), len(q["relevant_ids"])
                    )
                    self.assertLessEqual(set(q["relevant_ids"]), known)
                    self.assertNotEqual(q["expected_answer"], REFUSAL)
                else:
                    self.assertEqual(q["type"], "trap")
                    self.assertEqual(q["relevant_ids"], [])
                    self.assertEqual(q["expected_answer"], REFUSAL)

    def test_evidence_quotes_are_verbatim(self):
        """Every relevant document has a quote that occurs in its text."""
        files = {e["id"]: e["file"] for e in load_registry()}
        quotes = load_run_module().load_evidence()
        self.assertEqual(
            sum(len(q) for docs in quotes.values() for q in docs.values()), 47
        )
        for q in read_questions():
            if q["type"] != "regular":
                continue
            with self.subTest(q["id"]):
                self.assertEqual(set(quotes[q["id"]]), set(q["relevant_ids"]))
                for doc_id, doc_quotes in quotes[q["id"]].items():
                    path = ROOT / "data" / "corpus" / files[doc_id]
                    body = path.read_text(encoding="utf-8").split("\n---\n", 1)[1]
                    for quote in doc_quotes:
                        self.assertIn(quote, body, f"{doc_id}: {quote}")


class MetricTests(SimpleTestCase):
    """Recall@k, MRR@k, Accuracy and Correct Rejection Rate."""

    def test_recall_and_reciprocal_rank(self):
        """Only the first k retrieved documents count."""
        relevant = ["D01", "D02", "D03", "D04"]
        self.assertEqual(recall_at_k(["D09", "D02", "D01", "D03"], relevant, 3), 0.5)
        self.assertEqual(reciprocal_rank(["D09", "D02", "D01"], relevant, 3), 0.5)
        self.assertEqual(reciprocal_rank(["D09", "D08", "D07", "D01"], relevant, 3), 0)
        self.assertEqual(recall_at_k([], relevant, 3), 0)
        with self.assertRaises(ValueError):
            recall_at_k(["D01"], [], 3)

    def test_count_quotes(self):
        """A quote counts only in a fragment of its own document."""
        quotes = {"D01": ["полив редкий", "свет яркий"], "D02": ["тля"]}
        hits = [
            {"doc_id": "D01", "fragments": [{"text": "а"}, {"text": "полив редкий."}]},
            {"doc_id": "D03", "fragments": [{"text": "свет яркий, тля"}]},
        ]
        self.assertEqual(count_quotes(hits, quotes), {"found": 1, "total": 3})
        self.assertEqual(count_quotes([], {}), {"found": 0, "total": 0})

    def test_quote_totals(self):
        """Quotes are summed over regular questions; old records give None."""
        records = [
            {**record("regular", ["D01"], []), "quotes": {"found": 1, "total": 3}},
            {**record("regular", ["D01"], []), "quotes": {"found": 2, "total": 4}},
            record("trap", [], []),
        ]
        metrics = compute_metrics(records, k=3)
        self.assertEqual((metrics["quotes_found"], metrics["quotes_total"]), (3, 7))
        old = compute_metrics([record("regular", ["D01"], [])], k=3)
        self.assertIsNone(old["quotes_found"])
        self.assertIsNone(old["quotes_total"])

    def test_compute_metrics(self):
        """Regular questions give retrieval metrics, traps give CRR."""
        records = [
            record("regular", ["D01", "D02"], ["D01", "D02", "D05"], verdict="correct"),
            record("regular", ["D03", "D04"], ["D05", "D04"], verdict="partial"),
            record("trap", [], ["D01"], refused=True),
            record("trap", [], [], refused=False),
        ]
        metrics = compute_metrics(records, k=3)
        self.assertEqual(metrics["recall_at_3"], 0.75)
        self.assertEqual(metrics["mrr_at_3"], 0.75)
        self.assertEqual(metrics["accuracy"], 0.5)
        self.assertEqual(metrics["accuracy_labeled"], 2)
        self.assertEqual(metrics["correct_rejection_rate"], 0.5)
        self.assertEqual((metrics["regular_total"], metrics["trap_total"]), (2, 2))

    def test_unlabeled_and_retrieval_only_metrics_are_null(self):
        """Missing verdicts or refusals leave Accuracy and CRR undefined."""
        records = [
            record("regular", ["D01"], ["D01"], verdict="correct"),
            record("regular", ["D02"], ["D01"]),
            record("trap", [], []),
        ]
        metrics = compute_metrics(records, k=3)
        self.assertIsNone(metrics["accuracy"])
        self.assertEqual(metrics["accuracy_labeled"], 1)
        self.assertIsNone(metrics["correct_rejection_rate"])

    def test_invalid_verdict_is_rejected(self):
        """Only correct, partial, incorrect or null are allowed."""
        with self.assertRaises(ValueError):
            compute_metrics([record("regular", ["D01"], [], verdict="ok")], k=3)


class RunScriptTests(SimpleTestCase):
    """benchmark/run.py end to end with a temporary results directory."""

    def setUp(self):
        """Load the script module."""
        self.run = load_run_module()

    def call_main(self, *argv: str) -> tuple[int, str, str]:
        """Run main() and capture its output.

        Args:
            *argv: Command-line arguments.

        Returns:
            Exit code, standard output and standard error.
        """
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = self.run.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    @patch("app.assistant.services.complete")
    def test_retrieval_only_run_and_rescore(self, complete):
        """A run saves results and --score recomputes metrics after labeling."""
        with tempfile.TemporaryDirectory() as tmp:
            code, out, _ = self.call_main(
                "--retrieval-only", "--results-dir", tmp, "--date", "2026-11-17"
            )
            self.assertEqual(code, 0)
            path = Path(tmp) / "2026-11-17.json"
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["mode"], "retrieval-only")
            self.assertEqual((data["k"], data["bm25"]), (3, {"k1": 1.2, "b": 0.75}))
            self.assertEqual(len(data["questions"]), 15)
            first = data["questions"][0]
            self.assertLessEqual(len(first["retrieved"]), 3)
            self.assertEqual(set(first["retrieved"][0]), {"doc_id", "score"})
            self.assertIsNone(first["answer"])
            self.assertIsNone(first["verdict"])
            self.assertIsNone(data["metrics"]["correct_rejection_rate"])
            self.assertIn("Recall@3", out)
            self.assertIn("MRR@3", out)
            self.assertEqual(data["metrics"]["quotes_total"], 47)
            self.assertIn("Опорные цитаты", out)

            code, _, _ = self.call_main(
                "--retrieval-only", "--results-dir", tmp, "--date", "2026-11-17"
            )
            self.assertTrue((Path(tmp) / "2026-11-17-2.json").exists())

            for item in data["questions"]:
                item["verdict"] = "correct" if item["type"] == "regular" else None
            path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            code, out, _ = self.call_main("--score", str(path))
            self.assertEqual(code, 0)
            rescored = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(rescored["metrics"]["accuracy"], 1.0)
            self.assertIn("Accuracy", out)
            complete.assert_not_called()

    def test_score_rejects_bad_verdict(self):
        """An invalid manual label stops rescoring with an error."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.json"
            questions = [record("regular", ["D01"], ["D01"], verdict="да")]
            path.write_text(json.dumps({"k": 3, "questions": questions}), "utf-8")
            code, _, err = self.call_main("--score", str(path))
        self.assertEqual(code, 2)
        self.assertIn("verdict", err)

    def test_answer_question_format_detection(self):
        """Only {"answer", "sources", "refused"} enables the full mode."""
        valid = {"answer": "Да", "sources": [], "refused": False}
        self.assertTrue(self.run.is_valid_answer(valid))
        for bad in ({"answer": "Да", "sources": []}, {**valid, "refused": "no"}, None):
            with self.subTest(bad=bad):
                self.assertFalse(self.run.is_valid_answer(bad))

    def test_unconfigured_service_is_reported(self):
        """A question with matches requires a configured provider."""
        with self.settings(LLM_API_KEY=""):
            answerer, probe, reason = self.run.resolve_answerer("Монстера")
        self.assertIsNone(answerer)
        self.assertIsNone(probe)
        self.assertIn("LLMUnavailable", reason)

    def test_full_run_stops_when_probe_fails(self):
        """Without a working LLM the full run stops instead of falling back."""
        with tempfile.TemporaryDirectory() as tmp, self.settings(LLM_API_KEY=""):
            code, out, err = self.call_main("--results-dir", tmp)
            files = list(Path(tmp).iterdir())
        self.assertEqual(code, 3)
        self.assertEqual(files, [])
        self.assertIn("Q01", err)
        self.assertIn("LLMUnavailable", err)
        self.assertNotIn("retrieval-only", out)

    def test_llm_error_on_one_question_is_recorded(self):
        """LLMError on one question is saved and the run continues."""
        from app.assistant.llm import LLMError, LLMUnavailable

        def flaky(question: str) -> dict:
            if "монстер" in question:
                raise LLMUnavailable
            if "щитовк" in question:
                raise LLMError
            return {"answer": REFUSAL, "sources": [], "refused": True}

        ids = {"Q01", "Q11", "Q12", "Q13"}
        questions = [q for q in read_questions() if q["id"] in ids]
        records = self.run.run_benchmark(questions, answerer=flaky)
        by_id = {r["id"]: r for r in records}
        self.assertIsNone(by_id["Q01"]["error"])
        self.assertIn("LLMUnavailable", by_id["Q11"]["error"])
        self.assertIn("LLMError", by_id["Q12"]["error"])
        self.assertIsNone(by_id["Q11"]["refused"])
        metrics = compute_metrics(records, k=3)
        self.assertEqual(metrics["errors"], 2)
        self.assertAlmostEqual(metrics["correct_rejection_rate"], 1 / 3)

    def test_full_mode_records_answers(self):
        """A compatible answerer fills answer and refused fields."""

        def fake(question: str) -> dict:
            refused = "монстер" in question
            return {
                "answer": REFUSAL if refused else "Ответ",
                "sources": [],
                "refused": refused,
            }

        questions = [q for q in read_questions() if q["id"] in {"Q01", "Q11"}]
        probe = {"answer": "Проба", "sources": [{"doc_id": "D27"}], "refused": False}
        records = self.run.run_benchmark(
            questions, answerer=fake, prefetched={"Q01": probe}
        )
        self.assertEqual([r["refused"] for r in records], [False, True])
        self.assertEqual(records[0]["answer"], "Проба")
        self.assertEqual(records[0]["sources"], ["D27"])
        self.assertEqual(records[1]["sources"], [])
        with self.assertRaises(ValueError):
            self.run.run_benchmark(questions, answerer=lambda q: {"answer": "x"})

    def test_result_path_never_overwrites(self):
        """Existing result files get numeric suffixes."""
        with tempfile.TemporaryDirectory() as tmp:
            first = self.run.result_path(Path(tmp), date(2026, 11, 17))
            first.write_text("{}", encoding="utf-8")
            second = self.run.result_path(Path(tmp), date(2026, 11, 17))
        self.assertEqual(
            (first.name, second.name), ("2026-11-17.json", "2026-11-17-2.json")
        )

    @patch("app.assistant.services.complete")
    def test_full_benchmark_uses_integrated_service(self, complete):
        """Save 15 results from the integrated service with a deterministic model."""
        complete.return_value = {"answer": REFUSAL, "refused": True, "sources": []}
        llm = {"LLM_MODEL": "test-model", "LLM_BASE_URL": "https://llm.example/v1"}
        with tempfile.TemporaryDirectory() as tmp, self.settings(**llm):
            code, out, errors = self.call_main("--results-dir", tmp)
            self.assertEqual((code, errors), (0, ""))
            path = next(Path(tmp).glob("*.json"))
            data = json.loads(path.read_text(encoding="utf-8"))
            raw = path.read_text(encoding="utf-8")

        self.assertEqual(data["mode"], "full")
        self.assertEqual(data["model"], "test-model")
        self.assertEqual(data["base_url"], "https://llm.example/v1")
        self.assertNotIn("LLM_API_KEY", raw)
        self.assertEqual(len(data["questions"]), 15)
        for row in data["questions"]:
            self.assertEqual(row["answer"], REFUSAL)
            self.assertEqual((row["sources"], row["error"]), ([], None))
            self.assertLessEqual(len(row["retrieved"]), 3)
        self.assertEqual(data["metrics"]["correct_rejection_rate"], 1.0)
        self.assertEqual(data["metrics"]["errors"], 0)
        self.assertIn("Ошибок LLM: 0", out)
        questions_with_hits = sum(bool(row["retrieved"]) for row in data["questions"])
        self.assertEqual(complete.call_count, questions_with_hits)

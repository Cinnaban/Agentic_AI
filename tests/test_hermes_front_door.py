import json
import unittest
from unittest.mock import patch

from agents.company_detection_agent import CompanyDetectionAgent
from integrations import hermes_mcp_server as bridge
from integrations.messaging.message_router import MessageRouter
from memory.conversation_context import ConversationContext


class GenericCategoryTests(unittest.TestCase):
    def test_asset_class_words_are_not_company_names(self):
        for query in ("mutual funds", "ETFs", "the stocks", "exchange traded funds"):
            self.assertTrue(CompanyDetectionAgent._is_generic_category(query), query)

    def test_named_entities_are_kept(self):
        for query in ("Vanguard funds", "SPY", "Intel B770"):
            self.assertFalse(CompanyDetectionAgent._is_generic_category(query), query)


class CommandBridgeTests(unittest.TestCase):
    def test_help_and_unknown(self):
        self.assertIn("/portfolio", bridge.run_command("/help_rh", "1"))
        with self.assertRaises(ValueError):
            bridge.run_command("/shutdown", "1")

    def test_tools_listed(self):
        names = {tool["name"] for tool in bridge.TOOLS}
        self.assertEqual(names, {"research_question", "paper_trader_status"})


class ResearchBridgeTests(unittest.TestCase):
    def test_router_accepts_hermes_agent_but_not_unknown_sources_or_empty_text(self):
        router = MessageRouter(None)
        self.assertTrue(router.validate_message(router.normalize_message("hermes-agent", "Test question")))
        self.assertFalse(router.validate_message(router.normalize_message("hermes-agent", " ")))
        self.assertFalse(router.validate_message(router.normalize_message("unknown", "Test question")))

    def test_mcp_question_reaches_pipeline_with_original_source(self):
        class FakeHermes:
            def process_request(self, message, source, channel_id, user_id):
                self.request = (message, source)
                return {"status": "completed", "response": "Grounded research"}

        hermes = FakeHermes()
        with patch.object(bridge, "_get_router", return_value=MessageRouter(hermes)):
            with patch("orchestrator.direct_answer.DirectAnswerAgent.apply", side_effect=lambda q, r: r):
                self.assertEqual(bridge.call_tool("research_question", {"question": "Test question"}), "Grounded research")
        self.assertEqual(hermes.request, ("Test question", "hermes-agent"))

    def test_failed_pipeline_is_reported_as_mcp_error(self):
        class FakeHermes:
            def process_request(self, **kwargs):
                return {"status": "failed", "error": "Evidence unavailable"}

        with patch.object(bridge, "_get_router", return_value=MessageRouter(FakeHermes())):
            with self.assertRaisesRegex(RuntimeError, "Evidence unavailable"):
                bridge.call_tool("research_question", {"question": "Test question"})

    def test_failed_pipeline_sets_mcp_error_flag(self):
        class FakeHermes:
            def process_request(self, **kwargs):
                return {"status": "failed", "error": "Evidence unavailable"}

        with patch.object(bridge, "_get_router", return_value=MessageRouter(FakeHermes())):
            with patch.object(bridge, "_reply") as reply:
                bridge.handle({"id": 1, "method": "tools/call",
                               "params": {"name": "research_question", "arguments": {"question": "Test question"}}})
        self.assertTrue(reply.call_args.args[1]["isError"])
        self.assertIn("Evidence unavailable", reply.call_args.args[1]["content"][0]["text"])


class WatchdogClassTests(unittest.TestCase):
    def test_general_vs_company(self):
        for q in ("What's the latest on Pokemon?", "Explain the roll mass plays in physics", "FPS vs RTS gaming"):
            self.assertFalse(bridge._is_company_question(q), q)
        for q in ("Analyze AAPL", "Compare NVDA and AAPL", "Mutual Funds vs ETFs", "Evaluate SCHD"):
            self.assertTrue(bridge._is_company_question(q), q)


class FinancialReviewBridgeTests(unittest.TestCase):
    class FakeHermes:
        def __init__(self, result):
            self.result = result
            self.requests = []
            self.conversation_context = ConversationContext()

        def process_request(self, message, source, channel_id, user_id):
            key = self.conversation_context.make_key(source, channel_id, user_id)
            self.conversation_context.add_message(key, "user", message)
            self.requests.append((message, source, user_id))
            return self.result

    def run_review(self, result):
        hermes = self.FakeHermes(result)
        with patch.object(bridge, "_get_router", return_value=MessageRouter(hermes)):
            with patch("orchestrator.direct_answer.DirectAnswerAgent.apply", side_effect=lambda q, r: r):
                output = bridge.financial_research_review(" aapl ")
        self.assertEqual(hermes.conversation_context._contexts, {})
        self.assertEqual(hermes.requests[0][0], "Analyze the public company or ETF with ticker AAPL.")
        return output

    def test_completed_review_is_advisory_and_preserves_heuristic_source(self):
        result = {
            "status": "completed", "response": "A model-generated analysis.",
            "results": {"quality_review": {
                "approved": True, "issues": ["Missing evidence"], "confidence": 65,
                "review_source": "heuristic_fallback",
            }},
        }
        output = self.run_review(result)
        self.assertEqual(output["quality_review"]["review_source"], "heuristic_fallback")
        self.assertEqual(output["quality_review"]["issues"], ["Missing evidence"])
        self.assertEqual(output["analysis_status"], "available")
        self.assertEqual(output["analysis"], result["response"])
        self.assertIn("not the final answer", output["limitation"])

    def test_missing_invalid_or_rejected_review_does_not_expose_analysis(self):
        for quality, expected in (
            (None, "not_performed"),
            ({"approved": "false", "issues": []}, "unavailable"),
            ({"approved": False, "issues": ["Unsupported claim"]}, "available"),
        ):
            result = {"status": "completed", "response": "Unverified", "results": {}}
            if quality is not None:
                result["results"]["quality_review"] = quality
            with self.subTest(quality=quality):
                output = self.run_review(result)
                self.assertEqual(output["quality_review"]["status"], expected)
                self.assertNotIn("analysis", output)

    def test_partial_or_empty_result_does_not_expose_analysis(self):
        review = {"approved": True, "issues": []}
        for status, response in (("partial", "Incomplete"), ("completed", "")):
            with self.subTest(status=status):
                output = self.run_review({
                    "status": status, "response": response,
                    "results": {"quality_review": review},
                })
                self.assertNotEqual(output["analysis_status"], "available")
                self.assertNotIn("analysis", output)

    def test_failed_pipeline_surfaces_error_and_cleans_context(self):
        hermes = self.FakeHermes({"status": "failed", "error": "Source unavailable"})
        with patch.object(bridge, "_get_router", return_value=MessageRouter(hermes)):
            with self.assertRaisesRegex(RuntimeError, "Source unavailable"):
                bridge.financial_research_review("AAPL")
        self.assertEqual(hermes.conversation_context._contexts, {})

    def test_review_tool_rejects_non_tickers_and_other_tools(self):
        with self.assertRaises(ValueError):
            bridge.financial_research_review("AAPL; do something else")
        with self.assertRaises(ValueError):
            bridge.call_review_tool("paper_trader_status", {})

    def test_review_calls_use_separate_conversations(self):
        hermes = self.FakeHermes({"status": "completed", "results": {}})
        with patch.object(bridge, "_get_router", return_value=MessageRouter(hermes)):
            bridge.financial_research_review("AAPL")
            bridge.financial_research_review("AAPL")
        self.assertNotEqual(hermes.requests[0][2], hermes.requests[1][2])
        self.assertEqual(hermes.conversation_context._contexts, {})

    def test_mcp_call_returns_review_metadata(self):
        hermes = self.FakeHermes({
            "status": "completed",
            "results": {"quality_review": {"approved": False, "issues": ["Missing evidence"]}},
        })
        message = {"id": 1, "method": "tools/call",
                   "params": {"name": "financial_research_review", "arguments": {"symbol": "AAPL"}}}
        with patch.object(bridge, "_get_router", return_value=MessageRouter(hermes)):
            with patch.object(bridge, "_reply") as reply:
                bridge.handle(message, tools=bridge.REVIEW_TOOLS, tool_handler=bridge.call_review_tool)
        result = reply.call_args.args[1]
        self.assertFalse(result["isError"])
        self.assertEqual(json.loads(result["content"][0]["text"])["quality_review"]["issues"],
                         ["Missing evidence"])


class ArchiveStallTests(unittest.TestCase):
    def test_stalled_share_disables_archive_instead_of_hanging(self):
        import tempfile
        import threading
        import time
        from shared_storage.reference_archive import PublicReferenceArchive

        archive = PublicReferenceArchive(tempfile.mkdtemp())
        archive.IO_TIMEOUT_SECONDS = 0.2
        release = threading.Event()
        archive._get_page = lambda url: release.wait(5)
        started = time.time()
        self.assertIsNone(archive.get_page("https://example.com"))
        release.set()
        self.assertLess(time.time() - started, 2)
        self.assertFalse(archive._available)


if __name__ == "__main__":
    unittest.main()

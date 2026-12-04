import unittest
from unittest.mock import patch

from agents.company_detection_agent import CompanyDetectionAgent
from integrations import hermes_mcp_server as bridge
from integrations.messaging.message_router import MessageRouter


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

import ssl
import unittest
from unittest.mock import Mock, patch
from urllib.error import URLError

from launchpad.agents import Model, ResearchAgent, TransientModelError
from launchpad.spec import LaunchError


class ResearchTests(unittest.TestCase):
    def setUp(self):
        self.excerpts = {"README.md:1-4": "port 8000"}
        self.valid = {"findings": [{"source": "README.md:1-4", "fact": "The service listens on port 8000."}]}

    def test_twelve_results_get_one_targeted_correction(self):
        model = Mock()
        model.ask.side_effect = [{"findings": self.valid["findings"] * 12}, self.valid]
        agent = ResearchAgent(model)
        self.assertEqual(agent.collect(self.excerpts, ""), self.valid["findings"])
        self.assertFalse(agent.degraded)
        self.assertEqual(model.ask.call_count, 2)
        self.assertIn("at most SIX", model.ask.call_args_list[0].args[0])
        self.assertIn("research_too_many", model.ask.call_args_list[1].args[0])

    def test_two_unknown_citations_leave_only_raw_evidence(self):
        model = Mock()
        model.ask.return_value = {"findings": [{"source": "missing.md", "fact": "invented"}]}
        agent = ResearchAgent(model)
        self.assertEqual(agent.collect(self.excerpts, ""), [])
        self.assertTrue(agent.degraded)
        self.assertIn("research_unknown_source", model.ask.call_args_list[1].args[0])

    def test_tls_eof_is_transient_but_certificate_verification_is_not(self):
        model = Model({"LAUNCHPAD_MODEL_URL": "http://127.0.0.1:9/chat", "LAUNCHPAD_MODEL": "test"})
        for err, expected in ((ssl.SSLEOFError(), TransientModelError), (ssl.SSLCertVerificationError(), LaunchError)):
            opener = Mock()
            opener.open.side_effect = URLError(err)
            with patch("launchpad.agents.urllib.request.build_opener", return_value=opener), self.assertRaises(expected) as result:
                model.ask("role", "objective", {})
            self.assertIs(type(result.exception), expected)


if __name__ == "__main__":
    unittest.main()

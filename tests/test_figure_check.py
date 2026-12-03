"""
test_figure_check.py
====================
The optimizer may not invent numbers: config/figure_check.py, and how the workflow uses it
(retry with a critique, prefer a clean draft, report what's left).
"""
import os
import sys
import unittest

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from config.figure_check import unverified_figures
from models import workflow

ORIGINAL = """
name: Jane Doe
contact:
  phone: "+91 98765 43210"
summary: Backend engineer
experience:
  - company: Acme
    role: SDE Intern
    period: Jan 2023 - Jun 2023
    achievements:
      - Cut report generation time by 30% for 1,200 daily users
      - Built REST APIs with FastAPI on AWS S3 and EC2
education:
  - institution: IIT
    period: 2020 - 2024
    cgpa: "8.7"
"""


def draft(*bullets, summary="Backend engineer"):
    lines = "\n".join(f"      - {b}" for b in bullets)
    return f"""
name: Jane Doe
summary: {summary}
experience:
  - company: Acme
    role: SDE Intern
    period: Jan 2023 - Jun 2023
    achievements:
{lines}
education:
  - institution: IIT
    period: 2020 - 2024
    cgpa: "8.7"
technical_skills:
  languages: [Python 3.12, "C++17"]
"""


class TestUnverifiedFigures(unittest.TestCase):
    def test_numbers_from_the_resume_pass(self):
        d = draft("Reduced report generation time by 30% for 1,200 daily users of the reporting tool")
        self.assertEqual(unverified_figures(d, ORIGINAL), [])

    def test_invented_metrics_are_caught(self):
        d = draft("Architected 5 microservices, reducing API latency by 40% and handling 10K+ requests/second")
        self.assertEqual(unverified_figures(d, ORIGINAL), ["5", "40%", "10K"])

    def test_invented_figure_in_the_summary_is_caught(self):
        d = draft("Built REST APIs", summary="Engineer with 3 years of experience")
        self.assertEqual(unverified_figures(d, ORIGINAL), ["3"])

    def test_profile_pool_numbers_count_as_the_candidates_own(self):
        d = draft("Won 2nd place among 150 teams at HackX")
        pool = "PROFILE POOL\n- [hackathon] Placed second of 150 teams at HackX 2025"
        self.assertEqual(unverified_figures(d, ORIGINAL), ["150"])
        self.assertEqual(unverified_figures(d, ORIGINAL, [pool]), [])

    def test_names_with_digits_are_not_figures(self):
        d = draft("Deployed on AWS S3 and EC2 with OAuth2 and a 3D viewer, supporting Web3 wallets and 2FA, 24/7")
        self.assertEqual(unverified_figures(d, ORIGINAL), [])

    def test_restored_and_listed_sections_are_not_checked(self):
        # Education, dates, contact and skills hold facts kept elsewhere or names, not claims
        self.assertEqual(unverified_figures(draft("Built REST APIs"), ORIGINAL), [])

    def test_equivalent_spellings_match(self):
        original = ORIGINAL.replace("1,200 daily users", "10,000 daily users")
        self.assertEqual(unverified_figures(draft("Served 10K daily users"), original), [])
        self.assertEqual(unverified_figures(draft("Served 10000 daily users"), original), [])

    def test_each_figure_reported_once(self):
        d = draft("Improved speed by 50%", "Also improved memory by 50%")
        self.assertEqual(unverified_figures(d, ORIGINAL), ["50%"])

    def test_unparseable_draft_is_checked_as_text(self):
        self.assertEqual(unverified_figures("Grew revenue 45%: [unclosed", ORIGINAL), ["45%"])


class TestWorkflowUsesTheCheck(unittest.TestCase):
    def _guard(self, bullet, addons=""):
        return workflow.node_factual_guardrails({
            "original_resume_yaml": ORIGINAL, "current_resume_yaml": draft(bullet),
            "addons": addons, "critique_notes": [],
        })

    def test_clean_draft_passes(self):
        out = self._guard("Cut report generation time by 30%")
        self.assertTrue(out["figures_passed"])
        self.assertEqual(out["critique_notes"], [])

    def test_invented_figure_fails_with_a_critique_naming_it(self):
        out = self._guard("Cut latency by 45%")
        self.assertFalse(out["figures_passed"])
        self.assertEqual(out["unverified_figures"], ["45%"])
        self.assertIn("45%", out["critique_notes"][0])
        self.assertIn("Remove every one", out["critique_notes"][0])

    def test_router_retries_a_draft_with_invented_figures(self):
        state = {"page_budget_passed": True, "ats_score_passed": True, "figures_passed": False,
                 "iteration_count": 0, "max_retries": 2}
        self.assertEqual(workflow.should_continue(state), "draft")
        self.assertEqual(workflow.should_continue({**state, "iteration_count": 2}), "finalize")

    def test_clean_draft_beats_a_higher_scoring_one_with_invented_figures(self):
        state = {"selected_template": "jakes_resume", "target_page_count": 2, "score_history": [
            {"score": 90, "yaml": "name: dirty", "page_count": 1, "unverified_figures": ["40%"]},
            {"score": 70, "yaml": "name: clean", "page_count": 1, "unverified_figures": []},
        ]}
        self.assertEqual(workflow._best_candidate(state)["yaml"], "name: clean")

    def test_finalize_reports_figures_left_in_the_chosen_draft(self):
        state = {
            "selected_template": "jakes_resume", "target_page_count": 2,
            "original_resume_yaml": ORIGINAL, "parsed_jd": {"job_title": "E", "skills": [], "job_description": "d"},
            "page_budget_passed": True, "ats_score_passed": True, "figures_passed": False,
            "original_ats_score": 60.0,
            "score_history": [{"score": 80, "yaml": draft("Cut latency by 45%"), "latex": "tex",
                               "page_count": 1, "details": {}, "unverified_figures": ["45%"]}],
        }
        out = workflow.node_finalize(state)
        self.assertFalse(out["is_satisfactory"])
        self.assertEqual(out["unverified_figures"], ["45%"])
        self.assertTrue(any("Check these figures" in s and "45%" in s for s in out["improvements_made"]))


if __name__ == "__main__":
    unittest.main()

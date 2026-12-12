import base64
import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import fall_2027 as fall
import watcher


def posting(title, number=1, body="", **fields):
    return {
        "title": title, "company": "Example", "location": "Seattle, WA",
        "id": str(number), "url": f"https://boards.greenhouse.io/example/jobs/{number}",
        "content": body, **fields,
    }


class FallPrivateConfigTests(unittest.TestCase):
    def test_fall_secret_only_overlays_fall_settings(self):
        public = {"fall_2027": {"enabled": False}, "filters": {"years": [2027]}}
        private = {"profile": {"gpa": 3.3}}
        overlay = {"fall_2027": {"enabled": True, "candidate": {"gpa": 3.4}},
                   "profile": {"gpa": 4.0}, "filters": {"years": [2028]}}
        encoded = base64.b64encode(json.dumps(overlay).encode()).decode()
        with patch.dict(os.environ, {"FALL_PRIVATE_CONFIG_B64": encoded}), patch.object(
                watcher, "load_json", side_effect=[public, private]):
            settings = watcher.load_config()
        self.assertEqual(settings["profile"], private["profile"])
        self.assertEqual(settings["filters"], public["filters"])
        self.assertEqual(settings["fall_2027"], overlay["fall_2027"])

    def test_invalid_fall_secret_keeps_existing_settings(self):
        public = {"fall_2027": {"enabled": False}}
        private = {"profile": {"gpa": 3.3}}
        with patch.dict(os.environ, {"FALL_PRIVATE_CONFIG_B64": "invalid!"}), patch.object(
                watcher, "load_json", side_effect=[public, private]):
            self.assertEqual(watcher.load_config(), public | private)


class FallTermTests(unittest.TestCase):
    def test_clear_terms(self):
        for title, body, mixed in [
            ("Firmware Co-op — Autumn 2027", "", False),
            ("2027 Fall Software Intern", "", False),
            ("Software Intern, Summer/Fall 2027", "", True),
            ("Software Intern, Summer 2027 or Fall 2027", "", True),
            ("Firmware Off-Cycle Intern — September–December 2027", "", False),
            ("Software Intern", "Internship dates: 2027-08-23 to 2027-12-10.", False),
            ("Software Intern", "This internship starts September 2027 and lasts 12 weeks.", False),
            ("Software Intern", "Terms offered: Summer 2027 and Fall 2027.", True),
            ("Software Intern, Summer 2027", "This role is also available in Fall 2027.", True),
        ]:
            with self.subTest(title=title, body=body):
                self.assertEqual(fall.fall_term(posting(title, body=body))[1], mixed)

    def test_mixed_role_needs_a_legacy_cycle_term_to_reach_the_legacy_stream(self):
        next_summer = fall.fall_term(posting("Firmware Intern, Fall 2027 or Summer 2028"))
        self.assertFalse(fall.has_legacy_term(next_summer, ["2027"]))
        self.assertTrue(fall.has_legacy_term(next_summer, ["2027", "2028"]))

    def test_ambiguous_and_recruiting_terms(self):
        for title, body in [
            ("Software Engineering Intern 2027", ""),
            ("Fall Recruiting 2027 — Summer 2028 Software Intern", ""),
            ("Software Intern, Summer 2027", "We recruit in fall 2027."),
            ("Software Intern, Summer 2027", "The fall 2027 internship has a separate posting."),
            ("Software Intern", "Applications open August through November 2027."),
            ("Software Intern", "Applications for the Fall 2027 internship open soon."),
            ("Software Intern", "We also run a fall 2027 career fair."),
            ("Software Intern, Fall 2026", ""),
            ("Software Intern, Fall 2027", "Not available for fall 2027."),
        ]:
            with self.subTest(title=title, body=body):
                self.assertIsNone(fall.fall_term(posting(title, body=body)))


class FallIntegrationTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = str(Path(folder) / "state.json")
        self.config = json.loads(Path("config.json").read_text(encoding="utf-8"))
        self.config["firms"] = [
            {"name": "Board", "ats": "greenhouse"},
            {"name": "Tracker", "ats": "github_md"},
        ]
        self.config["source_policy"] = {}
        self.config["fall_2027"]["enabled"] = True
        self.config["fall_2027"]["candidate"] = {
            "gpa": 3.4, "us_citizen": True, "graduation_month": "2028-12",
            "graduation_years_considered_relevant": [2028],
        }
        self.jobs = []
        self.tracker = []
        self.enterContext(patch.dict(os.environ, {"DIGEST_MODE": "0", "GITHUB_STEP_SUMMARY": ""}))
        self.enterContext(patch.multiple(watcher, SEEN_FILE=self.path,
                                         write_open_roles=lambda _: None,
                                         write_top_picks=lambda _: None))
        self.enterContext(patch.object(watcher, "load_config", return_value=self.config))
        self.enterContext(patch.dict(watcher.FETCHERS, {
            "greenhouse": lambda _: copy.deepcopy(self.jobs),
            "github_md": lambda _: copy.deepcopy(self.tracker),
        }))
        self.enterContext(patch.object(watcher.time, "sleep"))
        # Represents a pre-Fall warm legacy state with a pending legacy message.
        self.legacy = ("[Internship Watcher] 1 newly discovered role(s)", "<p>existing</p>")
        watcher.stage_state({"source::board": {"warmed": True},
                             "source::tracker": {"warmed": True}}, [self.legacy])

    def test_separate_digests_and_recovery_with_legacy_history(self):
        self.jobs = [
            posting("Software Engineer Intern — Summer 2027", 10),
            posting("Firmware Co-op — Fall 2027", 20, "Embedded Linux; $45/hour."),
            posting("Software Engineer Intern — Summer/Fall 2027", 30, "Backend infrastructure."),
        ]
        previous_state = watcher.load_seen_state()
        key = watcher.canonical_job_key("Board", self.jobs[2])
        previous_state[key] = {"title": self.jobs[2]["title"], "url": self.jobs[2]["url"]}
        watcher.save_json(self.path, previous_state)
        watcher.stage_watcher()
        staged = watcher.load_seen_state()
        queue = watcher.pending_mail(staged)
        self.assertEqual(queue[0], watcher.pending_mail(previous_state)[0])
        self.assertEqual(len(queue), 3)
        self.assertIn("Summer 2027", queue[1]["html"])
        self.assertNotIn("Firmware", queue[1]["html"])
        self.assertEqual(queue[2]["subject"], fall.SUBJECT)
        for text in ("Firmware", "Summer/Fall 2027", "$45/hour", "Manual applications",
                     "availability is unconfirmed", "/jobs/20"):
            self.assertIn(text, queue[2]["html"])
        self.assertNotIn("Summer 2027", queue[2]["html"])
        self.assertIn(key, staged[fall.STATE_KEY])
        self.assertNotIn(watcher.canonical_job_key("Board", self.jobs[1]), staged)
        watcher.stage_watcher()
        self.assertEqual(watcher.pending_mail(watcher.load_seen_state()), queue)
        with patch.object(watcher, "send_email") as send:
            watcher.deliver_pending_mail()
            self.assertEqual([call.args[0] for call in send.call_args_list],
                             [item["subject"] for item in queue])
        watcher.stage_watcher()
        self.assertEqual(watcher.pending_mail(watcher.load_seen_state()), [])

    def test_disabled_fall_preserves_legacy_email(self):
        self.jobs = [posting("Software Engineer Intern — Summer 2027", 4)]
        previous = watcher.load_seen_state()
        watcher.stage_watcher()
        enabled = watcher.load_seen_state()
        watcher.save_json(self.path, previous)
        self.config["fall_2027"]["enabled"] = False
        watcher.stage_watcher()
        self.assertEqual(enabled, watcher.load_seen_state())

    def test_no_empty_digest_and_tracker_only_fall_is_unverified(self):
        self.tracker = [posting("Firmware Co-op Fall 2027", 10)]
        self.jobs = [
            posting("Software Intern 2027", 4, "Fall 2027 recruiting fair."),
            posting("Help Desk Intern Fall 2027", 5, "$60/hour"),
            posting("Embedded Intern Fall 2027", 6, "Minimum GPA 3.5. $50/hour."),
            posting("Embedded Intern Fall 2027", 7, "Portfolio required."),
            posting("Firmware Co-op Fall 2027", 8, "Graduation between May 2027 and August 2028."),
        ]
        watcher.stage_watcher()
        self.assertNotIn(fall.SUBJECT, [item["subject"] for item in watcher.load_seen_state()[watcher.OUTBOX_KEY]])

    def test_workday_detail_routes_dated_coop_out_of_legacy_email(self):
        self.config["firms"][0] = dict(
            name="Board", ats="workday", host="example.wd1.myworkdayjobs.com",
            tenant="example", site="External")
        job = posting("Firmware Engineering Co-op", 13)
        job.update(id="/job/Seattle/Firmware-Engineering-Co-op_R13",
                   url="https://example.wd1.myworkdayjobs.com/en-US/External/job/Seattle/Firmware-Engineering-Co-op_R13")
        with patch.dict(watcher.FETCHERS, {"workday": lambda _: [job]}), patch.object(
                watcher, "_workday_job_description",
                return_value=("Co-op dates: September through December 2027. Embedded Linux.", "Seattle, WA")):
            watcher.stage_watcher()
        queue = watcher.pending_mail(watcher.load_seen_state())
        self.assertEqual([item["subject"] for item in queue], [self.legacy[0], fall.SUBJECT])
        self.assertIn("September through December 2027", queue[1]["html"])
        self.assertNotIn(watcher.canonical_job_key("Board", job), watcher.load_seen_state())

    def test_pay_priority_and_unknown_pay(self):
        self.jobs = [
            posting("FPGA Intern Autumn 2027", 1, "RTL and SystemVerilog."),
            posting("Backend Intern Fall 2027", 2, "$40/hour"),
            posting("Firmware Intern Fall 2027", 3, "$50/hour"),
            posting("Robotics Intern Fall 2027", 4, "$32/hour"),
        ]
        watcher.stage_watcher()
        html = next(item["html"] for item in watcher.pending_mail(watcher.load_seen_state())
                    if item["subject"] == fall.SUBJECT)
        positions = [html.index(title) for title in ("Firmware", "Backend", "FPGA")]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("Not published in source", html)
        self.assertIn("$32/hour", html)


if __name__ == "__main__":
    unittest.main()

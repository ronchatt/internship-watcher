import contextlib
import datetime as dt
import io
import json
import os
import tempfile
import unittest
from email.utils import format_datetime
from pathlib import Path
from unittest.mock import patch

import watcher


def response(status, payload=None, retry_after=None):
    r = watcher.requests.Response()
    r.status_code = status
    r.url = 'https://example.invalid/board'
    if retry_after is not None:
        r.headers['Retry-After'] = retry_after
    r._content = json.dumps(payload or {}).encode()
    return r


class WorkdayReliability(unittest.TestCase):
    FIRM = dict(name='Example', host='example.invalid', tenant='example', site='board')
    OK = {'jobPostings': [{'externalPath': '/job/Dev-Intern_R1',
                           'title': 'Software Engineering Intern'}], 'total': 1}

    def test_429_then_success_waits_retry_after(self):
        with patch.object(watcher.requests, 'post', side_effect=[
                response(429, retry_after='4'), response(200, self.OK)]) as post, \
                patch.object(watcher.time, 'sleep') as sleep:
            self.assertEqual(len(watcher.fetch_workday(self.FIRM)), 1)
            sleep.assert_called_once_with(4)
            self.assertEqual(post.call_count, 2)
            self.assertEqual(post.call_args_list[0], post.call_args_list[1])

    def test_long_retry_after_and_forbidden_do_not_retry(self):
        for r in (response(429, retry_after='120'), response(403, retry_after='2')):
            with self.subTest(status=r.status_code), \
                    patch.object(watcher.requests, 'post', return_value=r) as post, \
                    patch.object(watcher.time, 'sleep') as sleep:
                with self.assertRaises(watcher.requests.HTTPError):
                    watcher.fetch_workday(self.FIRM)
                self.assertEqual(post.call_count, 1)
                sleep.assert_not_called()

    def test_one_retry_budget_per_board(self):
        page = dict(self.OK, total=21)
        with patch.object(watcher.requests, 'post', side_effect=[
                response(429), response(200, page), response(429)]) as post, \
                patch.object(watcher.time, 'sleep') as sleep:
            with self.assertRaises(watcher.requests.HTTPError):
                watcher.fetch_workday(self.FIRM)
            self.assertEqual(post.call_count, 3)
            sleep.assert_called_once_with(2)

    def test_http_date_retry_after(self):
        now = dt.datetime(2026, 12, 4, tzinfo=dt.timezone.utc)
        header = format_datetime(now + dt.timedelta(seconds=6), usegmt=True)
        self.assertEqual(watcher._workday_retry_seconds(response(429, retry_after=header),
                                                         now=now.timestamp()), 6)
        self.assertIsNone(watcher._workday_retry_seconds(response(429, retry_after='bad')))

    def test_status_ok_with_invalid_schema_is_unhealthy(self):
        with patch.object(watcher.requests, 'post', return_value=response(200, {'error': 'unexpected'})):
            with self.assertRaisesRegex(ValueError, 'schema'):
                watcher.fetch_workday(self.FIRM)

    def test_rate_limited_optional_detail_does_not_keep_polling(self):
        page = {'jobPostings': [{'title': 'Internship', 'externalPath': '/job/Intern_R1'}],
                'total': 21}
        with patch.object(watcher.requests, 'post', return_value=response(200, page)) as post, \
                patch.object(watcher.requests, 'get', return_value=response(429, retry_after='120')) as get:
            with self.assertRaises(watcher.requests.HTTPError):
                watcher.fetch_workday(self.FIRM)
            self.assertEqual(post.call_count, 1)
            self.assertEqual(get.call_count, 1)


class SweepReliability(unittest.TestCase):
    def test_budget_keeps_priority_tracker_and_only_healthy_source_state(self):
        job = dict(id='1', title='Software Engineering Intern', location='Atlanta, GA',
                   url='https://example.invalid/roles/1', bypass_filters=True)
        config = {'firms': [{'name': 'Slow', 'ats': 'workday'},
                            {'name': 'Ordinary', 'ats': 'workday'},
                            {'name': 'Priority Tracker', 'ats': 'github_md'}],
                  'source_policy': {'must_cover': ['Slow', 'Priority Tracker']}}
        calls = []
        t = 0
        def tracker(_):
            calls.append('tracker')
            return [job.copy()]
        def workday(firm):
            nonlocal t
            calls.append(firm['name'])
            t = 500
            raise ConnectionError('provider blocked')
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            test_output = io.StringIO()
            with contextlib.redirect_stdout(test_output), patch.dict(os.environ, {
                    'DIGEST_MODE': '0', 'RUN_BUDGET_SECONDS': '120', 'GITHUB_ACTIONS': 'true',
                    'GITHUB_STEP_SUMMARY': str(tmp / 'summary.md')}), \
                    patch.object(watcher, 'SEEN_FILE', str(tmp / 'seen.json')), \
                    patch.object(watcher, 'load_config', return_value=config), \
                    patch.dict(watcher.FETCHERS, {'workday': workday, 'github_md': tracker}), \
                    patch.object(watcher.time, 'time', side_effect=lambda: t), \
                    patch.object(watcher.time, 'sleep'), \
                    patch.object(watcher, 'write_open_roles') as report, \
                    patch.object(watcher, 'write_top_picks') as picks, \
                    patch.object(watcher, 'send_email') as mail:
                watcher.main()
            self.assertEqual(calls, ['tracker', 'Slow'])
            report.assert_not_called()
            picks.assert_not_called()
            mail.assert_not_called()
            self.assertIn(watcher.SOURCE_PREFIX + 'priority tracker', (tmp / 'seen.json').read_text())
            self.assertIn('Priority Tracker: healthy (1 raw jobs)', (tmp / 'summary.md').read_text())
            self.assertIn('::warning title=Partial internship coverage', test_output.getvalue())


if __name__ == '__main__':
    unittest.main()

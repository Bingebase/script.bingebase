import os
import sys
import unittest
from urllib.error import HTTPError

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import kodi_stubs

kodi_stubs.install()

from resources.lib import api  # noqa: E402


class ApiCase(unittest.TestCase):
    """urlopen and the backoff sleep replaced, a token set."""

    def setUp(self):
        kodi_stubs.SETTINGS.clear()
        kodi_stubs.SETTINGS.update(access_token='token')
        self.calls = 0
        self.sleeps = []
        self._urlopen = api.urlopen
        self._sleep = api.time.sleep
        api.time.sleep = self.sleeps.append

    def tearDown(self):
        api.urlopen = self._urlopen
        api.time.sleep = self._sleep

    def fail_with(self, code):
        def urlopen(req, timeout=None):
            self.calls += 1
            raise HTTPError(req.full_url, code, 'error', {}, None)
        api.urlopen = urlopen


class RetryTest(ApiCase):
    """BingebaseAPI._request: which failures are sent again at once."""

    def test_a_524_is_not_sent_again_at_once(self):
        # Cloudflare stopped waiting; Bingebase may still be working on the
        # import, so a resend would run beside it.
        self.fail_with(524)

        with self.assertRaises(HTTPError) as raised:
            api.BingebaseAPI().import_history([{'title': 'Heat'}], [])

        self.assertEqual(raised.exception.code, 524)
        self.assertEqual(self.calls, 1)
        self.assertEqual(self.sleeps, [])

    def test_other_server_errors_are_still_retried_with_backoff(self):
        self.fail_with(503)

        with self.assertRaises(HTTPError):
            api.BingebaseAPI().import_history([{'title': 'Heat'}], [])

        self.assertEqual(self.calls, api.MAX_ATTEMPTS)
        self.assertEqual(self.sleeps, [2, 5])

    def test_a_client_error_is_not_retried(self):
        self.fail_with(413)

        with self.assertRaises(HTTPError):
            api.BingebaseAPI().import_history([{'title': 'Heat'}], [])

        self.assertEqual(self.calls, 1)


class ImportStatusTest(ApiCase):
    """BingebaseAPI.import_status: one try, None on any failure."""

    def test_reads_the_status_of_a_batch_with_the_token(self):
        seen = []

        class Answer:
            def read(self):
                return b'{"state": "done", "unmatched": {"movies": 1, "episodes": 0}}'

        def urlopen(req, timeout=None):
            seen.append((req.full_url, req.get_header('Authorization'), timeout))
            return Answer()
        api.urlopen = urlopen

        self.assertEqual(api.BingebaseAPI().import_status('kodi-1/2')['state'], 'done')
        self.assertEqual(seen, [(api.BASE_URL + '/api/v1/kodi/import/kodi-1%2F2', 'Bearer token', api.STATUS_TIMEOUT)])

    def test_a_failure_is_none_and_not_retried(self):
        self.fail_with(503)

        self.assertIsNone(api.BingebaseAPI().import_status('kodi-1'))
        self.assertEqual(self.calls, 1)
        self.assertEqual(self.sleeps, [])


if __name__ == '__main__':
    unittest.main()

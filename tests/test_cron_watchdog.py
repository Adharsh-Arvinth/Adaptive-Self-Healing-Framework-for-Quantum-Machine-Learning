import unittest
from unittest.mock import patch
from scripts import cron_watchdog as w


class WatchdogTests(unittest.TestCase):
    @patch.object(w, "healthy", return_value=True)
    @patch.object(w, "request")
    def test_enabled_job_is_not_modified(self, req, health):
        req.return_value = {"jobDetails": {"url": w.HEALTH_URL, "enabled": True}}
        w.recover("test-key")
        self.assertEqual(req.call_count, 1)

    @patch.object(w, "healthy", return_value=True)
    @patch.object(w, "request")
    def test_disabled_job_is_restored_and_verified(self, req, health):
        req.side_effect = [
            {"jobDetails": {"url": w.HEALTH_URL, "enabled": False}}, {},
            {"jobDetails": {"enabled": True}}]
        w.recover("test-key")
        req.assert_any_call(w.JOB_URL, "test-key", {"job": {"enabled": True}})
        self.assertEqual(req.call_count, 3)

    @patch.object(w, "healthy", return_value=False)
    @patch.object(w, "request")
    def test_outage_does_not_reenable_failing_job(self, req, health):
        req.return_value = {"jobDetails": {"url": w.HEALTH_URL, "enabled": False}}
        with self.assertRaises(RuntimeError):
            w.recover("test-key")
        self.assertEqual(req.call_count, 1)

    @patch.object(w, "request")
    def test_changed_target_is_not_modified(self, req):
        req.return_value = {"jobDetails": {"url": "https://other.example", "enabled": False}}
        with self.assertRaises(RuntimeError):
            w.recover("test-key")
        self.assertEqual(req.call_count, 1)

    @patch.object(w.time, "sleep")
    @patch.object(w, "request")
    def test_transient_503_is_retried(self, req, sleep):
        req.side_effect = [w.urllib.error.HTTPError(w.HEALTH_URL, 503, "Unavailable", {}, None),
                           {"status": "ok"}]
        self.assertTrue(w.healthy())
        sleep.assert_called_once_with(30)


if __name__ == "__main__":
    unittest.main()

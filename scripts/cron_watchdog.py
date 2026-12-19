"""Recover the QML keep-alive job after the backend becomes healthy."""
import json
import os
import time
import urllib.error
import urllib.request

HEALTH_URL = "https://qml-backend-nczx.onrender.com/health"
JOB_URL = "https://api.cron-job.org/jobs/8781394"


def request(url, key=None, payload=None):
    headers = {"Accept": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="PATCH" if payload is not None else "GET")
    with urllib.request.urlopen(req, timeout=45) as response:
        return json.loads(response.read(65536))


def healthy():
    # Keep retrying immediate 503 responses as well as slow cold starts.
    for attempt in range(6):
        try:
            if request(HEALTH_URL).get("status") == "ok":
                return True
        except (urllib.error.URLError, TimeoutError, ValueError, OSError):
            pass
        if attempt < 5:
            time.sleep(30)
    return False


def recover(key):
    if not key:
        raise RuntimeError("Set the CRON_JOB_API_KEY repository secret first")
    details = request(JOB_URL, key)["jobDetails"]
    # Never mutate another job if its target has been changed.
    if details.get("url") != HEALTH_URL:
        raise RuntimeError("Cron target changed; refusing to modify the job")
    if not healthy():
        raise RuntimeError("Backend remains unavailable; leaving cron state unchanged")
    if details.get("enabled") is True:
        print("Backend healthy; cron job already enabled")
        return
    request(JOB_URL, key, {"job": {"enabled": True}})
    if request(JOB_URL, key)["jobDetails"].get("enabled") is not True:
        raise RuntimeError("Cron re-enable verification failed")
    print("Backend healthy; cron job re-enabled and verified")


if __name__ == "__main__":
    try:
        recover(os.environ.get("CRON_JOB_API_KEY", ""))
    except Exception:
        # Do not dump API response bodies or credentials into public CI logs.
        raise SystemExit("Watchdog failed; check secret, API quota, job target, and backend availability")

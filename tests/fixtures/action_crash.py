"""Crashes on purpose: the failing case of the GitHub Action self-test in CI."""

import os

DATABASE_URL = os.environ["OPSPILOT_SELFTEST_UNSET"]

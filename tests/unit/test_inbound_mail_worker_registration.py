"""A freshly spawned Celery process must have the built-in inbound mail handlers."""

import subprocess
import sys

import pytest

pytestmark = pytest.mark.unit


def test_celery_import_registers_reply_handler_in_fresh_process():
    script = """
import specivo.tasks
from specivo.services.inbound_mail.registry import get_handler

assert get_handler("reply") is not None, "The reply handler is missing after importing the Celery app"
"""
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=30, check=False)

    assert result.returncode == 0, result.stderr

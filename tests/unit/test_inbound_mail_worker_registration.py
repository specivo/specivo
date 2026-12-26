"""Inbound mail handlers are available in Celery pool children."""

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


def _check_pool_child(start_method):
    from celery.concurrency.prefork import process_initializer
    from celery.signals import worker_process_init

    from specivo.services.channels.registry import get_channel
    from specivo.services.inbound_mail.registry import get_handler, handlers
    from specivo.tasks import celery_app

    inherited = get_handler("plugin_echo")
    assert (inherited is None) == (start_method == "spawn")
    process_initializer(celery_app, "inbound-mail-test")

    handler = get_handler("plugin_echo")
    assert handler is not None, "The plugin handler is missing after Celery pool initialization"
    assert get_handler("reply") is not None
    assert get_channel("email") is not None, "The e-mail channel is missing after Celery pool initialization"
    assert [entry.key for entry in handlers()].count("plugin_echo") == 1
    if start_method == "fork":
        assert handler is inherited
    worker_process_init.send(sender="inbound-mail-test")
    assert get_handler("plugin_echo") is handler


@pytest.mark.parametrize("start_method", ["spawn", "fork"])
def test_celery_pool_child_has_plugin_handlers(start_method, monkeypatch):
    if start_method == "fork" and sys.platform == "win32":
        pytest.skip("fork is unavailable on Windows")
    monkeypatch.setenv("INSTALLED_PLUGINS", '["tests.fixtures.inbound_mail_plugin.Plugin"]')
    script = """
import sys

import billiard
from celery.signals import worker_init

import specivo.tasks
from specivo.services.inbound_mail.registry import get_handler
from tests.unit.test_inbound_mail_worker_registration import _check_pool_child

worker_init.send(sender=None)
assert get_handler("plugin_echo") is not None, "The plugin handler is missing in the parent"

start_method = sys.argv[1]
billiard.set_start_method(start_method)
process = billiard.Process(target=_check_pool_child, args=(start_method,))
process.start()
process.join(15)
if process.is_alive():
    process.terminate()
    process.join(5)
assert process.exitcode == 0, f"{start_method} child exit code: {process.exitcode}"
"""
    result = subprocess.run(
        [sys.executable, "-c", script, start_method], capture_output=True, text=True, timeout=30, check=False
    )
    assert result.returncode == 0, result.stderr

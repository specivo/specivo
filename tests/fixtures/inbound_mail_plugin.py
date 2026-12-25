"""A plugin that supplies an inbound mail handler, for the bootstrap tests."""

from specivo.core.plugin import BasePluginConfig
from specivo.services.inbound_mail.registry import Outcome


class EchoHandler:
    """Claims nothing; only its registration is tested."""

    key = "plugin_echo"
    priority = 90

    def claim(self, mail, message):
        return None

    async def process(self, session, mail, message, claim):
        return Outcome(status="processed")


class Plugin(BasePluginConfig):
    name, version = "acme-inbound", "1.0"

    def get_inbound_mail_handlers(self):
        return [EchoHandler()]

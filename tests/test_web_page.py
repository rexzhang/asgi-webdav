from unittest.mock import patch

from asgi_webdav.template import TemplateLoader
from asgi_webdav.web_page import WebPage

LOG_MESSAGES = ["one", "two"]
LOG_MESSAGE_WITH_HTML = "A < B & C"
LOG_MESSAGE_WITH_HTML_ESCAPED = "A &lt; B &amp; C"


def test_get_index_page_uses_template() -> None:
    page = WebPage(TemplateLoader())

    result = page.get_index_page()

    assert "Admin" in result
    assert "/_/admin/logging" in result


async def test_get_logging_page_uses_template() -> None:
    page = WebPage(TemplateLoader())

    with patch(
        "asgi_webdav.web_page.get_recent_log_messages", return_value=LOG_MESSAGES
    ):
        status, result = await page.get_logging_page()

    assert status == 200
    assert "one<br>two" in result


async def test_get_logging_page_escapes_log_messages() -> None:
    page = WebPage(TemplateLoader())

    with patch(
        "asgi_webdav.web_page.get_recent_log_messages",
        return_value=[LOG_MESSAGE_WITH_HTML],
    ):
        status, result = await page.get_logging_page()

    assert status == 200
    assert LOG_MESSAGE_WITH_HTML_ESCAPED in result
    assert LOG_MESSAGE_WITH_HTML not in result

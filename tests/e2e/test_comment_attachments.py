"""E2E: files attached to issue comments.

The composer takes files from the paperclip, a pasted image and drag and drop,
shows them as tiles before sending, refuses a blocked type before upload, and
sends text and files together. Under the comment, images are thumbnails that
open the lightbox and other files download. Editing removes and adds files.
The tile row wraps at phone width.
"""

from __future__ import annotations

import io
import re

import httpx
import pytest
from PIL import Image
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import create_issue, create_project
from tests.e2e.e2e_helpers import ConsoleErrorTracker

pytestmark = [pytest.mark.e2e]


def _png(name: str, color: str) -> dict:
    buf = io.BytesIO()
    Image.new("RGB", (640, 480), color).save(buf, "PNG")
    return {"name": name, "mimeType": "image/png", "buffer": buf.getvalue()}


def _pdf(name: str = "report.pdf") -> dict:
    return {"name": name, "mimeType": "application/pdf", "buffer": b"%PDF-1.4\n% e2e\n"}


@pytest.fixture
def issue_ref(api_client: httpx.Client) -> str:
    project = create_project(api_client, prefix="CF")
    return create_issue(api_client, project["key"], "Comment files")["key"]


def _composer(page: Page):
    return page.get_by_test_id("comment-composer")


def _post_comment(page: Page, issue_ref: str, text: str, files: list[dict]) -> None:
    page.goto(f"/issue/{issue_ref}/")
    composer = _composer(page)
    if files:
        composer.get_by_test_id("comment-file-input").set_input_files(files)
        expect(composer.get_by_test_id("comment-pending-file")).to_have_count(len(files))
    if text:
        composer.locator("textarea").fill(text)
    with page.expect_navigation():
        composer.get_by_test_id("comment-submit").click()


def test_three_images_and_a_pdf(admin_page: Page, issue_ref: str) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    files = [_png("one.png", "red"), _png("two.png", "green"), _png("three.png", "blue"), _pdf()]
    _post_comment(admin_page, issue_ref, "Screens and the report.", files)

    tiles = admin_page.get_by_test_id("comment-attachments").get_by_test_id("comment-attachment")
    expect(tiles).to_have_count(4)
    images = admin_page.locator(".sp-att-tiles .sp-att-tile-image")
    expect(images).to_have_count(3)
    # Thumbnails, not the originals, fill the tiles.
    src = images.first.locator("img").get_attribute("src") or ""
    assert src.endswith("/thumbnail/")
    expect(images.first.locator("img")).to_have_js_property("complete", True)
    assert images.first.locator("img").evaluate("img => img.naturalWidth") > 0

    images.first.locator(".sp-att-tile-open").click()
    lightbox = admin_page.get_by_test_id("attachment-lightbox")
    expect(lightbox).to_be_visible()
    expect(lightbox.locator("img")).to_have_attribute("src", re.compile(r"/download/$"))
    admin_page.keyboard.press("Escape")
    expect(lightbox).to_have_count(0)

    pdf_tile = tiles.filter(has_text="report.pdf")
    with admin_page.expect_download() as download:
        pdf_tile.locator("a").click()
    assert download.value.suggested_filename == "report.pdf"
    tracker.assert_no_errors()


def test_edit_removes_an_image_and_adds_another(admin_page: Page, issue_ref: str) -> None:
    _post_comment(admin_page, issue_ref, "Before the edit.", [_png("keep.png", "red"), _png("drop.png", "green")])

    admin_page.get_by_test_id("comment-edit-link").click()
    editor = admin_page.get_by_test_id("comment-edit-composer")
    expect(editor).to_be_visible()
    editor.locator('[data-testid="comment-attachment"]', has_text="drop.png").get_by_test_id(
        "comment-attachment-remove"
    ).click()
    editor.get_by_test_id("comment-file-input").set_input_files([_png("added.png", "blue")])
    expect(editor.get_by_test_id("comment-pending-file")).to_have_count(1)
    with admin_page.expect_navigation():
        editor.get_by_test_id("comment-submit").click()

    names = admin_page.get_by_test_id("comment-attachments").locator(".sp-att-tile-name")
    expect(names).to_have_text(["keep.png", "added.png"])
    activity = admin_page.locator("#issue-activity")
    expect(activity).to_contain_text("File drop.png deleted")
    expect(activity).to_contain_text("File added.png added")


def test_a_comment_of_files_alone_and_a_blocked_type(admin_page: Page, issue_ref: str) -> None:
    admin_page.goto(f"/issue/{issue_ref}/")
    composer = _composer(admin_page)
    submit = composer.get_by_test_id("comment-submit")
    expect(submit).to_be_disabled()

    composer.get_by_test_id("comment-file-input").set_input_files(
        [{"name": "tool.exe", "mimeType": "application/x-msdownload", "buffer": b"MZ"}]
    )
    blocked = composer.get_by_test_id("comment-pending-file")
    expect(blocked).to_have_class(re.compile(r"\bsp-att-tile-error\b"))
    expect(submit).to_be_disabled()
    blocked.locator(".sp-att-tile-remove").click()

    composer.get_by_test_id("comment-file-input").set_input_files([_pdf("alone.pdf")])
    expect(submit).to_be_enabled()
    with admin_page.expect_navigation():
        submit.click()
    expect(admin_page.get_by_test_id("comment-attachments").locator(".sp-att-tile-name")).to_have_text(["alone.pdf"])


def test_paste_and_drop_add_files(admin_page: Page, issue_ref: str) -> None:
    admin_page.goto(f"/issue/{issue_ref}/")
    composer = _composer(admin_page)
    composer.locator("textarea").evaluate(
        """textarea => {
            const dt = new DataTransfer();
            dt.items.add(new File([new Uint8Array([137, 80, 78, 71])], 'image.png', { type: 'image/png' }));
            textarea.dispatchEvent(new ClipboardEvent('paste', { clipboardData: dt, bubbles: true, cancelable: true }));
        }"""
    )
    composer.evaluate(
        """el => {
            const dt = new DataTransfer();
            dt.items.add(new File(['log line'], 'build.txt', { type: 'text/plain' }));
            el.dispatchEvent(new DragEvent('drop', { dataTransfer: dt, bubbles: true, cancelable: true }));
        }"""
    )
    pending = composer.get_by_test_id("comment-pending-file")
    expect(pending).to_have_count(2)
    expect(pending.first.locator(".sp-att-tile-name")).to_have_text(re.compile(r"^pasted-.*\.png$"))
    expect(pending.nth(1).locator(".sp-att-tile-name")).to_have_text("build.txt")


def test_tiles_wrap_at_phone_width(admin_page: Page, issue_ref: str) -> None:
    files = [_png(f"shot-{i}.png", color) for i, color in enumerate(["red", "green", "blue", "gray", "olive"])]
    _post_comment(admin_page, issue_ref, "Five screens.", files)
    admin_page.set_viewport_size({"width": 375, "height": 812})
    admin_page.reload()

    tiles = admin_page.get_by_test_id("comment-attachments").get_by_test_id("comment-attachment")
    expect(tiles).to_have_count(5)
    tops = {round(tiles.nth(i).bounding_box()["y"]) for i in range(5)}
    assert len(tops) > 1, "tiles should wrap onto more than one row"
    for i in range(5):
        box = tiles.nth(i).bounding_box()
        assert box["x"] + box["width"] <= 375
    overflow = admin_page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
    assert overflow <= 0

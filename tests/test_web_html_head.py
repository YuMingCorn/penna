"""html_to_text：沒寫 </head> 的 HTML 也要有內文（2026-12-09 審查）。

HTML5 允許省略 </head>：<head> 在第一個 body 內容的標籤（或 <body>）出現時自動結束。
以前 <head> 之後一直跳過，整頁回空字串。
"""

from __future__ import annotations

import pytest

from penna.tools.web import html_to_text


@pytest.mark.parametrize("html, expected", [
    ("<html><head><title>x</title><body><p>hi there</p></body></html>", "hi there"),
    ("<html><head><title>Title</title><div>hello</div></html>", "hello"),
    ("<head><meta charset=utf-8><style>p{color:red}</style><p>Hi</p>", "Hi"),
    ("<html><head><script>var a = 1;</script><title>t</title><h1>Head</h1><p>text</p>", "Head\ntext"),
    ("<head><title>t</title><a href='/x'>link</a>", "link"),
])
def test_a_page_without_a_closing_head_tag_keeps_its_body_text(html, expected):
    assert html_to_text(html) == expected


@pytest.mark.parametrize("html", [
    "<html><head><title>x</title></head><body><p>hi there</p></body></html>",
    "<html><HEAD><TITLE>x</TITLE></HEAD><BODY><P>hi there</P></BODY></html>",
])
def test_a_normal_page_is_unchanged_and_the_head_text_stays_out(html):
    assert html_to_text(html) == "hi there"


def test_head_content_never_leaks_into_the_text():
    text = html_to_text("<html><head><title>SECRET-TITLE</title><meta name=a content=SECRET-META>"
                        "<style>.SECRET-CSS{}</style><script>SECRET_JS()</script><body><p>shown</p>")
    assert text == "shown"

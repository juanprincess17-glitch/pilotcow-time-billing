"""Restricted Quill documents, with read compatibility for Batch 15 text."""
import re
from html import escape
from html.parser import HTMLParser

from django.utils.safestring import mark_safe

PREFIX = "<!--pilotcow-rich-v1-->"
TAGS = set("p br strong em b i u s h1 h2 h3 blockquote ol ul li span a sub sup table tbody tr td img".split())
CLASSES = re.compile(r"ql-(panel-(prompt|tip|note|warning)|align-(center|right|justify)|indent-[1-8]|size-(small|large|huge)|ui)")
COLOR = re.compile(r"(color|background-color):\s*(#[0-9a-fA-F]{6}|rgb\(\d{1,3},\s*\d{1,3},\s*\d{1,3}\))")


class Document(HTMLParser):
    def __init__(self):
        super().__init__()
        self.output = []
        self.text = []
        self.stack = []

    def handle_starttag(self, tag, attrs):
        if tag not in TAGS or len(self.stack) >= 64:
            return
        attributes = dict(attrs)
        classes = [c for c in (attributes.get("class") or "").split() if CLASSES.fullmatch(c)]
        styles = [s.strip() for s in (attributes.get("style") or "").split(";") if COLOR.fullmatch(s.strip())]
        safe = {}
        if classes:
            safe["class"] = " ".join(classes)
        if styles:
            safe["style"] = "; ".join(styles)
        if tag == "li" and attributes.get("data-list") in ("ordered","bullet"):
            safe["data-list"] = attributes["data-list"]
        if tag == "td":
            row = attributes.get("data-row") or ""
            if re.fullmatch(r"[a-zA-Z0-9_-]{1,64}",row):
                safe["data-row"] = row
        if tag == "img":
            src = attributes.get("src") or ""
            if not re.fullmatch(r"data:image/(?:png|jpeg|webp);base64,[a-zA-Z0-9+/]+=*",src):
                return
            safe.update(src=src, alt=(attributes.get("alt") or "")[:200])
        href = attributes.get("href") or ""
        if tag == "a" and re.fullmatch(r"(?:https?://|mailto:)[^\s]+",href,re.I):
            safe.update(href=href, target="_blank", rel="noopener noreferrer")
        props = "".join(f' {key}="{escape(val)}"' for key,val in safe.items())
        self.output.append(f"<{tag}{props}>")
        if tag not in ("br","img"):
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if tag in self.stack:
            while self.stack:
                current = self.stack.pop()
                self.output.append(f"</{current}>")
                if current == tag:
                    break

    def handle_data(self, data):
        self.output.append(escape(data))
        self.text.append(data)

    def result(self):
        self.close()
        if self.stack:
            self.handle_endtag(self.stack[0])
        return "".join(self.output), " ".join(self.text).strip()


def parse(value):
    parser = Document()
    parser.feed(value[len(PREFIX):])
    return parser.result()


def clean_document(value):
    if not value.startswith(PREFIX):
        return value
    html, text = parse(value)
    return PREFIX + html if text or "<img " in html else ""


def plain(value):
    return parse(value)[1] if value.startswith(PREFIX) else value


def richtext(value):
    if value.startswith(PREFIX):
        return mark_safe(parse(value)[0])
    lines = []
    for line in value.splitlines():
        body = escape(line)
        body = re.sub(r"\*\*(.+?)\*\*",r"<strong>\1</strong>",body)
        body = re.sub(r"\*(.+?)\*",r"<em>\1</em>",body)
        if body.startswith("## "):
            lines.append("<h3>"+body[3:]+"</h3>")
        else:
            if body.startswith("- "):
                body = "• "+body[2:]
            lines.append("<p>"+(body or "<br>")+"</p>")
    return mark_safe("".join(lines))

import csv
import hashlib
import json
import os
import re
from html import escape, unescape
from io import StringIO
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, parse_qsl, unquote, urlencode, urlparse
from urllib.request import Request, urlopen
from uuid import uuid4
from xml.etree.ElementTree import Element

import markdown
from django.utils.safestring import mark_safe
from django.utils.text import slugify
from markdown.blockprocessors import OListProcessor
from markdown.extensions import Extension
from markdown.treeprocessors import Treeprocessor

GIST_ID_RE = re.compile(r"^[A-Fa-f0-9]{20,64}$")
IMG_TAG_RE = re.compile(r"<img\b(?P<attrs>[^>]*)>", re.IGNORECASE)
HTML_ATTR_RE = re.compile(
    r"(?P<name>[A-Za-z_:][-A-Za-z0-9_:.]*)\s*=\s*(?:\"(?P<double>[^\"]*)\"|'(?P<single>[^']*)')"
)
IFRAME_START_RE = re.compile(r"^\s{0,3}<iframe\b", re.IGNORECASE)
IFRAME_BLOCK_RE = re.compile(
    r"^\s{0,3}<iframe\b(?P<attrs>.*?)>\s*</iframe>\s*$",
    re.IGNORECASE | re.DOTALL,
)
FENCED_CODE_START_RE = re.compile(r"^\s{0,3}(?P<fence>`{3,}|~{3,})")
TASK_LIST_ITEM_RE = re.compile(r"^\[([ xX])\](?:[ \t]+|$)")
CALLOUT_RE = re.compile(
    r"^\s{0,3}>\s*\[!(?P<type>success|recommendation|quote)\](?:[+-])?(?:\s+(?P<title>.+?))?\s*$",
    re.IGNORECASE,
)
CALLOUT_LINE_RE = re.compile(r"^\s{0,3}>\s?(?P<body>.*)$")
VIDEO_LINK_RE = re.compile(r"^\s*\[(?P<label>[^\n\]]+)\]\((?P<url>https://[^\s)]+)\)\s*$", re.IGNORECASE)
DROPBOX_MP4_PATH_RE = re.compile(r"/scl/fi/[\w-]+/[^/]+\.mp4", re.IGNORECASE)
YOUTUBE_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
YOUTUBE_HOSTS = {"m.youtube.com", "music.youtube.com", "www.youtube.com", "youtube.com"}
EXCALIDRAW_EMBED_HOST = "link.excalidraw.com"
GIST_FILE_LANGUAGES = {
    ".bash": "bash",
    ".css": "css",
    ".html": "html",
    ".js": "javascript",
    ".json": "json",
    ".md": "markdown",
    ".py": "python",
    ".sh": "bash",
    ".sql": "sql",
    ".toml": "toml",
    ".ts": "typescript",
    ".yaml": "yaml",
    ".yml": "yaml",
}
IMAGE_EXTENSIONS = {".gif", ".jpeg", ".jpg", ".png", ".svg", ".webp"}
CSV_FILE_TYPES = {"application/csv", "application/vnd.ms-excel", "text/csv"}
CSV_PREVIEW_ROW_LIMIT = 25
REPORT_FILENAME = "report.md"
RELEASE_FILENAME = "release.md"


class GistError(Exception):
    pass


class _ReportOrderedListProcessor(OListProcessor):
    """Accept GitHub's `1)` markers without rewriting prose or code samples."""

    LAZY_OL = False

    def __init__(self, parser):
        super().__init__(parser)
        indent = self.tab_length - 1
        self.RE = re.compile(rf"^[ ]{{0,{indent}}}\d+[.)][ ]+(.*)")
        self.CHILD_RE = re.compile(rf"^[ ]{{0,{indent}}}((\d+[.)])|[*+-])[ ]+(.*)")
        self.INDENT_RE = re.compile(
            rf"^[ ]{{{self.tab_length},{self.tab_length * 2 - 1}}}((\d+[.)])|[*+-])[ ]+.*"
        )


class _ReportUnorderedListProcessor(_ReportOrderedListProcessor):
    TAG = "ul"

    def __init__(self, parser):
        super().__init__(parser)
        self.RE = re.compile(rf"^[ ]{{0,{self.tab_length - 1}}}[*+-][ ]+(.*)")


class _ReportListExtension(Extension):
    def extendMarkdown(self, md):
        md.parser.blockprocessors.register(_ReportOrderedListProcessor(md.parser), "olist", 40)
        # Bullet lists also need to recognize nested parenthesized list items.
        md.parser.blockprocessors.register(_ReportUnorderedListProcessor(md.parser), "ulist", 30)


class _ReportTaskListTreeprocessor(Treeprocessor):
    def run(self, root):
        for list_element in root.iter():
            if list_element.tag not in {"ul", "ol"}:
                continue

            contains_task = False
            for item in list_element:
                if item.tag != "li":
                    continue

                content_element = item
                if item.text is None and len(item) and item[0].tag == "p":
                    content_element = item[0]

                match = TASK_LIST_ITEM_RE.match(content_element.text or "")
                if not match:
                    continue

                contains_task = True
                item.set("class", f'{item.get("class", "")} report-task-list-item'.strip())
                checkbox = Element("input", {"type": "checkbox", "disabled": "disabled"})
                if match.group(1).lower() == "x":
                    checkbox.set("checked", "checked")
                checkbox.tail = content_element.text[match.end() :]
                content_element.text = None
                content_element.insert(0, checkbox)

            if contains_task:
                list_element.set("class", f'{list_element.get("class", "")} report-task-list'.strip())


class _ReportTaskListExtension(Extension):
    def extendMarkdown(self, md):
        md.treeprocessors.register(_ReportTaskListTreeprocessor(md), "report_task_list", 25)


class _ReportAttachmentLinkTreeprocessor(Treeprocessor):
    def __init__(self, md, attachment_anchors):
        super().__init__(md)
        self.attachment_anchors = attachment_anchors

    def run(self, root):
        for link in root.iter("a"):
            href = unescape(link.get("href", ""))
            if not href or "?" in href or "#" in href:
                continue

            try:
                parsed = urlparse(href)
            except ValueError:
                continue
            if parsed.scheme or parsed.netloc or parsed.params or parsed.query or parsed.fragment:
                continue

            filename = unquote(parsed.path).removeprefix("./")
            if not filename or "/" in filename or "\\" in filename:
                continue

            anchor_id = self.attachment_anchors.get(filename)
            if anchor_id:
                link.set("href", f"#{anchor_id}")


class _ReportAttachmentLinkExtension(Extension):
    def __init__(self, attachment_anchors):
        super().__init__()
        self.attachment_anchors = attachment_anchors

    def extendMarkdown(self, md):
        md.treeprocessors.register(
            _ReportAttachmentLinkTreeprocessor(md, self.attachment_anchors),
            "report_attachment_links",
            15,
        )


def parse_gist_id(gist_url):
    parsed = urlparse(gist_url.strip())
    path_parts = [part for part in parsed.path.split("/") if part]
    gist_id = path_parts[-1] if path_parts else gist_url.strip()

    if parsed.scheme and parsed.netloc.lower() != "gist.github.com":
        raise ValueError("Gist URLs must use gist.github.com.")
    if not GIST_ID_RE.fullmatch(gist_id):
        raise ValueError("Gist URL must end with a GitHub Gist ID.")

    return gist_id


def load_report_gist(gist_id):
    gist_document = _load_gist_document(
        gist_id,
        REPORT_FILENAME,
        "Report",
        render_markdown_attachments=True,
    )
    gist_document["report_markdown"] = gist_document["document_markdown"]
    gist_document["report_html"] = gist_document["document_html"]
    return gist_document


def load_release_gist(gist_id):
    return _load_gist_document(gist_id, RELEASE_FILENAME, "Release")


def _load_gist_document(
    gist_id,
    document_filename,
    document_label,
    render_markdown_attachments=False,
):
    gist = _fetch_json(f"https://api.github.com/gists/{gist_id}")
    files = gist.get("files") or {}
    gist_document_filename = _gist_document_filename(files, document_filename)
    if not gist_document_filename:
        raise GistError(f"{document_label} gist must contain {document_filename}.")

    document_file = files[gist_document_filename]
    document_markdown = _normalize_report_images(_file_content(document_file))
    document_anchors = {
        filename: _document_anchor_id(filename)
        for filename in sorted(files)
        if render_markdown_attachments
        and filename != gist_document_filename
        and _is_markdown_file(filename)
    }
    attachment_anchors = dict(document_anchors)
    if render_markdown_attachments:
        attachment_anchors.update(
            {
                filename: _snippet_anchor_id(filename)
                for filename in sorted(files)
                if filename != gist_document_filename
                and filename not in document_anchors
                and not _is_image_file(filename, files[filename])
                and not _is_csv_file(filename, files[filename])
            }
        )
    csvs = []
    documents = []
    images = []
    snippets = []
    for filename in sorted(files):
        if filename == gist_document_filename:
            continue
        file_info = files[filename]
        if _is_image_file(filename, file_info):
            images.append(
                {
                    "filename": filename,
                    "url": file_info.get("raw_url"),
                }
            )
            continue
        if filename in document_anchors:
            attachment_markdown = _normalize_report_images(_file_content(file_info))
            documents.append(
                {
                    "filename": filename,
                    "anchor_id": document_anchors[filename],
                    "html": mark_safe(
                        _render_report_markdown(attachment_markdown, attachment_anchors)
                    ),
                }
            )
            continue
        if _is_csv_file(filename, file_info):
            csv_content = _file_content(file_info)
            csvs.append(
                {
                    "filename": filename,
                    "preview_rows": _csv_preview_rows(csv_content),
                }
            )
            continue
        snippets.append(
            {
                "filename": filename,
                "language": _language_for(filename, file_info),
                "content": _file_content(file_info),
                "anchor_id": attachment_anchors.get(filename) or _snippet_anchor_id(filename),
            }
        )

    return {
        "description": gist.get("description") or "",
        "document_markdown": document_markdown,
        "document_html": mark_safe(
            _render_report_markdown(document_markdown, attachment_anchors)
        ),
        "csvs": csvs,
        "documents": documents,
        "images": [image for image in images if image["url"]],
        "snippets": snippets,
    }


def load_gist_csv(gist_id, filename):
    gist = _fetch_json(f"https://api.github.com/gists/{gist_id}")
    file_info = (gist.get("files") or {}).get(filename)
    if not file_info or not _is_csv_file(filename, file_info):
        raise GistError("CSV attachment not found.")
    return _file_content(file_info)


def load_report_csv(gist_id, filename):
    return load_gist_csv(gist_id, filename)


def _snippet_anchor_id(filename):
    filename_slug = slugify(filename.replace(".", "-")) or "file"
    filename_digest = hashlib.sha256(filename.encode("utf-8")).hexdigest()[:10]
    return f"report-code-{filename_slug}-{filename_digest}"


def _document_anchor_id(filename):
    filename_slug = slugify(filename.replace(".", "-")) or "file"
    filename_digest = hashlib.sha256(filename.encode("utf-8")).hexdigest()[:10]
    return f"report-document-{filename_slug}-{filename_digest}"


def _gist_document_filename(files, expected_filename):
    if expected_filename in files:
        return expected_filename
    for filename in sorted(files):
        if filename.lower() == expected_filename:
            return filename
    return ""


def _fetch_json(url):
    try:
        with urlopen(_request(url), timeout=10) as response:
            return json.loads(response.read().decode("utf-8"))
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise GistError("Could not load report gist.") from exc


def _fetch_text(url):
    try:
        with urlopen(_request(url), timeout=10) as response:
            return response.read().decode("utf-8")
    except (HTTPError, URLError, TimeoutError, UnicodeDecodeError) as exc:
        raise GistError("Could not load report gist file.") from exc


def _request(url):
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "greenpipe.partners",
    }
    github_token = os.environ.get("GITHUB_TOKEN")
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"
    return Request(url, headers=headers)


def _file_content(file_info):
    content = file_info.get("content")
    if content is not None and not file_info.get("truncated"):
        return content

    raw_url = file_info.get("raw_url")
    if not raw_url:
        raise GistError("Could not load report gist file.")
    return _fetch_text(raw_url)


def _normalize_report_images(markdown_text):
    def replace(match):
        attrs = _html_attrs(match.group("attrs"))
        src = attrs.get("src", "")
        if not _is_allowed_inline_image(src):
            return match.group(0)

        alt = attrs.get("alt") or "report image"
        return f"![{_markdown_label(alt)}]({src})"

    return IMG_TAG_RE.sub(replace, markdown_text)


def _render_report_markdown(markdown_text, attachment_anchors=None):
    attachment_anchors = attachment_anchors or {}
    normalized_markdown, replacements = _extract_report_blocks(
        markdown_text,
        attachment_anchors,
    )
    report_html = _render_safe_markdown(normalized_markdown, attachment_anchors)
    for token, block_html in replacements.items():
        report_html = report_html.replace(f"<p>{token}</p>", block_html)
    return report_html


def _extract_report_blocks(markdown_text, attachment_anchors=None):
    lines = markdown_text.splitlines()
    normalized_lines = []
    replacements = {}
    index = 0
    code_fence = ""

    while index < len(lines):
        fence_match = FENCED_CODE_START_RE.match(lines[index])
        if code_fence:
            normalized_lines.append(lines[index])
            if _closes_code_fence(lines[index], code_fence):
                code_fence = ""
            index += 1
            continue
        if fence_match:
            code_fence = fence_match.group("fence")
            normalized_lines.append(lines[index])
            index += 1
            continue

        iframe_match, iframe_end = _iframe_block(lines, index)
        if iframe_match:
            iframe_html = _embedded_iframe_html(iframe_match.group("attrs"))
            if iframe_html:
                token = _report_block_token()
                replacements[token] = iframe_html
                normalized_lines.extend(("", token, ""))
                index = iframe_end + 1
                continue

        callout_match = CALLOUT_RE.match(lines[index])
        if callout_match:
            body_lines = []
            index += 1
            while index < len(lines):
                body_match = CALLOUT_LINE_RE.match(lines[index])
                if not body_match:
                    break
                body_lines.append(body_match.group("body"))
                index += 1

            callout_type = callout_match.group("type").lower()
            callout_kind = "recommendation" if callout_type in {"success", "recommendation"} else "quote"
            default_title = "Recommendation" if callout_kind == "recommendation" else "Quote"
            title = callout_match.group("title") or default_title
            token = _report_block_token()
            replacements[token] = _callout_html(
                callout_kind,
                title,
                body_lines,
                attachment_anchors,
            )
            normalized_lines.extend(("", token, ""))
            continue

        video_match = VIDEO_LINK_RE.match(lines[index])
        if video_match:
            video_html = _video_html(video_match.group("label"), video_match.group("url"))
            if video_html:
                token = _report_block_token()
                replacements[token] = video_html
                normalized_lines.extend(("", token, ""))
                index += 1
                continue

        normalized_lines.append(lines[index])
        index += 1

    return "\n".join(normalized_lines), replacements


def _closes_code_fence(line, opening_fence):
    stripped = line.lstrip(" ")
    closing_fence = stripped.rstrip()
    return (
        len(line) - len(stripped) <= 3
        and len(closing_fence) >= len(opening_fence)
        and not closing_fence.strip(opening_fence[0])
    )


def _iframe_block(lines, start):
    if not IFRAME_START_RE.match(lines[start]):
        return None, start

    for end in range(start, len(lines)):
        if "</iframe>" not in lines[end].lower():
            continue
        match = IFRAME_BLOCK_RE.fullmatch("\n".join(lines[start : end + 1]))
        return match, end

    return None, start


def _report_block_token():
    return f"GPPREPORTBLOCK{uuid4().hex.upper()}"


def _render_safe_markdown(markdown_text, attachment_anchors=None):
    extensions = ["fenced_code", "tables", _ReportListExtension(), _ReportTaskListExtension()]
    if attachment_anchors:
        extensions.append(_ReportAttachmentLinkExtension(attachment_anchors))
    return markdown.markdown(
        escape(markdown_text),
        extensions=extensions,
    )


def _callout_html(callout_kind, title, body_lines, attachment_anchors=None):
    body_html = _render_safe_markdown("\n".join(body_lines), attachment_anchors)
    return (
        f'<aside class="report-callout report-callout-{callout_kind}">'
        '<span class="report-callout-icon" aria-hidden="true"></span>'
        f'<div class="report-callout-title">{escape(title)}</div>'
        f'<div class="report-callout-body">{body_html}</div>'
        "</aside>"
    )


def _youtube_video_id(parsed):
    hostname = (parsed.hostname or "").lower()
    video_id = ""
    if hostname in {"youtu.be", "www.youtu.be"}:
        video_id = parsed.path.strip("/").split("/", 1)[0]
    elif hostname in YOUTUBE_HOSTS:
        path_parts = [part for part in parsed.path.split("/") if part]
        if parsed.path.rstrip("/") == "/watch":
            video_id = (parse_qs(parsed.query).get("v") or [""])[0]
        elif len(path_parts) >= 2 and path_parts[0] in {"embed", "shorts"}:
            video_id = path_parts[1]

    return video_id if YOUTUBE_VIDEO_ID_RE.fullmatch(video_id) else ""


def _video_html(label, source_url):
    try:
        parsed = urlparse(source_url)
    except ValueError:
        return ""
    if parsed.scheme != "https" or parsed.username is not None or parsed.password is not None:
        return ""

    safe_label = escape(label)
    video_id = _youtube_video_id(parsed)
    if video_id:
        player = (
            f'<iframe src="https://www.youtube-nocookie.com/embed/{video_id}" '
            f'title="{safe_label}" loading="lazy" '
            'referrerpolicy="strict-origin-when-cross-origin" '
            'allow="accelerometer; autoplay; clipboard-write; encrypted-media; gyroscope; picture-in-picture; web-share" '
            "allowfullscreen></iframe>"
        )
    elif parsed.netloc.lower() in {"www.dropbox.com", "dropbox.com"} and DROPBOX_MP4_PATH_RE.fullmatch(parsed.path):
        # Keep the share key but request the MP4 rather than the Dropbox preview page.
        params = [(k, v) for k, v in parse_qsl(parsed.query) if k not in {"dl", "raw"}]
        stream = parsed._replace(netloc="www.dropbox.com", query=urlencode([*params, ("raw", "1")]))
        player = (
            f'<video controls playsinline preload="metadata" aria-label="{safe_label}" '
            f'src="{escape(stream.geturl())}"></video>'
        )
    else:
        return ""

    return (
        '<figure class="report-video">'
        f'<div class="report-video-frame">{player}</div>'
        f'<figcaption><a href="{escape(source_url)}">{safe_label}</a></figcaption>'
        "</figure>"
    )


def _embedded_iframe_html(attrs_text):
    attrs = _html_attrs(attrs_text)
    source_url = unescape(attrs.get("src", "")).strip()
    try:
        parsed = urlparse(source_url)
        hostname = parsed.hostname
    except ValueError:
        return ""
    if (
        parsed.scheme.lower() != "https"
        or not hostname
        or parsed.username
        or parsed.password
        or any(character.isspace() for character in source_url)
    ):
        return ""

    title = unescape(attrs.get("title", "")).strip() or f"Embedded content from {hostname}"
    safe_source_url = escape(source_url)
    safe_title = escape(title)
    theme_attribute = " data-excalidraw-embed" if hostname.lower() == EXCALIDRAW_EMBED_HOST else ""
    is_logic_report = (
        hostname.lower() in {"greenpipe.partners", "www.greenpipe.partners"}
        and parsed.path.startswith("/static/portal/logic-reports/")
        and parsed.path.endswith(("/index.html", "/logic.html", "/resources.html", "/screens.html"))
    )
    figure_class = "report-embed report-logic-embed" if is_logic_report else "report-embed"
    return (
        f'<figure class="{figure_class}">'
        '<div class="report-embed-frame">'
        f'<iframe src="{safe_source_url}" title="{safe_title}" loading="lazy"{theme_attribute} '
        'referrerpolicy="strict-origin-when-cross-origin" '
        'sandbox="allow-downloads allow-forms allow-modals allow-popups allow-same-origin allow-scripts" '
        "allowfullscreen></iframe>"
        "</div>"
        f'<figcaption><a href="{safe_source_url}">{safe_title}</a></figcaption>'
        "</figure>"
    )


def _html_attrs(attrs_text):
    attrs = {}
    for match in HTML_ATTR_RE.finditer(attrs_text):
        attrs[match.group("name").lower()] = match.group("double") or match.group("single") or ""
    return attrs


def _is_allowed_inline_image(src):
    parsed = urlparse(src)
    return parsed.scheme == "https" and parsed.netloc.lower() == "gist.github.com" and parsed.path.startswith(
        "/user-attachments/assets/"
    )


def _is_markdown_file(filename):
    return filename.lower().endswith((".md", ".markdown"))


def _markdown_label(label):
    return label.replace("[", r"\[").replace("]", r"\]")


def _is_image_file(filename, file_info):
    file_type = file_info.get("type") or ""
    if file_type.startswith("image/"):
        return True
    lowered = filename.lower()
    return any(lowered.endswith(extension) for extension in IMAGE_EXTENSIONS)


def _is_csv_file(filename, file_info):
    file_type = (file_info.get("type") or "").lower()
    return filename.lower().endswith(".csv") or file_type in CSV_FILE_TYPES


def _csv_preview_rows(csv_content):
    rows = []
    reader = csv.reader(StringIO(csv_content))
    for row in reader:
        if len(rows) >= CSV_PREVIEW_ROW_LIMIT:
            break
        rows.append(row)
    return rows


def _language_for(filename, file_info):
    lowered = filename.lower()
    for suffix, language in GIST_FILE_LANGUAGES.items():
        if lowered.endswith(suffix):
            return language
    return (file_info.get("language") or "text").lower().replace(" ", "-")

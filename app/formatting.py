from __future__ import annotations

import json
import re


def normalize_rich_linebreaks(text: str) -> str:
    lines = text.splitlines(keepends=True)
    result: list[str] = []
    in_fence = False
    for index, value in enumerate(lines):
        line = value.rstrip("\r\n")
        newline = value[len(line) :]
        if not newline:
            result.append(value)
            continue
        if not line:
            result.append(value)
            continue
        next_line = (
            lines[index + 1].rstrip("\r\n")
            if index + 1 < len(lines)
            else ""
        )
        is_table = _is_pipe_table_line(line) or _is_pipe_table_line(next_line)
        is_fence = line.lstrip().startswith("```")
        if (
            newline == "\n"
            and not in_fence
            and not is_fence
            and not is_table
            and bool(next_line)
            and index + 1 < len(lines)
        ):
            result.append(line + "  \n")
        else:
            result.append(value)
        if is_fence:
            in_fence = not in_fence
    return "".join(result)


def _is_pipe_table_line(line: str) -> bool:
    stripped = line.strip()
    return len(stripped) >= 2 and stripped.startswith("|") and stripped.endswith("|")


def _escape(text: str) -> str:
    return re.sub(r"([_*\[\]()~`>#+\-=|{}.!\\])", r"\\\1", text)


def _inline(text: str) -> str:
    tokens: list[str] = []

    def protect(value: str) -> str:
        marker = f"\x00{len(tokens)}\x00"
        tokens.append(value)
        return marker

    def code(match: re.Match[str]) -> str:
        return protect(f"`{match.group(1)}`")

    def link(match: re.Match[str]) -> str:
        label = _escape(match.group(1))
        url = match.group(2).replace("\\", "\\\\").replace(")", "\\)")
        return protect(f"[{label}]({url})")

    text = re.sub(r"`([^`\n]+)`", code, text)
    text = re.sub(r"\[([^\[\]\n]+)\]\(([^()\n]+)\)", link, text)

    def styled(pattern: str, opening: str, closing: str) -> None:
        nonlocal text

        def replacement(match: re.Match[str]) -> str:
            value = next(
                (group for group in match.groups() if group is not None),
                "",
            )
            return protect(f"{opening}{_escape(value)}{closing}")

        text = re.sub(pattern, replacement, text)

    styled(r"\*\*([^*\n]+)\*\*|__([^_\n]+)__", "*", "*")
    styled(r"~~([^~\n]+)~~", "~", "~")
    styled(r"\|\|([^|\n]+)\|\|", "||", "||")
    styled(
        r"(?<!\w)\*([^*\n]+)\*(?!\w)|(?<!\w)_([^_\n]+)_(?!\w)",
        "_",
        "_",
    )

    escaped = _escape(text)
    for index, token in enumerate(tokens):
        escaped = escaped.replace(f"\x00{index}\x00", token)
    return escaped


def markdown_to_telegram_markdown_v2(text: str) -> str:
    lines = text.splitlines()
    result: list[str] = []
    in_fence = False
    in_expandable = False
    fence_language = ""
    for line in lines:
        if line.startswith("```"):
            if not in_fence:
                in_fence = True
                fence_language = line[3:].strip()
                result.append(f"```{fence_language}")
            else:
                in_fence = False
                result.append("```")
            continue
        if in_fence:
            result.append(line.replace("\\", "\\\\").replace("`", "\\`"))
            continue
        if line.startswith("**>"):
            body = line[3:].lstrip()
            if (
                body.rstrip().endswith("||")
                and body.rstrip()[:-2].count("||") % 2 == 0
            ):
                result.append(
                    "**>" + _inline(body.rstrip()[:-2].rstrip()) + "||"
                )
            else:
                result.append("**>" + _inline(body))
                in_expandable = True
            continue
        if in_expandable and line.strip() == "||":
            # Telegram closes an expandable quote with || at the end of the
            # last quote line, not on a line of its own.
            index = len(result) - 1
            while index >= 0 and not result[index].strip():
                index -= 1
            if index >= 0:
                result[index] += "||"
            else:
                result.append("||")
            in_expandable = False
            continue
        if in_expandable:
            # Every continuation line of an expandable quote needs its own
            # '>' prefix: a bare line ends the quote in Telegram's parser,
            # and a trailing '||' then reads as an unclosed spoiler.
            # A line ending in || is the closer — unless the || pairs a
            # spoiler on the same line (odd count left).
            closer = (
                line.rstrip().endswith("||")
                and not line.lstrip().startswith("||")
                and line.rstrip()[:-2].count("||") % 2 == 0
            )
            body = line.rstrip()[:-2].rstrip() if closer else line
            # Strip only the '>' marker and one separator space — leading
            # whitespace past that is quote content (indented code/columns).
            content = body
            if content.startswith(">"):
                content = content[1:]
                content = content.removeprefix(" ")
            result.append(">" + _inline(content) + ("||" if closer else ""))
            if closer:
                in_expandable = False
            continue
        if line.startswith("#"):
            result.append(f"*{_escape(line.lstrip('#').strip())}*")
        elif line.startswith(">"):
            closer = line[1:].lstrip()
            if closer.rstrip() == "||":
                result.append(">||")
            else:
                result.append(">" + _inline(closer))
        elif re.match(r"^-\s+", line):
            result.append("• " + _inline(line[2:]))
        elif line.strip() == "||":
            result.append("||")
        else:
            result.append(_inline(line))
    if in_fence:
        result.append("```")
    return "\n".join(result)


def has_expandable_quote(text: str) -> bool:
    in_fence = False
    for line in text.splitlines():
        if line.startswith("```"):
            in_fence = not in_fence
        elif not in_fence and line.startswith("**>"):
            return True
    return False


def chunk(text: str, limit: int = 4096) -> list[str]:
    if limit < 32:
        raise ValueError("limit must leave room for chunk suffixes")
    if len(text) <= limit:
        return [text]
    capacity = limit - 16
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    in_fence = False
    in_expandable = False
    language = ""

    def flush(close: bool = False) -> None:
        nonlocal current, current_len
        if close and in_fence:
            current.append("```")
        elif close and in_expandable:
            # || must sit at the end of the last quote line, not its own.
            index = len(current) - 1
            while index >= 0 and not current[index].strip():
                index -= 1
            if index >= 0:
                current[index] += "||"
            else:
                current.append("||")
        chunks.append("\n".join(current))
        current = []
        current_len = 0

    def reopen() -> None:
        nonlocal current_len
        if in_fence:
            opening = f"```{language}" if language else "```"
            current.append(opening)
            current_len = len(opening)
        elif in_expandable:
            current.append("**>")
            current_len = 3

    for line in text.splitlines():
        if line.startswith("```"):
            extra = len(line) + (1 if current else 0)
            if current and current_len + extra > capacity:
                flush(close=in_fence or in_expandable)
                reopen()
            current.append(line)
            current_len += len(line) + (1 if len(current) > 1 else 0)
            if not in_fence:
                in_fence = True
                language = line[3:].strip()
            else:
                in_fence = False
            continue
        opens_quote = not in_fence and line.startswith("**>")
        closes_quote = (
            not in_fence
            and (in_expandable or opens_quote)
            and line.rstrip().endswith("||")
            and not line.lstrip().startswith("||")
            and line.rstrip()[:-2].count("||") % 2 == 0
        )
        # A long line stays inside the quote while it is split: the closer
        # only applies after its last fragment lands, otherwise a fragment
        # would carry a bare trailing || (an unclosed spoiler).
        line_in_quote = in_expandable or opens_quote
        remaining = line
        if not remaining:
            if current_len + (1 if current else 0) >= capacity:
                flush(close=in_fence or line_in_quote)
                reopen()
            current.append("")
            current_len += 1 if len(current) > 1 else 0
            continue
        while remaining:
            reserve = 3 if (in_fence or line_in_quote) else 0
            available = capacity - current_len - reserve
            if available <= 0:
                flush(close=in_fence or line_in_quote)
                reopen()
                continue
            piece = remaining[:available]
            if line_in_quote and remaining != line:
                # Split fragments become their own lines — each needs the
                # quote marker to stay inside the expandable quote.
                piece = ">" + piece
            current.append(piece)
            current_len += len(piece) + (1 if len(current) > 1 else 0)
            remaining = remaining[len(piece) :]
        in_expandable = line_in_quote and not closes_quote
    if current:
        flush()
    if len(chunks) <= 1:
        return chunks
    total = len(chunks)
    return [
        f"{value} ({index}/{total})"
        for index, value in enumerate(chunks, start=1)
    ]


def extract_options(text: str) -> tuple[str, list[str], bool]:
    """Split a trailing ``OPTIONS:``/``OPTIONS+:`` line into button labels.

    ``OPTIONS+:`` asks for a multi-select keyboard (taps toggle, a Done
    row submits the set); plain ``OPTIONS:`` is single-select.
    """
    lines = text.splitlines()
    index = len(lines) - 1
    while index >= 0 and not lines[index].strip():
        index -= 1
    if index < 0:
        return text, [], False
    match = re.fullmatch(r"OPTIONS(\+)?:(.+)", lines[index].strip())
    if match is None:
        return text, [], False
    options = [item.strip() for item in match.group(2).split("|")]
    if not 1 <= len(options) <= 8 or any(
        not option or len(option) > 100 for option in options
    ):
        return text, [], False
    return "\n".join(lines[:index]).rstrip(), options, match.group(1) == "+"


_FILE_MARKDOWN_LINK = re.compile(r"!?\[([^\[\]\n]+)\]\((file://[^\s()\n]+)\)")
_INLINE_CODE_RE = re.compile(r"((`+)(?:(?!\2).)+\2)")


def _extract_file_markdown_links(line: str, urls: list[str]) -> tuple[str, bool]:
    changed = False

    def extract_prose(prose: str) -> str:
        def replacement(match: re.Match[str]) -> str:
            nonlocal changed
            if match.start() > 0 and prose[match.start() - 1] == "\\":
                return match.group(0)
            url = match.group(2)
            if url not in urls:
                urls.append(url)
            changed = True
            return match.group(1)

        return _FILE_MARKDOWN_LINK.sub(replacement, prose)

    output: list[str] = []
    cursor = 0
    for span in _INLINE_CODE_RE.finditer(line):
        output.append(extract_prose(line[cursor : span.start()]))
        output.append(span.group(0))
        cursor = span.end()
    output.append(extract_prose(line[cursor:]))
    return "".join(output), changed


def extract_attachments(
    text: str,
    *,
    include_file_links: bool = False,
) -> tuple[str, list[str]]:
    pattern = re.compile(r"ATTACHMENT:(\{.*\})")
    urls: list[str] = []
    found = False
    remaining: list[str] = []
    fence_run = re.compile(r"^(`{3,})")
    fence_close = re.compile(r"(`{3,})\s*")
    fence_len = 0
    in_section: str | None = None
    for line in text.splitlines():
        stripped = line.strip()
        # Marker-looking lines inside code fences or a DETAILS:/SUGGEST:
        # body are quoted content, not commands — same rule as
        # extract_controls, so a reply quoting a log can't trigger a
        # host file send for local file:// attachments. The fence state
        # tracks the opening run length: a shorter ``` line inside a
        # ```` example is content, not the close (CommonMark closing
        # fences may be longer than the opener, never shorter).
        fence = fence_run.match(stripped)
        if fence_len:
            # a closing fence is backticks only — a tagged line like
            # ```json inside the example is content, not the close
            close = fence_close.fullmatch(stripped)
            if close and len(close.group(1)) >= fence_len:
                fence_len = 0
            remaining.append(line)
            continue
        if in_section and (
            (in_section == "details" and _END_DETAILS.match(stripped))
            or (in_section == "suggest" and _END_SUGGEST.match(stripped))
        ):
            in_section = None
            remaining.append(line)
            continue
        if in_section:
            if fence:
                fence_len = len(fence.group(1))
            remaining.append(line)
            continue
        if fence:
            fence_len = len(fence.group(1))
            remaining.append(line)
            continue
        if stripped.startswith("DETAILS:"):
            in_section = "details"
            remaining.append(line)
            continue
        if stripped.startswith("SUGGEST:"):
            in_section = "suggest"
            remaining.append(line)
            continue
        match = pattern.fullmatch(stripped)
        if match is None:
            if include_file_links:
                line, extracted = _extract_file_markdown_links(line, urls)
                found = found or extracted
            remaining.append(line)
            continue
        found = True
        try:
            value = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue
        url = value.get("url") if isinstance(value, dict) else None
        if isinstance(url, str) and url not in urls:
            urls.append(url)
    if not found:
        return text, []
    return "\n".join(remaining).rstrip(), urls


def extract_large_code_blocks(
    text: str,
    *,
    minimum_chars: int = 1500,
) -> tuple[str, list[tuple[str, bytes]]]:
    pattern = re.compile(r"```([A-Za-z0-9]*)\n(.*?)```", re.DOTALL)
    documents: list[tuple[str, bytes]] = []
    counter = 0

    def replacement(match: re.Match[str]) -> str:
        nonlocal counter
        code = match.group(2)
        if len(code) <= minimum_chars:
            return match.group(0)
        counter += 1
        language = match.group(1)
        extension = language if language.isalnum() else "txt"
        filename = f"snippet-{counter}.{extension or 'txt'}"
        documents.append((filename, code.encode()))
        return f"📎 {filename}"

    return pattern.sub(replacement, text), documents


def split_long_text(text: str, limit: int) -> tuple[str, str]:
    if len(text) <= limit:
        return text, ""
    boundary = text.rfind("\n\n", 0, limit + 1)
    if boundary <= 0:
        boundary = text.rfind("\n", 0, limit + 1)
    if boundary <= 0:
        boundary = limit
    return text[:boundary].rstrip(), text[boundary:].lstrip()


# InputRichBlock / RichText builders for sendRichMessage's `blocks` field.
# Structured blocks need no escaping — values are JSON, not markup.


def rich_paragraph(text: object) -> dict[str, object]:
    return {"type": "paragraph", "text": text}


def rich_details(summary: object, blocks: list[dict[str, object]]) -> dict[str, object]:
    return {"type": "details", "summary": summary, "blocks": blocks}


def rich_text_bold(text: str) -> dict[str, object]:
    return {"type": "bold", "text": text}


def rich_text_code(text: str) -> dict[str, object]:
    return {"type": "code", "text": text}


def rich_text_link(text: str, url: str) -> dict[str, object]:
    return {"type": "url", "text": text, "url": url}


_END_DETAILS = re.compile(r"^END\s+DETAILS\s*$", re.IGNORECASE)
_END_TABLE = re.compile(r"^END\s+TABLE\s*$", re.IGNORECASE)
_END_SUGGEST = re.compile(r"^END\s+SUGGEST\s*$", re.IGNORECASE)
_TABLE_SEPARATOR = re.compile(r":?-+:?")
_FENCE = re.compile(r"^```")
_HOSTNAME = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")

_CONTROL_LINE = re.compile(
    r"^(REACT|URGENT|SILENT|PIN|PROGRESS|POLL|ALLOW_HOSTS)\s*:\s*(.*)$"
)


def extract_controls(text: str) -> tuple[str, dict[str, object]]:
    """Strip control marker lines from a reply body.

    Returns the remaining text plus a dict with any of: ``react`` (emoji),
    ``urgent``/``silent`` (notification override), ``pin``, ``progress``
    (edit-in-place), ``poll`` (``[question, *options]``), ``allow_hosts``
    (1-5 plain hostnames). Marker lines that
    don't parse are kept as ordinary text.
    """
    controls: dict[str, object] = {}
    kept: list[str] = []
    in_fence = False
    in_section: str | None = None
    for line in text.split("\n"):
        stripped = line.strip()
        # Marker-looking lines inside code fences or a DETAILS:/SUGGEST:
        # body are literal content, not commands — and only the section's
        # own terminator closes it (a mismatched END stays literal too).
        if not in_fence and (
            (in_section == "details" and _END_DETAILS.match(stripped))
            or (in_section == "suggest" and _END_SUGGEST.match(stripped))
        ):
            in_section = None
        if in_fence or in_section:
            if _FENCE.match(stripped):
                in_fence = not in_fence
            kept.append(line)
            continue
        if _FENCE.match(stripped):
            in_fence = True
            kept.append(line)
            continue
        if stripped.startswith("DETAILS:"):
            in_section = "details"
            kept.append(line)
            continue
        if stripped.startswith("SUGGEST:"):
            in_section = "suggest"
            kept.append(line)
            continue
        match = _CONTROL_LINE.match(stripped)
        if match is None:
            kept.append(line)
            continue
        name, value = match.group(1), match.group(2).strip()
        if name == "REACT" and value:
            controls["react"] = value
        elif name == "URGENT" and not value:
            controls["urgent"] = True
        elif name == "SILENT" and not value:
            controls["silent"] = True
        elif name == "PIN" and not value:
            controls["pin"] = True
        elif name == "PROGRESS" and not value:
            controls["progress"] = True
        elif name == "POLL":
            parts = [part.strip() for part in value.split("|") if part.strip()]
            if (
                len(parts) in range(3, 12)
                and len(parts[0]) <= 300
                and all(len(part) <= 100 for part in parts[1:])
            ):
                controls["poll"] = parts
                continue
            kept.append(line)
            continue
        elif name == "ALLOW_HOSTS":
            hosts = list(dict.fromkeys(h.lower() for h in re.split(r"[,\s]+", value) if h))
            if len(hosts) in range(1, 6) and all(_HOSTNAME.fullmatch(h) for h in hosts):
                controls["allow_hosts"] = hosts
                continue
            kept.append(line)
            continue
        else:
            kept.append(line)
            continue
    return "\n".join(kept), controls


def parse_rich_segments(text: str) -> list[dict[str, object]] | None:
    """Split reply text on ``TABLE:``/``DETAILS:`` markers into ordered segments.

    Returns ``None`` when no marker is present so callers keep the plain
    send path. Each segment is ``{"markdown": str}`` or
    ``{"blocks": [...], "fallback": str}`` — fallback is marker-free text
    for deployments where rich messages are unavailable.
    """
    lines = text.split("\n")
    segments: list[dict[str, object]] = []
    plain: list[str] = []
    found = False
    index = 0

    def flush() -> None:
        while plain and not plain[0].strip():
            plain.pop(0)
        while plain and not plain[-1].strip():
            plain.pop()
        if plain:
            segments.append({"markdown": "\n".join(plain)})
            plain.clear()

    in_fence = False
    while index < len(lines):
        stripped = lines[index].strip()
        if _FENCE.match(stripped):
            in_fence = not in_fence
        if stripped == "TABLE:" and not in_fence:
            index += 1
            raw: list[str] = []
            while index < len(lines) and _is_pipe_table_line(lines[index]):
                raw.append(lines[index])
                index += 1
            while index < len(lines) and not lines[index].strip():
                index += 1
            if index < len(lines) and _END_TABLE.match(lines[index].strip()):
                index += 1
            cells: list[list[dict[str, object]]] = []
            for row in raw:
                values = [cell.strip() for cell in row.strip().strip("|").split("|")]
                if all(_TABLE_SEPARATOR.fullmatch(cell) for cell in values):
                    continue
                cells.append(
                    [{"text": value, "is_header": not cells} for value in values]
                )
            if cells:
                found = True
                flush()
                segments.append(
                    {
                        "blocks": [
                            {
                                "type": "table",
                                "is_compact": True,
                                "is_striped": True,
                                "cells": cells,
                            }
                        ],
                        "fallback": "\n".join(raw),
                    }
                )
            else:
                plain.append("TABLE:")
                plain.extend(raw)
            continue
        if stripped.startswith("DETAILS:") and not in_fence:
            marker = lines[index]
            summary = stripped[len("DETAILS:") :].strip() or "Details"
            index += 1
            raw = []
            body_fence = False
            while index < len(lines):
                inner = lines[index].strip()
                if _FENCE.match(inner):
                    body_fence = not body_fence
                elif not body_fence and _END_DETAILS.match(inner):
                    break
                raw.append(lines[index])
                index += 1
            if index < len(lines):
                index += 1  # skip the END DETAILS line
            if any(row.strip() for row in raw):
                found = True
                flush()
                segments.append(
                    {
                        "blocks": [
                            rich_details(
                                summary,
                                [rich_paragraph(row) for row in raw if row.strip()],
                            )
                        ],
                        "fallback": "\n".join([summary, *raw]),
                    }
                )
            else:
                plain.append(marker)
                plain.extend(raw)
            continue
        if stripped.startswith("SUGGEST:") and not in_fence:
            marker = lines[index]
            summary = stripped[len("SUGGEST:") :].strip() or "Suggestion"
            index += 1
            raw = []
            body_fence = False
            while index < len(lines):
                inner = lines[index].strip()
                if _FENCE.match(inner):
                    body_fence = not body_fence
                elif not body_fence and _END_SUGGEST.match(inner):
                    break
                raw.append(lines[index])
                index += 1
            if index < len(lines):
                index += 1  # skip the END SUGGEST line
            if any(row.strip() for row in raw):
                found = True
                flush()
                label = f"\U0001f4a1 {summary}"
                segments.append(
                    {
                        "blocks": [
                            rich_details(
                                label,
                                [rich_paragraph(row) for row in raw if row.strip()],
                            )
                        ],
                        "fallback": "\n".join([label, *raw]),
                    }
                )
            else:
                plain.append(marker)
                plain.extend(raw)
            continue
        plain.append(lines[index])
        index += 1
    if found:
        flush()
    return segments if found else None


# Forum topic names stay glanceable: auto-derived session titles run to
# sentence length, so a topic keeps only the first few words. Explicit
# names (/rename, /topic, /new) bypass this — the user typed them.
_TOPIC_NAME_MAX_WORDS = 5


def topic_name(title: str) -> str:
    """Cap an auto-derived session title for use as a forum topic name."""
    words = title.split()
    if len(words) <= _TOPIC_NAME_MAX_WORDS:
        return title[:128]
    head = " ".join(words[:_TOPIC_NAME_MAX_WORDS]).rstrip(" ,;:")
    return f"{head[:127]}…"

"""Render a source-grounded paper schematic as a PNG suitable for email."""

from __future__ import annotations

import io
import os
import re
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, PngImagePlugin


WIDTH = 760
MARGIN = 44
INNER_WIDTH = WIDTH - 2 * MARGIN
INK = "#192C36"
SECONDARY = "#3C5460"
TEAL = "#12645C"
STROKE = "#C6D5D9"
PAPER = "#F6FAFA"
HIGHLIGHT = "#EAF5F2"

RELATIONS = {
    "direct": ("直接证据", "本研究直接验证了这一步"),
    "association": ("观察到关联", "两者一起变化，因果待证"),
    "hypothesis": ("推测路径", "这是待验证的解释"),
    "unclear": ("关系未明", "现有材料无法判断这一步"),
}
TEXT_TOKENS = re.compile(
    r"[（［【《〈「『〔〖(\[{]*"
    r"(?:[A-Za-z0-9Α-ωµ][A-Za-z0-9Α-ωµ_.+/%'’\-]*|[^\s])"
    r"[，。？！；：、）］】》〉」』〕〗…％,.!?;:%)\]}]*|\s+"
)


@dataclass(frozen=True)
class TextBlock:
    lines: list[str]
    font: ImageFont.FreeTypeFont
    line_height: int

    @property
    def height(self) -> int:
        return len(self.lines) * self.line_height

    def draw(self, canvas: ImageDraw.ImageDraw, x: int, y: int, color: str = INK) -> None:
        for index, line in enumerate(self.lines):
            canvas.text((x, y + index * self.line_height), line, font=self.font, fill=color, anchor="lt")


def _chinese_font() -> Path:
    override = os.environ.get("PLANTEV_MECHANISM_FONT")
    if override:
        path = Path(override).expanduser()
        if path.is_file():
            return path
        raise OSError("PLANTEV_MECHANISM_FONT must point to an installed Chinese font file.")

    windows = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
    candidates = (
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/google-noto-cjk/NotoSansCJK-Regular.ttc"),
        windows / "msyh.ttc",
        windows / "simhei.ttf",
    )
    for path in candidates:
        if path.is_file():
            return path
    raise OSError("Install fonts-noto-cjk or set PLANTEV_MECHANISM_FONT to a Chinese font file.")


def _wrap_text(text: str, font: ImageFont.FreeTypeFont, width: int) -> TextBlock:
    """Measure glyph widths and keep technical terms intact where they fit."""
    lines = []
    line = ""
    for token in TEXT_TOKENS.findall(text):
        if token.isspace():
            if line:
                line += " "
            continue
        parts = list(token) if font.getlength(token) > width else [token]
        for part in parts:
            if line and font.getlength(line + part) > width:
                lines.append(line.rstrip())
                line = ""
            line += part
    if line.strip():
        lines.append(line.rstrip())
    return TextBlock(lines, font, font.size + 9)


def _draw_connector(canvas: ImageDraw.ImageDraw, x: int, top: int, bottom: int, kind: str) -> None:
    color = TEAL if kind == "direct" else SECONDARY
    if kind == "unclear":
        # An open gap prevents either endpoint from implying a linked mechanism.
        canvas.line((x, top, x, top + 7), fill=color, width=3)
        canvas.line((x, bottom - 7, x, bottom), fill=color, width=3)
    elif kind == "association":
        for y in range(top + 2, bottom, 8):
            canvas.ellipse((x - 2, y - 2, x + 2, y + 2), fill=color)
    else:
        if kind == "direct":
            canvas.line((x, top, x, bottom - 5), fill=color, width=4)
        else:
            for y in range(top, bottom - 8, 14):
                canvas.line((x, y, x, min(y + 8, bottom - 8)), fill=color, width=3)
        canvas.polygon(((x - 6, bottom - 8), (x + 6, bottom - 8), (x, bottom)), fill=color)


def render_mechanism(diagram: dict) -> bytes:
    """Draw the validated steps and evidence links with their source labels."""
    steps = diagram["steps"]
    links = diagram["links"]
    if not 2 <= len(steps) <= 4 or len(links) != len(steps) - 1:
        raise ValueError("A mechanism diagram requires 2–4 steps and one link per adjacent pair.")

    kinds = list(dict.fromkeys(link["kind"] for link in links))
    title = diagram.get("title") or (
        "研究机制示意图" if {"direct", "hypothesis"}.intersection(kinds) else "研究证据示意图"
    )
    font_path = _chinese_font()
    # The Debian/Ubuntu Noto collection stores Simplified Chinese at face index 2.
    font_index = 2 if font_path.name.startswith("NotoSansCJK-") and font_path.suffix == ".ttc" else 0
    font = ImageFont.truetype(str(font_path), 24, index=font_index)
    heading_font = font.font_variant(size=32)
    label_font = font.font_variant(size=27)
    small_font = font.font_variant(size=21)

    heading = _wrap_text(title, heading_font, INNER_WIDTH)
    scope = _wrap_text(diagram.get("scope") or "", small_font, INNER_WIDTH)
    takeaway = _wrap_text(diagram["takeaway"], label_font, INNER_WIDTH - 48)
    source = _wrap_text(diagram.get("source_label") or "", small_font, INNER_WIDTH)
    cards = [
        (
            _wrap_text(step["label"], label_font, INNER_WIDTH - 56),
            _wrap_text(step["detail"], font, INNER_WIDTH - 56),
        )
        for step in steps
    ]
    connector_x = MARGIN + INNER_WIDTH // 4
    edge_label_x = connector_x + 30
    edge_width = WIDTH - MARGIN - edge_label_x
    edges = [
        (
            _wrap_text(RELATIONS[link["kind"]][0], font, edge_width),
            _wrap_text(link["locator"], small_font, edge_width),
        )
        for link in links
    ]
    card_heights = [40 + label.height + detail.height for label, detail in cards]
    edge_heights = [max(68, label.height + locator.height + 20) for label, locator in edges]
    legend_caption = _wrap_text("连线说明", label_font, INNER_WIDTH)
    legend = [_wrap_text(RELATIONS[kind][1], small_font, INNER_WIDTH - 56) for kind in kinds]
    legend_heights = [max(34, block.height + 4) for block in legend]
    heading_top = 34
    scope_top = heading_top + heading.height + 4
    takeaway_top = scope_top + scope.height + 13
    cards_top = takeaway_top + takeaway.height + 50
    footer_top = cards_top + sum(card_heights) + sum(edge_heights) + 22
    legend_top = footer_top + 15 + legend_caption.height
    source_top = legend_top + sum(legend_heights) + 12
    height = (source_top + source.height if source.height else source_top - 12) + 30

    image = Image.new("RGB", (WIDTH, height), "white")
    canvas = ImageDraw.Draw(image)
    heading.draw(canvas, MARGIN, heading_top)
    scope.draw(canvas, MARGIN, scope_top, SECONDARY)
    canvas.rounded_rectangle(
        (MARGIN, takeaway_top, WIDTH - MARGIN, takeaway_top + takeaway.height + 28), radius=14, fill=HIGHLIGHT
    )
    canvas.rounded_rectangle(
        (MARGIN + 9, takeaway_top + 13, MARGIN + 13, takeaway_top + takeaway.height + 14), radius=2, fill=TEAL
    )
    takeaway.draw(canvas, MARGIN + 24, takeaway_top + 14)

    y = cards_top
    for index, (label, detail) in enumerate(cards):
        card_height = card_heights[index]
        canvas.rounded_rectangle(
            (MARGIN, y, WIDTH - MARGIN, y + card_height), radius=12, fill=PAPER, outline=STROKE, width=2
        )
        label.draw(canvas, MARGIN + 28, y + 17)
        detail.draw(canvas, MARGIN + 28, y + label.height + 17, SECONDARY)
        y += card_height
        if index < len(edges):
            edge_height = edge_heights[index]
            edge_label, locator = edges[index]
            _draw_connector(canvas, connector_x, y + 6, y + edge_height - 6, links[index]["kind"])
            text_top = y + (edge_height - edge_label.height - locator.height) // 2
            edge_label.draw(canvas, edge_label_x, text_top)
            locator.draw(canvas, edge_label_x, text_top + edge_label.height, SECONDARY)
            y += edge_height

    canvas.line((MARGIN, footer_top, WIDTH - MARGIN, footer_top), fill=STROKE, width=2)
    legend_caption.draw(canvas, MARGIN, footer_top + 15)
    y = legend_top
    for kind, description, row_height in zip(kinds, legend, legend_heights, strict=True):
        _draw_connector(canvas, MARGIN + 12, y + 2, y + 29, kind)
        description.draw(canvas, MARGIN + 35, y + 2, SECONDARY)
        y += row_height
    if source.height:
        source.draw(canvas, MARGIN, source_top, SECONDARY)

    metadata = PngImagePlugin.PngInfo()
    metadata.add_itxt("Title", title)
    metadata.add_itxt("Description", diagram["takeaway"])
    output = io.BytesIO()
    image.save(output, format="PNG", pnginfo=metadata, optimize=True)
    return output.getvalue()

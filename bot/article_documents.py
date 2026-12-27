"""Render validated article blocks without loading external resources."""

from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, RGBColor
from PIL import Image
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Image as PDFImage
from reportlab.platypus import Paragraph, SimpleDocTemplate

from bot.media.store import MediaError


def _metadata(article):
    return " · ".join(item for item in (article.author, article.date) if item)


def _check(cancellation):
    if cancellation and cancellation.event.is_set():
        raise MediaError("Przerwano eksport artykułu.")


def _word_run(paragraph, text, href="", bold=False, italic=False):
    run = paragraph.add_run(text)
    run.bold, run.italic = bold, italic
    if href:
        link = OxmlElement("w:hyperlink")
        link.set(
            qn("r:id"),
            paragraph.part.relate_to(href, RELATIONSHIP_TYPE.HYPERLINK, is_external=True),
        )
        run.font.color.rgb = RGBColor.from_string("235586")
        run.underline = True
        link.append(run._element)
        paragraph._p.append(link)


def write_docx(article, path, cancellation=None):
    doc = Document()
    doc.core_properties.title = article.title
    doc.core_properties.author = article.author
    doc.add_heading(article.title, 0)
    if _metadata(article):
        doc.add_paragraph(_metadata(article), style="Subtitle")
    if article.source:
        _word_run(doc.add_paragraph(), article.source, article.source)
    for block in article.blocks:
        _check(cancellation)
        if block.image:
            doc.add_picture(BytesIO(block.image), width=Inches(5.8))
        style = {"blockquote": "Quote", "figure": "Caption"}.get(block.kind, "Normal")
        if block.kind.startswith("h"):
            style = "Heading " + str(min(int(block.kind[1]), 6))
        p = doc.add_paragraph(style=style)
        for span in block.spans:
            _word_run(p, span.text, span.href, span.bold, span.italic)
        if block.kind == "pre":
            for run in p.runs:
                run.font.name = "Consolas"
    _check(cancellation)
    doc.save(path)


def _pdf_styles():
    fonts = Path("/usr/share/fonts/truetype/dejavu")
    for face, suffix in (
        ("Article", ""),
        ("ArticleBold", "-Bold"),
        ("ArticleItalic", "-Oblique"),
        ("ArticleBoldItalic", "-BoldOblique"),
    ):
        if face not in pdfmetrics.getRegisteredFontNames():
            font_path = fonts / ("DejaVuSans" + suffix + ".ttf")
            if not font_path.is_file() and "Oblique" in suffix:
                font_path = fonts / ("DejaVuSansMono" + suffix + ".ttf")
            if not font_path.is_file():
                raise MediaError("Do eksportu PDF potrzebne są czcionki DejaVu Sans.")
            pdfmetrics.registerFont(TTFont(face, str(font_path)))
    pdfmetrics.registerFontFamily(
        "Article",
        normal="Article",
        bold="ArticleBold",
        italic="ArticleItalic",
        boldItalic="ArticleBoldItalic",
    )
    styles = getSampleStyleSheet()
    return {
        name: ParagraphStyle(
            name,
            parent=styles["Normal"],
            fontName=font,
            fontSize=size,
            leading=size * 1.45,
            spaceAfter=7,
            alignment=TA_LEFT,
            splitLongWords=True,
            leftIndent=indent,
        )
        for name, font, size, indent in (
            ("title", "ArticleBold", 19, 0),
            ("heading", "ArticleBold", 14, 0),
            ("body", "Article", 10, 0),
            ("meta", "Article", 8, 0),
            ("blockquote", "ArticleItalic", 10, 12),
            ("pre", "Article", 9, 8),
            ("figure", "ArticleItalic", 8, 0),
        )
    }


def write_pdf(article, path, cancellation=None):
    styles = _pdf_styles()
    content = [Paragraph(escape(article.title), styles["title"])]
    if _metadata(article):
        content.append(Paragraph(escape(_metadata(article)), styles["meta"]))
    if article.source:
        link = f"<link href={quoteattr(article.source)}>{escape(article.source)}</link>"
        content.append(Paragraph(link, styles["meta"]))
    for block in article.blocks:
        _check(cancellation)
        if block.image:
            with Image.open(BytesIO(block.image)) as im:
                scale = min(1, 155 * mm / im.width, 190 * mm / im.height)
                content.append(
                    PDFImage(BytesIO(block.image), width=im.width * scale, height=im.height * scale)
                )
        parts = []
        for span in block.spans:
            markup = escape(span.text)
            if block.kind == "pre":
                markup = markup.expandtabs(4).replace(" ", "&#160;")
            markup = markup.replace("\n", "<br/>")
            if span.bold:
                markup = f"<b>{markup}</b>"
            if span.italic:
                markup = f"<i>{markup}</i>"
            if span.href:
                markup = f'<link href={quoteattr(span.href)} color="#235586">{markup}</link>'
            parts.append(markup)
        style = "heading" if block.kind.startswith("h") else block.kind
        content.append(Paragraph("".join(parts), styles.get(style, styles["body"])))
    _check(cancellation)
    doc = SimpleDocTemplate(
        str(path),
        pagesize=A4,
        title=article.title,
        author=article.author,
        leftMargin=22 * mm,
        rightMargin=22 * mm,
        topMargin=18 * mm,
        bottomMargin=18 * mm,
    )
    doc.build(
        content,
        onFirstPage=lambda *_: _check(cancellation),
        onLaterPages=lambda *_: _check(cancellation),
    )

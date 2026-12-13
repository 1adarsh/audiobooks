"""Text extraction for supported story documents."""

from io import BytesIO
from html.parser import HTMLParser
from pathlib import PurePath
from posixpath import dirname, join, normpath
from urllib.parse import unquote, urlsplit
from zipfile import BadZipFile, ZipFile
from xml.etree import ElementTree

from docx import Document
from pypdf import PdfReader
from pypdf.errors import PdfReadError

try:
    from pdf2image import convert_from_bytes
except ImportError:  # pragma: no cover - optional OCR dependency
    convert_from_bytes = None  # type: ignore[assignment]

try:
    import pytesseract
except ImportError:  # pragma: no cover - optional OCR dependency
    pytesseract = None  # type: ignore[assignment]

MAX_DOCUMENT_SIZE = 20 * 1024 * 1024
MAX_EXTRACTED_TEXT_LENGTH = 120_000
MAX_ODT_CONTENT_SIZE = 20 * 1024 * 1024
TEXT_NAMESPACE = "urn:oasis:names:tc:opendocument:xmlns:text:1.0"


class _StoryHtmlParser(HTMLParser):
    _block_tags = {
        "address",
        "article",
        "blockquote",
        "br",
        "dd",
        "div",
        "dl",
        "dt",
        "fieldset",
        "figcaption",
        "figure",
        "footer",
        "form",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "main",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "td",
        "th",
        "tr",
        "ul",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._ignored_tags: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        if tag in {"head", "script", "style", "svg"}:
            self._ignored_tags.append(tag)
        elif not self._ignored_tags and tag in self._block_tags:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if self._ignored_tags:
            if tag == self._ignored_tags[-1]:
                self._ignored_tags.pop()
        elif tag in self._block_tags:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._ignored_tags:
            self.parts.append(data)


def _extract_odt_text(content: bytes) -> str:
    try:
        with ZipFile(BytesIO(content)) as archive:
            content_info = archive.getinfo("content.xml")
            if content_info.file_size > MAX_ODT_CONTENT_SIZE:
                raise ValueError("The OpenDocument text file is too large to import.")
            root = ElementTree.fromstring(archive.read(content_info))
    except (BadZipFile, KeyError, ElementTree.ParseError, OSError, RuntimeError) as error:
        raise ValueError("The selected file is not a valid OpenDocument text file.") from error

    text_namespace = f"{{{TEXT_NAMESPACE}}}"

    def paragraph_text(paragraph: ElementTree.Element) -> str:
        parts: list[str] = []

        def append_text(element: ElementTree.Element) -> None:
            if element.tag == f"{text_namespace}s":
                parts.append(" " * int(element.get(f"{text_namespace}c", "1")))
                return
            if element.tag == f"{text_namespace}tab":
                parts.append("\t")
                return
            if element.tag == f"{text_namespace}line-break":
                parts.append("\n")
                return
            if element.text:
                parts.append(element.text)
            for child in element:
                append_text(child)
                if child.tail:
                    parts.append(child.tail)

        append_text(paragraph)
        return "".join(parts).strip()

    paragraphs = (
        paragraph_text(element)
        for element in root.iter()
        if element.tag in (f"{text_namespace}p", f"{text_namespace}h")
    )
    return "\n".join(paragraph for paragraph in paragraphs if paragraph)


def _extract_pdf_text(content: bytes) -> str:
    try:
        reader = PdfReader(BytesIO(content), strict=False)
        if reader.is_encrypted:
            raise ValueError("The selected PDF is password-protected.")
        extracted = "\n".join(page.extract_text() or "" for page in reader.pages).strip()
        if extracted:
            return extracted
    except PdfReadError as error:
        raise ValueError("The selected file is not a valid PDF.") from error

    if convert_from_bytes is None or pytesseract is None:
        raise ValueError(
            "The PDF appears to be scanned and OCR support is not installed. "
            "Install the OCR dependencies to import scanned documents."
        )

    try:
        images = convert_from_bytes(content, dpi=300, fmt="PNG")
        pages_text = [
            pytesseract.image_to_string(image).strip() for image in images if image is not None
        ]
        combined_text = "\n".join(page for page in pages_text if page)
        if combined_text:
            return combined_text
    except Exception as error:  # pragma: no cover - depends on external OCR packages
        raise ValueError(
            "The PDF appears to be scanned, but OCR could not read it. "
            "Check the OCR dependencies and try another scan."
        ) from error

    raise ValueError(
        "No selectable text was found in this document. Scanned PDFs need OCR before import."
    )


def _extract_image_text(content: bytes) -> str:
    if pytesseract is None:
        raise ValueError(
            "Image OCR support is not installed. Install the OCR dependencies to import images."
        )

    try:
        from PIL import Image, UnidentifiedImageError
    except ImportError as error:  # pragma: no cover - optional OCR dependency
        raise ValueError(
            "Image OCR support is not installed. Install the OCR dependencies to import images."
        ) from error

    try:
        with Image.open(BytesIO(content)) as image:
            text = pytesseract.image_to_string(image).strip()
    except UnidentifiedImageError as error:
        raise ValueError("The selected file is not a valid image.") from error
    except pytesseract.TesseractNotFoundError as error:
        raise ValueError(
            "Tesseract is not installed. Install the Tesseract OCR application to import images."
        ) from error
    except pytesseract.TesseractError as error:
        raise ValueError(
            "OCR could not read this image. Try a sharper, well-lit image with the text upright."
        ) from error
    except (OSError, ValueError) as error:
        raise ValueError("The selected image could not be opened.") from error

    if not text:
        raise ValueError(
            "No text could be recognized in this image. Try a sharper, well-lit image "
            "with the text upright, or paste the story manually."
        )
    return text


def _extract_docx_text(content: bytes) -> str:
    try:
        with ZipFile(BytesIO(content)) as archive:
            document_info = archive.getinfo("word/document.xml")
    except (BadZipFile, KeyError, OSError) as error:
        raise ValueError("The selected file is not a valid Word document.") from error

    if document_info.file_size > MAX_ODT_CONTENT_SIZE:
        raise ValueError("The Word document text is too large to import.")

    try:
        document = Document(BytesIO(content))
    except (OSError, ValueError) as error:
        raise ValueError("The selected file is not a valid Word document.") from error

    paragraphs = (
        element.text
        for element in document.iter_inner_content()
        if hasattr(element, "text")
    )
    return "\n".join(paragraph.strip() for paragraph in paragraphs if paragraph.strip())


def _extract_epub_text(content: bytes) -> str:
    try:
        with ZipFile(BytesIO(content)) as archive:
            container_info = archive.getinfo("META-INF/container.xml")
            if container_info.file_size > MAX_ODT_CONTENT_SIZE:
                raise ValueError("The EPUB container metadata is too large to import.")
            container = ElementTree.fromstring(archive.read(container_info))

            rootfile = next(
                (
                    element
                    for element in container.iter()
                    if element.tag.rsplit("}", 1)[-1] == "rootfile"
                ),
                None,
            )
            if rootfile is None or not rootfile.get("full-path"):
                raise ValueError("The selected file is not a valid EPUB.")

            opf_path = normpath(rootfile.get("full-path", "").lstrip("/"))
            opf_info = archive.getinfo(opf_path)
            if opf_info.file_size > MAX_ODT_CONTENT_SIZE:
                raise ValueError("The EPUB package metadata is too large to import.")
            package = ElementTree.fromstring(archive.read(opf_info))

            manifest: dict[str, str] = {}
            spine_ids: list[str] = []
            for element in package.iter():
                tag_name = element.tag.rsplit("}", 1)[-1]
                if tag_name == "item":
                    item_id = element.get("id")
                    href = element.get("href")
                    media_type = element.get("media-type", "")
                    properties = element.get("properties", "")
                    if (
                        item_id
                        and href
                        and media_type in {"application/xhtml+xml", "text/html"}
                        and "nav" not in properties.split()
                    ):
                        manifest[item_id] = href
                elif tag_name == "itemref":
                    item_id = element.get("idref")
                    if item_id:
                        spine_ids.append(item_id)

            ordered_hrefs = [
                manifest[item_id] for item_id in spine_ids if item_id in manifest
            ]
            if not ordered_hrefs:
                ordered_hrefs = list(manifest.values())

            chapters: list[str] = []
            for href in ordered_hrefs:
                chapter_path = unquote(urlsplit(href).path)
                resolved_path = normpath(join(dirname(opf_path), chapter_path)).lstrip("/")
                chapter_info = archive.getinfo(resolved_path)
                if chapter_info.file_size > MAX_DOCUMENT_SIZE:
                    raise ValueError("An EPUB chapter is too large to import.")
                chapters.append(_extract_html_text(archive.read(chapter_info)))
    except (BadZipFile, KeyError, ElementTree.ParseError, OSError, RuntimeError) as error:
        raise ValueError("The selected file is not a valid EPUB.") from error

    return "\n".join(chapter for chapter in chapters if chapter)


def _extract_html_text(content: bytes) -> str:
    try:
        source = content.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise ValueError("The selected text document must use UTF-8 encoding.") from error
    parser = _StoryHtmlParser()
    parser.feed(source)
    parser.close()
    lines = (" ".join(line.split()) for line in "".join(parser.parts).splitlines())
    return "\n".join(line for line in lines if line)


def extract_story_text(filename: str, content: bytes) -> str:
    if len(content) > MAX_DOCUMENT_SIZE:
        raise ValueError("The selected file is too large to import (20 MB maximum).")

    extension = PurePath(filename).suffix.lower()
    if extension == ".odt":
        text = _extract_odt_text(content)
    elif extension == ".pdf":
        text = _extract_pdf_text(content)
    elif extension in {".bmp", ".jpeg", ".jpg", ".png", ".tif", ".tiff", ".webp"}:
        text = _extract_image_text(content)
    elif extension == ".docx":
        text = _extract_docx_text(content)
    elif extension == ".epub":
        text = _extract_epub_text(content)
    elif extension in {".html", ".htm"}:
        text = _extract_html_text(content)
    elif extension in {".txt", ".text", ".md", ".markdown"}:
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError as error:
            raise ValueError("The selected text document must use UTF-8 encoding.") from error
    else:
        raise ValueError(
            "Unsupported file type. Choose a PDF, image, EPUB, DOCX, ODT, HTML, "
            "Markdown, or UTF-8 text file."
        )

    if not text.strip():
        raise ValueError(
            "No selectable text was found in this document. Scanned PDFs need OCR before import."
        )
    if len(text) > MAX_EXTRACTED_TEXT_LENGTH:
        raise ValueError("The extracted story is longer than the 120,000 character limit.")
    return text

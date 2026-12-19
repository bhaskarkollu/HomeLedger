"""Extract text from receipt images, PDFs and HTML e-receipts (local only, no cloud calls)."""

import io
import re
from html import unescape

from PIL import Image, ImageFilter, ImageOps

from app.ingest.pan_mask import mask_pan

IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/heic", "image/heif", "image/tiff"}
PDF_TYPES = {"application/pdf"}
HTML_TYPES = {"text/html"}
TEXT_TYPES = {"text/plain"}


def preprocess(img: Image.Image) -> Image.Image:
    img = ImageOps.exif_transpose(img)
    img = img.convert("L")
    if img.width < 1000:
        scale = 1000 / img.width
        img = img.resize((int(img.width * scale), int(img.height * scale)), Image.LANCZOS)
    # Tesseract binarises adaptively (Otsu); a fixed threshold here loses thin digits.
    img = ImageOps.autocontrast(img)
    if img.width > 2500:
        img = img.filter(ImageFilter.MedianFilter(3))
    return img


def ocr_image(data: bytes) -> tuple[str, float]:
    import pytesseract

    try:
        from pillow_heif import register_heif_opener  # optional

        register_heif_opener()
    except ImportError:
        pass
    img = preprocess(Image.open(io.BytesIO(data)))
    result = pytesseract.image_to_data(
        img, config="--oem 1 --psm 4", output_type=pytesseract.Output.DICT
    )
    confs = [
        float(c)
        for c, w in zip(result["conf"], result["text"], strict=False)
        if w.strip() and float(c) >= 0
    ]
    text = pytesseract.image_to_string(img, config="--oem 1 --psm 4")
    mean = (sum(confs) / len(confs) / 100) if confs else 0.0
    return text, round(mean, 2)


def pdf_text(data: bytes) -> tuple[str, float]:
    import pdfplumber

    pages: list[str] = []
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        for page in pdf.pages[:20]:
            pages.append(page.extract_text() or "")
    text = "\n".join(pages)
    if len(text.strip()) >= 20 * max(1, len(pages)):
        return text, 0.95
    # Scanned PDF: rasterise and OCR.
    try:
        from pdf2image import convert_from_bytes
    except ImportError:
        return text, 0.3
    out: list[str] = []
    confs: list[float] = []
    for image in convert_from_bytes(data, dpi=300, first_page=1, last_page=5):
        buf = io.BytesIO()
        image.save(buf, format="PNG")
        page_text, conf = ocr_image(buf.getvalue())
        out.append(page_text)
        confs.append(conf)
    return "\n".join(out), (sum(confs) / len(confs)) if confs else 0.0


def html_text(html: str) -> str:
    html = re.sub(r"(?is)<(script|style|head).*?</\1>", " ", html)
    html = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|li|h\d|table)>", "\n", html)
    html = re.sub(r"(?i)</t[dh]>", "  ", html)
    text = unescape(re.sub(r"<[^>]+>", " ", html))
    return "\n".join(
        re.sub(r"[ \t]{2,}", "  ", ln).strip() for ln in text.splitlines() if ln.strip()
    )


def extract_text(data: bytes, content_type: str) -> tuple[str, float]:
    if content_type in PDF_TYPES:
        text, conf = pdf_text(data)
    elif content_type in HTML_TYPES:
        text, conf = html_text(data.decode("utf-8", "replace")), 0.95
    elif content_type in TEXT_TYPES:
        text, conf = data.decode("utf-8", "replace"), 1.0
    else:
        text, conf = ocr_image(data)
    return mask_pan(text), conf

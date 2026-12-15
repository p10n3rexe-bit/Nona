import io
import re
import warnings
import zipfile
from xml.etree import ElementTree

from PIL import Image, ImageOps, UnidentifiedImageError
from pypdf import PdfReader

MAX_FILE = 8 * 1024 * 1024
MAX_TEXT = 240000
MAX_PIXELS = 12000000
NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
Image.MAX_IMAGE_PIXELS = MAX_PIXELS


def safe_name(name):
    name = re.sub(r"[\x00-\x1f\x7f/\\]", "_", name).strip(" .")
    return name[:120] or "Файл"


def extract(name, data):
    if not data or len(data) > MAX_FILE:
        raise ValueError("Размер файла должен быть от 1 байта до 8 МБ.")
    lower = name.lower()
    try:
        if lower.endswith((".jpg", ".jpeg", ".png", ".webp")):
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(io.BytesIO(data), formats=["JPEG", "PNG", "WEBP"]) as img:
                    if img.width * img.height > MAX_PIXELS or getattr(img, "is_animated", False):
                        raise ValueError("Допустимы статичные изображения до 12 мегапикселей.")
                    image = ImageOps.exif_transpose(img).convert("RGB")
                    image.thumbnail((640, 640))
                    sink = io.BytesIO()
                    image.save(sink, "JPEG", quality=78)
                    return "image/jpeg", 0, sink.getvalue()
        if lower.endswith(".pdf") and data.startswith(b"%PDF-"):
            pdf = PdfReader(io.BytesIO(data), strict=True)
            if pdf.is_encrypted or not 1 <= len(pdf.pages) <= 80:
                raise ValueError("Нужен PDF без шифрования, до 80 страниц.")
            parts = []
            count = 0
            for index, page in enumerate(pdf.pages, 1):
                content = page.get_contents()
                if content is not None and len(content.get_data()) > 4 * MAX_FILE:
                    raise ValueError("Содержимое страницы PDF превышает лимит.")
                text = page.extract_text() or ""
                count += len(text)
                if count > MAX_TEXT:
                    raise ValueError("Извлечённый текст превышает лимит. Разделите документ.")
                parts.append(f"[Страница {index}]\n{text}")
            if not any(part.split("\n", 1)[1].strip() for part in parts):
                raise ValueError("В PDF не найден текст. OCR недоступен.")
            return "text/plain", len(parts), "\n\n".join(parts).encode()
        if lower.endswith(".docx"):
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                item = archive.getinfo("word/document.xml")
                if item.file_size > 5 * MAX_FILE:
                    raise ValueError("XML документа превышает лимит.")
                xml = archive.read(item)
                if b"<!DOCTYPE" in xml.upper() or b"<!ENTITY" in xml.upper():
                    raise ValueError("XML содержит запрещённое объявление.")
                root = ElementTree.fromstring(xml)
                text = "\n".join(
                    "".join(node.text or "" for node in paragraph.iter(NS + "t"))
                    for paragraph in root.iter(NS + "p")
                )
        elif lower.endswith(".txt"):
            text = data.decode("utf-8-sig")
        else:
            raise ValueError("Поддерживаются JPG, PNG, WebP, PDF, DOCX и TXT в UTF-8.")
        if not text.strip() or "\x00" in text or len(text) > MAX_TEXT:
            raise ValueError("Текст пуст, повреждён или превышает лимит.")
        return "text/plain", 0, text.encode()
    except (UnidentifiedImageError, OSError, UnicodeError, zipfile.BadZipFile, KeyError,
            ElementTree.ParseError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ValueError("Не удалось прочитать файл. Проверьте формат и размер.") from exc


if __name__ == "__main__":
    import json
    import sys
    from base64 import b64encode

    if sys.platform == "linux":
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (512 * 1024**2, 512 * 1024**2))
        resource.setrlimit(resource.RLIMIT_CPU, (8, 8))
    try:
        mime, pages, body = extract(sys.argv[1], sys.stdin.buffer.read(MAX_FILE + 1))
        print(json.dumps({"mime": mime, "pages": pages, "content": b64encode(body).decode()}))
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}))

from io import BytesIO
import os

from flask import Flask, request, send_file
from PIL import Image, ImageOps, UnidentifiedImageError


MAX_PIXELS = 16_000_000
MAX_UPLOAD_BYTES = 4 * 1024 * 1024


def thumbnail_size():
    try:
        size = int(os.environ.get("THUMBNAIL_MAX_SIDE", ""))
    except ValueError:
        size = 0
    if not 16 <= size <= 1024:
        raise ValueError("THUMBNAIL_MAX_SIDE must be an integer from 16 to 1024.")
    return size


MAX_SIDE = thumbnail_size()
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES


@app.get("/healthz")
def health():
    return {"status": "ok"}


@app.errorhandler(413)
def request_too_large(_error):
    return {"error": "Request exceeds the 4 MiB limit"}, 413


@app.post("/thumbnail")
def thumbnail():
    upload = request.files.get("image")
    if upload is None or not upload.filename:
        return {"error": "Send an image in the multipart field 'image'"}, 400

    result = BytesIO()
    try:
        with Image.open(upload.stream, formats=("JPEG", "PNG")) as image:
            if image.width * image.height > MAX_PIXELS:
                return {"error": "Image exceeds the 16 megapixel limit"}, 413
            with ImageOps.exif_transpose(image) as oriented:
                oriented.thumbnail((MAX_SIDE, MAX_SIDE))
                if oriented.mode == "CMYK":
                    with oriented.convert("RGB") as rgb:
                        rgb.save(result, format="PNG")
                else:
                    oriented.save(result, format="PNG")
    except Image.DecompressionBombError:
        return {"error": "Image exceeds the 16 megapixel limit"}, 413
    except (UnidentifiedImageError, OSError, ValueError):
        return {"error": "Send a valid JPEG or PNG image"}, 400

    result.seek(0)
    return send_file(result, mimetype="image/png", download_name="thumbnail.png")

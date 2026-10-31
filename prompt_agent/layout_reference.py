"""Validation and tensor conversion for one-turn Layout reference images."""
import base64
import binascii
import io
import warnings

from PIL import Image, ImageOps, UnidentifiedImageError


MAX_IMAGE_BYTES = 6 * 1024 * 1024
MAX_IMAGE_PIXELS = 4096 * 4096
FORMATS = {"image/jpeg": "JPEG", "image/png": "PNG", "image/webp": "WEBP"}


def reference_bytes(value):
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > MAX_IMAGE_BYTES * 4 // 3 + 128:
        raise ValueError("参考图片过大或格式错误，请重新添加图片")
    header, separator, encoded = value.partition(",")
    mime = header.removeprefix("data:").removesuffix(";base64")
    if not separator or header != f"data:{mime};base64" or mime not in FORMATS:
        raise ValueError("参考图片支持 PNG、JPEG 和 WebP")
    try:
        data = base64.b64decode(encoded, validate=True)
        if not data or len(data) > MAX_IMAGE_BYTES:
            raise ValueError("参考图片为空或超过 6 MB，请缩小后重试")
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as image:
                if image.format != FORMATS[mime]:
                    raise ValueError("参考图片类型与内容不一致，请重新添加图片")
                if image.width * image.height > MAX_IMAGE_PIXELS:
                    raise ValueError("参考图片尺寸过大，请缩小后重试")
                image.verify()
    except (binascii.Error, UnidentifiedImageError, OSError, SyntaxError,
            Image.DecompressionBombError, Image.DecompressionBombWarning) as error:
        raise ValueError("参考图片无法读取，请重新添加图片") from error
    return data


def reference_tensor(value):
    data = reference_bytes(value)
    if data is None:
        return None
    import numpy as np
    import torch

    try:
        with Image.open(io.BytesIO(data)) as image:
            image = ImageOps.exif_transpose(image).convert("RGBA")
            background = Image.new("RGBA", image.size, "white")
            background.alpha_composite(image)
            pixels = np.array(background.convert("RGB"), dtype=np.float32) / 255.0
        return torch.from_numpy(pixels).unsqueeze(0)
    except (OSError, ValueError) as error:
        raise ValueError("参考图片无法读取，请重新添加图片") from error

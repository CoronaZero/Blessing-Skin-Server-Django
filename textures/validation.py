"""纹理文件校验：格式/尺寸/比例（对照原版 SkinlibController::upload 链）。"""

import hashlib
import io

from PIL import Image

from .dataclasses_models import ValidationResult

# 解码总像素硬上限：约 2048×2048。单边宽度选项无法阻止 8192×8192
# 解压成数百 MiB 像素缓冲；总像素限制在 Image.load() 前执行。
MAX_TEXTURE_PIXELS = 4 * 1024 * 1024


def _max_texture_width() -> int:
    """像素尺寸上限：读选项 max_texture_width（对照 PHP 原版执行项）。

    异常（无库环境的纯函数单测、误配）一律回落硬编码 8192，
    并收敛到 64..8192 防负值/超大值。
    """
    try:
        from options.models import Option

        raw = int(Option.objects.get_value("max_texture_width") or 8192)
    except Exception:  # noqa: BLE001 - 回落默认上限，不阻断校验管线
        raw = 8192
    return max(64, min(raw, 8192))


def validate_texture_image(data: bytes, texture_type: str) -> ValidationResult:
    """校验 + 消毒。

    步骤（对照原版 + 规范 L391-397）：
    1. PIL 解码（非 PNG / 损坏 → 拒绝）
    2. 宽 % 64 == 0 且 高 % 32 == 0
    3. 比例校验：
       - steve: ratio 2 或 1
       - alex:  ratio 1（2 被拒绝）
       - cape:  64x32 整数倍，或 22x17 整数倍（遗留尺寸，
         须透明补足至 64x32 整数倍——规范 L395）
    4. 重编码消毒（去元数据 / 潜在负载）并计算像素级 hash（L243-254）

    返回 ValidationResult（valid=False 时 error 给出中文原因）。
    """
    try:
        img = Image.open(io.BytesIO(data))
        # 规范 L391-397：先读 PNG 头部尺寸拒绝过大图，再完整解码
        # （open 仅解析头部；大图 load 会解压全部像素造成内存/时间放大）
        width, height = img.size
        max_width = _max_texture_width()
        if width > max_width or height > max_width:
            return ValidationResult(
                valid=False, error=f"图片尺寸超过上限（{max_width}px）"
            )
        if width * height > MAX_TEXTURE_PIXELS:
            return ValidationResult(
                valid=False, error=f"图片像素总量超过上限（{MAX_TEXTURE_PIXELS}）"
            )
        img.load()
    except Exception:
        return ValidationResult(valid=False, error="不是有效的 PNG 图片")

    if img.format != "PNG":
        return ValidationResult(valid=False, error="仅支持 PNG 格式")

    width, height = img.size

    if texture_type in ("steve", "alex"):
        if width % 64 != 0 or height % 32 != 0:
            return ValidationResult(
                valid=False, error="宽度须为 64 的倍数，高度须为 32 的倍数"
            )
        ratio = width / height
        if ratio not in (2.0, 1.0):
            return ValidationResult(valid=False, error="皮肤长宽比不正确")
        if texture_type == "alex" and ratio == 2.0:
            return ValidationResult(valid=False, error="皮肤长宽比不正确")
    elif texture_type == "cape":
        # 规范 L395：披风为 64x32 整数倍或 22x17 整数倍；
        # 22x17 遗留比例非标准尺寸，须透明补足至 64x32 整数倍
        if width % 64 == 0 and height % 32 == 0:
            pass
        elif (
            width % 22 == 0
            and height % 17 == 0
            and width // 22 == height // 17
        ):
            padded_size = (
                ((width + 63) // 64) * 64,
                ((height + 31) // 32) * 32,
            )
            if padded_size[0] * padded_size[1] > MAX_TEXTURE_PIXELS:
                return ValidationResult(
                    valid=False, error=f"图片像素总量超过上限（{MAX_TEXTURE_PIXELS}）"
                )
            padded = Image.new("RGBA", padded_size, (0, 0, 0, 0))
            padded.paste(img, (0, 0))
            img = padded
            width, height = img.size
        else:
            return ValidationResult(valid=False, error="披风长宽比不正确")
    else:
        return ValidationResult(valid=False, error=f"未知的纹理类型：{texture_type}")

    # 重编码消毒：统一 RGBA、剥离全部元数据（对照原版 Imagick stripImage）。
    # 已是 RGBA 时直接复用解码对象，避免无意义的全尺寸 copy。
    sanitized = img if img.mode == "RGBA" else img.convert("RGBA")
    if sanitized is not img:
        img.close()
    try:
        buf = io.BytesIO()
        sanitized.save(buf, format="PNG", optimize=True)
        normalized = buf.getvalue()
        # 材质 hash 采用规范定义的像素级 SHA-256（L243-254）：
        # 与 PNG 编码方式无关，同像素即同 hash，客户端可跨站复用缓存。
        # 旧数据仍按文件级 hash 保存（URL 不变），仅新上传采用新算法。
        digest = _pixel_digest(sanitized)

        return ValidationResult(
            valid=True,
            normalized=normalized,
            digest=digest,
            width=width,
            height=height,
        )
    finally:
        sanitized.close()


def _pixel_digest(img) -> str:
    """规范材质 hash（服务端技术规范 L243-254）。

    缓冲区布局：8 字节头（width/height 大端）+ 逐像素 4 字节 A/R/G/B，
    像素按列主序排列（x 外层、y 内层）；全透明像素 RGB 置零。
    取 SHA-256 hex。分块流式处理控制大图内存峰值。
    """
    import struct

    width, height = img.size
    digest = hashlib.sha256()
    digest.update(struct.pack(">II", width, height))

    # 每批裁出原图的若干列再转置，其行主序即原图列主序；
    # 不再先生成一张全尺寸转置副本。
    band_columns = 64
    black = None
    for left in range(0, width, band_columns):
        column = img.crop((left, 0, min(left + band_columns, width), height))
        part = column.transpose(Image.Transpose.TRANSPOSE)
        column.close()
        alpha_img = part.getchannel("A")
        a = alpha_img.tobytes()
        if black is None or black.size != part.size:
            black = Image.new("L", part.size, 0)
        # Alpha 为 0 的像素 RGB 置零（规范 L250）
        mask = alpha_img.point(lambda v: 255 if v else 0)
        r = Image.composite(part.getchannel("R"), black, mask).tobytes()
        g = Image.composite(part.getchannel("G"), black, mask).tobytes()
        b = Image.composite(part.getchannel("B"), black, mask).tobytes()
        buf = bytearray(len(a) * 4)
        buf[0::4] = a
        buf[1::4] = r
        buf[2::4] = g
        buf[3::4] = b
        digest.update(buf)
        part.close()
    return digest.hexdigest()

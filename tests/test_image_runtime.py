"""Exercise existing image paths against the production Pillow build."""
import unittest
from io import BytesIO

from PIL import Image, ImageCms

from car_wrap.custom_colors.media import (
    MediaPolicy,
    _decode_canonical,
    _register_heif,
)
from car_wrap.generation.result import (
    ResultNormalizationError,
    normalize_telegram_photo,
)


class ImageRuntimeTests(unittest.TestCase):
    def test_input_formats_normalize_to_valid_telegram_photo(self):
        for image_format in ("JPEG", "PNG", "WEBP"):
            with self.subTest(image_format=image_format):
                with Image.new("RGB", (160, 120), "blue") as image:
                    output = BytesIO()
                    image.save(output, format=image_format)
                result = normalize_telegram_photo(
                    output.getvalue(), max_input_side=1024,
                    max_input_pixels=1_000_000, max_output_bytes=1_000_000,
                    max_side_sum=1024,
                )
                with Image.open(BytesIO(result.data)) as decoded:
                    decoded.load()
                    self.assertEqual(decoded.format, "JPEG")
                    self.assertEqual(decoded.size, (160, 120))

    def test_custom_reference_color_profile_and_heif_plugin(self):
        _register_heif()
        output = BytesIO()
        profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB"))
        with Image.new("RGB", (320, 240), "red") as image:
            image.save(output, format="PNG", icc_profile=profile.tobytes())
        result = _decode_canonical(output.getvalue(), MediaPolicy())
        with Image.open(BytesIO(result.data)) as decoded:
            decoded.load()
            self.assertEqual(decoded.mode, "RGB")
            self.assertEqual(decoded.size, (320, 240))
            self.assertNotIn("icc_profile", decoded.info)

    def test_invalid_result_still_rejected(self):
        with self.assertRaises(ResultNormalizationError):
            normalize_telegram_photo(
                b"invalid image", max_input_side=1024,
                max_input_pixels=1_000_000, max_output_bytes=1_000_000,
                max_side_sum=1024,
            )


if __name__ == "__main__":
    unittest.main()

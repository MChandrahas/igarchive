"""mobile.py — the other quarantine zone. Fixture dicts only, never the live API."""

from igarchive.mobile import media_files


def _image(w: int, h: int, url: str) -> dict[str, object]:
    return {"width": w, "height": h, "url": url}


def test_photo_takes_the_largest_file_without_upscaling() -> None:
    info = {
        "media_type": 1,
        "original_width": 1080,
        "original_height": 1350,
        "image_versions2": {
            "candidates": [
                _image(750, 938, "https://cdn/s.jpg?a=1"),
                _image(2160, 2700, "https://cdn/l.jpg?a=1&se=7&b=2"),
            ]
        },
    }
    [f] = media_files(info)
    assert (f.is_video, f.url, f.cover_url) == (False, "https://cdn/l.jpg?a=1&b=2", None)
    assert (f.width, f.height) == (1080, 1350)


def test_reel_reports_the_served_size_not_the_uploaded_one() -> None:
    info = {
        "media_type": 2,
        "original_width": 1080,
        "original_height": 1920,
        "video_duration": 13.5,
        "image_versions2": {"candidates": [_image(750, 1333, "https://cdn/cover.jpg")]},
        "video_versions": [
            {"width": 480, "height": 854, "url": "https://cdn/small.mp4"},
            {"width": 720, "height": 1280, "url": "https://cdn/big.mp4"},
        ],
    }
    [f] = media_files(info)
    assert (f.url, f.cover_url) == ("https://cdn/big.mp4", "https://cdn/cover.jpg")
    assert (f.width, f.height, f.duration) == (720, 1280, 13.5)


def test_carousel_keeps_order_and_reports_a_missing_file() -> None:
    photo = {"media_type": 1, "image_versions2": {"candidates": [_image(1, 1, "https://cdn/1")]}}
    broken_video = {"media_type": 2, "video_versions": None}
    files = media_files({"media_type": 8, "carousel_media": [photo, broken_video]})
    assert [(f.is_video, f.url) for f in files] == [(False, "https://cdn/1"), (True, None)]

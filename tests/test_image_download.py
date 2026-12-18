import io
import urllib.error

import pytest

from local_calendar import sources
from local_calendar.sources import RawPost


def _post():
    return RawPost(post_id="p1", polled_handle="venue", attributed_handle="venue",
                   posted_at="2099-01-01T00:00:00+00:00", caption="", permalink="",
                   media_kind="image", image_urls=["https://cdn.example/a.jpg"], raw={})


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def fake_urlopen(monkeypatch):
    """Replays a script of results (exceptions or bytes), one per call."""
    calls = []

    def install(*script):
        script = list(script)

        def urlopen(req, timeout=None):
            calls.append(req.full_url)
            result = script.pop(0)
            if isinstance(result, Exception):
                raise result
            return _Resp(result)

        monkeypatch.setattr(sources.urllib.request, "urlopen", urlopen)
        monkeypatch.setattr(sources.time, "sleep", lambda s: None)
        return calls
    return install


def test_a_network_blip_is_retried_once(tmp_path, fake_urlopen):
    calls = fake_urlopen(urllib.error.URLError(OSError(101, "Network is unreachable")), b"jpeg")
    post = _post()
    sources.download_images(post, tmp_path)

    assert len(calls) == 2
    assert post.local_images == ["p1_0.jpg"]
    assert (tmp_path / "p1_0.jpg").read_bytes() == b"jpeg"


def test_gives_up_after_the_retry(tmp_path, fake_urlopen, capsys):
    blip = urllib.error.URLError(OSError(101, "Network is unreachable"))
    calls = fake_urlopen(blip, blip)
    post = _post()
    sources.download_images(post, tmp_path)

    assert len(calls) == 2
    assert post.local_images == []
    assert "image 0 failed" in capsys.readouterr().err


def test_an_expired_link_is_not_retried(tmp_path, fake_urlopen):
    gone = urllib.error.HTTPError("https://cdn.example/a.jpg", 403, "Forbidden", {}, None)
    calls = fake_urlopen(gone)
    post = _post()
    sources.download_images(post, tmp_path)

    assert len(calls) == 1
    assert post.local_images == []


def test_a_server_error_is_retried(tmp_path, fake_urlopen):
    busy = urllib.error.HTTPError("https://cdn.example/a.jpg", 503, "Unavailable", {}, None)
    calls = fake_urlopen(busy, b"jpeg")
    post = _post()
    sources.download_images(post, tmp_path)

    assert len(calls) == 2
    assert post.local_images == ["p1_0.jpg"]

import gzip

from local_calendar import db, web


def _client(tmp_path, monkeypatch):
    path = tmp_path / "calendar.db"
    db.connect(path).close()
    monkeypatch.setitem(web.app.config, "DB", str(path))
    return web.app.test_client()


def test_page_is_gzipped_when_the_browser_accepts_it(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    plain = client.get("/?when=all")
    zipped = client.get("/?when=all", headers={"Accept-Encoding": "gzip, deflate, br"})

    assert plain.status_code == zipped.status_code == 200
    assert "Content-Encoding" not in plain.headers
    assert zipped.headers["Content-Encoding"] == "gzip"
    assert "Accept-Encoding" in zipped.headers["Vary"]
    assert "Accept-Encoding" in plain.headers["Vary"]
    assert int(zipped.headers["Content-Length"]) == len(zipped.data) < len(plain.data)
    assert gzip.decompress(zipped.data) == plain.data


def test_no_gzip_without_accept_encoding_or_when_refused(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    for headers in ({}, {"Accept-Encoding": "identity"}, {"Accept-Encoding": "gzip;q=0"}):
        response = client.get("/?when=all", headers=headers)
        assert "Content-Encoding" not in response.headers, headers


def test_small_and_file_responses_are_left_alone(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    gz = {"Accept-Encoding": "gzip"}
    assert "Content-Encoding" not in client.get("/healthz", headers=gz).headers
    worker = client.get("/service-worker.js", headers=gz)
    assert worker.status_code == 200
    assert "Content-Encoding" not in worker.headers

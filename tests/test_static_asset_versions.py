"""静态资源链接通过真实的 Flask 和模板入口生成。"""
import hashlib
import os
import re
from html import unescape
from urllib.parse import parse_qs, urlsplit

import pytest
from flask import render_template_string, url_for

from utils.file_digest import stream_sha256


@pytest.fixture
def asset_root(app, tmp_path, monkeypatch):
    root = tmp_path / "static"
    root.mkdir()
    monkeypatch.setattr(app, "static_folder", str(root))
    with app.test_request_context("/"):
        yield root


def _template_url(filename, **values):
    html = render_template_string(
        "{{ url_for('static', filename=filename, **values) }}",
        filename=filename, values=values,
    )
    return unescape(html)


def _digest(content):
    return hashlib.sha256(content).hexdigest()[:12]


@pytest.mark.parametrize("filename", ["screen.css", "motion.js"])
def test_content_change_with_restored_mtime_updates_url(asset_root, filename):
    asset = asset_root / filename
    original, revised = b"/* A */", b"/* B */"
    asset.write_bytes(original)
    stamp = asset.stat()
    first = _template_url(filename)

    # 发布时可能保留原时间，改动前后的字节数也可能完全一致。
    asset.write_bytes(revised)
    os.utime(asset, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    second = _template_url(filename)

    assert first != second
    assert first == f"/static/{filename}?v={_digest(original)}"
    assert second == f"/static/{filename}?v={_digest(revised)}"
    assert url_for("static", filename=filename) == second


@pytest.mark.parametrize(("has_change_time", "expected_reads"), [(True, 1), (False, 3)])
def test_hash_reuse_respects_available_file_metadata(asset_root, monkeypatch, has_change_time, expected_reads):
    monkeypatch.setattr("core.hooks._HAS_STAT_CHANGE_TIME", has_change_time)
    (asset_root / "shared.css").write_bytes(b"body {}")
    reads = []

    def record_read(file):
        reads.append(file.name)
        return stream_sha256(file)

    monkeypatch.setattr("core.hooks.stream_sha256", record_read)
    first = _template_url("shared.css")
    assert _template_url("shared.css") == first
    assert url_for("static", filename="shared.css") == first
    assert reads == [str(asset_root / "shared.css")] * expected_reads


def test_explicit_version_and_url_options_are_preserved(asset_root):
    (asset_root / "sample.js").write_bytes(b"void 0")
    result = urlsplit(_template_url(
        "sample.js", v="release-42", lang="zh", _anchor="usage", _external=True, _scheme="https",
    ))
    assert (result.scheme, result.netloc, result.path) == ("https", "localhost", "/static/sample.js")
    assert parse_qs(result.query) == {"v": ["release-42"], "lang": ["zh"]}
    assert result.fragment == "usage"
    assert _template_url("sample.js", v=0) == "/static/sample.js?v=0"
    assert url_for("public.index", lang="zh") == "/?lang=zh"


@pytest.mark.parametrize("filename", ["cover.png", "grid.geojson"])
def test_other_assets_keep_the_modification_time(asset_root, filename, monkeypatch):
    def unexpected_read(*_args):
        pytest.fail("图片和数据文件不需要读取内容")

    monkeypatch.setattr("core.hooks.stream_sha256", unexpected_read)
    asset = asset_root / filename
    asset.write_bytes(b"offline fixture")
    assert _template_url(filename) == f"/static/{filename}?v={int(asset.stat().st_mtime)}"


def test_missing_asset_and_paths_outside_static_have_no_automatic_version(asset_root):
    outside = asset_root.parent / "offline"
    outside.mkdir()
    asset = outside / "sample.css"
    asset.write_bytes(b"synthetic test content")
    (asset_root / "linked.css").symlink_to(asset)
    (asset_root / "linked-dir").symlink_to(outside, target_is_directory=True)

    for name in ("missing.css", "../offline/sample.css", str(asset), "linked.css", "linked-dir/sample.css"):
        assert not urlsplit(_template_url(name)).query
    assert _template_url("missing.css", v="optional") == "/static/missing.css?v=optional"


def test_homepage_uses_the_served_content_for_local_styles_and_scripts(client):
    response = client.get("/")
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    urls = [urlsplit(unescape(link)) for link in re.findall(r'(?:href|src)="([^"]+)"', body)]
    assets = {
        url.path.removeprefix("/static/"): url
        for url in urls if url.path.startswith("/static/") and url.path.endswith((".css", ".js"))
    }
    assert {"css/apple-polish.css", "js/yilao-motion.js", "vendor/bootstrap/bootstrap.min.css"} <= assets.keys()
    for name, url in assets.items():
        with client.get(url.geturl()) as asset:
            assert asset.status_code == 200, name
            assert parse_qs(url.query).get("v") == [_digest(asset.get_data())], name


def test_switching_a_trusted_release_directory_uses_its_own_content(app, asset_root, monkeypatch):
    current = asset_root.parent / "published"
    monkeypatch.setattr(app, "static_folder", str(current))
    for name in ("first", "second"):
        release = asset_root / name
        release.mkdir()
        content = f"/* {name} */".encode()
        (release / "screen.css").write_bytes(content)
        if current.is_symlink():
            current.unlink()
        current.symlink_to(release, target_is_directory=True)
        assert _template_url("screen.css") == f"/static/screen.css?v={_digest(content)}"


def test_static_versions_work_without_posix_directory_flags(asset_root, monkeypatch):
    content = b"button {}"
    (asset_root / "portable.css").write_bytes(content)
    monkeypatch.delattr(os, "O_DIRECTORY", raising=False)
    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
    assert url_for("static", filename="portable.css") == f"/static/portable.css?v={_digest(content)}"


@pytest.mark.parametrize(("mode", "stem"), [("workbench", "heat-risk-workbench"), ("legacy", "heat-exposure-gis")])
def test_gis_pages_version_the_files_that_flask_serves(app, authenticated_client, tmp_path, monkeypatch, mode, stem):
    from services.heat_risk_grid import CELLS_GEOJSON_FILENAME, WORKBENCH_FILENAME

    root = tmp_path / "map-static"
    files = {
        f"css/{stem}.css": b".map {}",
        f"js/{stem}.js": b"void 0;",
        "js/heat-grid-geometry.js": b"/* geometry */",
        CELLS_GEOJSON_FILENAME: b'{"type":"FeatureCollection","features":[]}',
    }
    if mode == "workbench":
        files["js/heat-risk-grid.js"] = b"/* workbench grid */"
        files[WORKBENCH_FILENAME] = b'{"cells":[]}'

    timestamp = 1700000000
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        os.utime(path, (timestamp, timestamp))
    monkeypatch.setattr(app, "static_folder", str(root))

    route = f"/heat-exposure-gis?ui={mode}"
    response = authenticated_client.get(route)
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    # 两个页面都必须先加载共同的换算规则，再执行各自的地图入口。
    geometry_script = html.index('/static/js/heat-grid-geometry.js?v=')
    page_script = html.index(f'/static/js/{stem}.js?v=')
    if mode == "workbench":
        assert geometry_script < html.index('/static/js/heat-risk-grid.js?v=') < page_script
    else:
        assert geometry_script < page_script and '/static/js/heat-risk-grid.js' not in html
    for name, content in files.items():
        version = _digest(content) if name.endswith((".css", ".js")) else str(timestamp)
        target = f"/static/{name}?v={version}"
        assert f'"{target}"' in html
        with authenticated_client.get(target) as asset:
            assert asset.status_code == 200
            assert asset.get_data() == content

    # 页面服务也必须走相同的路径检查，不能自行跟随静态目录外的链接。
    geometry = root / CELLS_GEOJSON_FILENAME
    moved = geometry.rename(tmp_path / "fixture-geometry.geojson")
    geometry.symlink_to(moved)
    response = authenticated_client.get(route)
    assert response.status_code == 200
    assert f'data-geojson-url="/static/{CELLS_GEOJSON_FILENAME}"' in response.get_data(as_text=True)

import http.client
import io
import json
import subprocess
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "ui"))

import server as srv  # noqa: E402
from mp import remote  # noqa: E402


def png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), "white").save(buf, "PNG")
    return buf.getvalue()


@pytest.fixture()
def editor(tmp_path, monkeypatch):
    monkeypatch.setattr(srv, "UPLOADS", tmp_path / "uploads")
    monkeypatch.setattr(srv, "PROJECTS", tmp_path / "pages")
    monkeypatch.setattr(srv.LIBRARY, "seed", lambda entries: None)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), srv.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]

    def call(method, path, body=b"", headers=None):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        h = {"Host": f"127.0.0.1:{port}", **(headers or {})}
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        return r.status, dict(r.getheaders()), r.read()

    yield call, tmp_path
    httpd.shutdown()


WRITE = {"X-MangaMaker": "1"}


@pytest.mark.parametrize("ref", ["mp:config.yaml", "mp:.git/config", "mp:.env", "mp:../etc/passwd.png",
                                 "mp:mangapipe.py", "mp:shots/.hidden/x.png", "nope:x.png", "mp:"])
def test_resolve_ref_refuses_non_images_and_hidden_files(ref):
    with pytest.raises((ValueError, FileNotFoundError)):
        srv.resolve_ref(ref)


def test_resolve_ref_serves_repo_images():
    p = srv.resolve_ref("mp:ui/web/public/favicon.svg")
    assert p.name == "favicon.svg"


def test_image_endpoint_does_not_read_config(editor):
    call, _ = editor
    code, _, body = call("GET", "/img?ref=mp:config.yaml")
    assert code >= 400 and b"civitai" not in body


def test_foreign_host_and_origin_are_refused(editor):
    call, _ = editor
    assert call("GET", "/api/projects", headers={"Host": "evil.example"})[0] == 403
    assert call("GET", "/api/projects", headers={"Origin": "https://evil.example"})[0] == 403
    assert call("GET", "/api/projects")[0] == 200


def test_writes_need_the_editor_header(editor):
    call, tmp = editor
    assert call("POST", "/api/upload?name=a.png", png_bytes())[0] == 403
    assert not (tmp / "uploads").exists()


def test_upload_refuses_non_images(editor, monkeypatch):
    call, tmp = editor
    monkeypatch.setattr(srv, "ROOT", tmp.resolve())
    code, _, _ = call("POST", "/api/upload?name=evil.png", b"<script>alert(1)</script>", WRITE)
    assert code == 400
    assert not (tmp / "uploads").exists() or not list((tmp / "uploads").iterdir())
    code, _, body = call("POST", "/api/upload?name=../../ok.png", png_bytes(), WRITE)
    assert code == 200, body
    assert json.loads(body)["ref"] == "mp:uploads/ok.png"


def test_pdf_export_name_cannot_leave_pages(editor):
    call, _ = editor
    code, _, body = call("POST", "/api/export/pdf?name=../../escape&count=1", b"", WRITE)
    assert code == 400 and b"bad name" in body


def test_images_carry_a_sandbox_policy(editor):
    call, _ = editor
    code, headers, _ = call("GET", "/img?ref=mp:ui/web/public/favicon.svg")
    assert code == 200
    assert "sandbox" in headers.get("Content-Security-Policy", "")


def test_editor_refuses_non_loopback_without_flag():
    r = subprocess.run([sys.executable, str(ROOT / "ui" / "server.py"), "--host", "0.0.0.0", "--port", "0"],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 2 and "refusing" in r.stderr


class _Cfg:
    def __init__(self, cache):
        self.cache_dir = cache

    def get(self, k, default=None):
        return {}


def test_civitai_key_never_on_a_command_line(tmp_path, monkeypatch):
    pod = remote.Pod(_Cfg(tmp_path))
    monkeypatch.setattr(pod, "ssh_target", lambda: ("1.2.3.4", 22))
    seen = {}

    def fake_run(cmd, input=None, **kw):
        seen["cmd"], seen["input"] = cmd, input
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(remote.subprocess, "run", fake_run)
    pod.remote_download("https://civitai.com/api/download/models/1", "/w/loras/x.safetensors", "SECRETKEY123")
    assert not any("SECRETKEY123" in str(a) for a in seen["cmd"])
    assert 'header = "Authorization: Bearer SECRETKEY123"' in seen["input"]
    assert "curl -K -" in seen["input"]


def test_civitai_key_with_shell_characters_is_refused(tmp_path):
    pod = remote.Pod(_Cfg(tmp_path))
    with pytest.raises(remote.RemoteError):
        pod.remote_download("https://x", "/w/x", "abc'; rm -rf / #")


def test_new_pods_get_a_private_filebrowser_password(tmp_path):
    pod = remote.Pod(_Cfg(tmp_path))
    pw = pod.filebrowser_password()
    assert len(pw) >= 20 and pw != "adminadmin12"
    assert pod.filebrowser_password() == pw
    assert (tmp_path / "pod_filebrowser_password.txt").stat().st_mode & 0o077 == 0

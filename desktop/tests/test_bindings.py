from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
import threading

import pytest

from desktop import bindings


class Recorder:
    """Stand-in for bindings.Postiz that records the routes it is asked for."""

    dry_run = False
    org = "org-1"

    def __init__(self, *responses):
        self.admin = "/api/admin/browser-publishing/org-1"
        self.calls = []
        self.responses = list(responses)

    def request(self, method, path, body=None):
        self.calls.append((method, path, body))
        if not self.responses:
            return {}
        answer = self.responses.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def binding_response(**overrides):
    payload = {
        "id": "binding-1",
        "organizationId": "org-1",
        "provider": "bitbrowser",
        "profileId": "window-1",
        "name": "品牌运营",
        "active": True,
        "channels": [
            {"id": "channel-tiktok", "providerIdentifier": "browser-tiktok"},
            {"id": "channel-instagram", "providerIdentifier": "browser-instagram"},
        ],
    }
    payload.update(overrides)
    return payload


def test_parse_platforms_accepts_names_indices_and_repeats():
    assert bindings.parse_platforms("tiktok, Instagram") == ("tiktok", "instagram")
    assert bindings.parse_platforms("1 3") == ("tiktok", "rednote")
    assert bindings.parse_platforms("tiktok、instagram") == ("tiktok", "instagram")
    assert bindings.parse_platforms("4") == ("xiaohongshu",)


@pytest.mark.parametrize("text", ["", " ", "youtube", "0", "5"])
def test_parse_platforms_rejects_empty_unknown_and_out_of_range(text):
    with pytest.raises(ValueError):
        bindings.parse_platforms(text)


def test_choose_platforms_prints_the_menu_and_reprompts_after_a_bad_answer():
    answers = iter(["youtube", "1 3"])
    writes = []
    chosen = bindings.choose_platforms(read=lambda prompt: next(answers), write=writes.append)
    assert chosen == ("tiktok", "rednote")
    assert writes[0].startswith("选择要绑定的平台")
    assert any("tiktok" in line and "TikTok" in line for line in writes)
    assert any("不支持的平台：youtube" in line for line in writes)


def test_choose_platforms_cancels_on_a_blank_answer():
    with pytest.raises(ValueError, match="已取消"):
        bindings.choose_platforms(read=lambda prompt: "", write=lambda line: None)


def test_choose_platforms_reports_that_stdin_ended():
    with pytest.raises(ValueError, match="--platforms"):

        def read(prompt):
            raise EOFError

        bindings.choose_platforms(read=read, write=lambda line: None)


def test_build_binding_trims_and_rejects_blank_values():
    body = bindings.build_binding(" window-1 ", "品牌运营 ", "bitbrowser", ["tiktok"])
    assert body == {
        "provider": "bitbrowser",
        "profileId": "window-1",
        "name": "品牌运营",
        "platforms": ["tiktok"],
    }
    for profile in ("", " ", "win dow"):
        with pytest.raises(ValueError):
            bindings.build_binding(profile, "name", "bitbrowser", ["tiktok"])
    with pytest.raises(ValueError):
        bindings.build_binding("window-1", " ", "bitbrowser", ["tiktok"])
    with pytest.raises(ValueError):
        bindings.build_binding("window-1", "name", "playwright", ["tiktok"])


def test_postiz_rejects_a_url_with_a_path_or_a_multi_id_org():
    for url in ("postiz.example/path", "ftp://postiz.example", "https://user:pw@postiz.example"):
        with pytest.raises(ValueError):
            bindings.Postiz(url, "token", "org-1")
    with pytest.raises(ValueError):
        bindings.Postiz("https://postiz.example", "token", "org\t1")


def test_postiz_escapes_the_org_and_sends_session_headers(monkeypatch):
    client = bindings.Postiz("https://postiz.example", "jwt-1", "org/1")
    sent = {}

    def send(method, path, payload):
        sent.update(method=method, path=path, payload=payload)
        return 200, '{"ok": true}'

    monkeypatch.setattr(client, "_send", send)
    assert client.request("PUT", client.admin + "/bindings", {"profileId": "w"}) == {"ok": True}
    assert client.admin == "/api/admin/browser-publishing/org%2F1"
    assert sent["method"] == "PUT"
    assert sent["path"] == "/api/admin/browser-publishing/org%2F1/bindings"
    assert b'"profileId": "w"' in sent["payload"]


def test_postiz_header_and_error_hint(monkeypatch):
    client = bindings.Postiz("https://postiz.example", "jwt-1", "org-1")
    monkeypatch.setattr(
        client, "_send",
        lambda method, path, payload: (403, '{"message":"Browser publishing is disabled"}'),
    )
    with pytest.raises(bindings.PostizError) as error:
        client.request("PUT", client.admin + "/bindings", {})
    assert "enable --merchant" in str(error.value)


def test_bind_sends_the_payload_and_reports_the_channels():
    client = Recorder(binding_response())
    writes = []
    result = bindings.bind(client, " window-1 ", "品牌运营 ", "bitbrowser", ["tiktok"],
        write=writes.append)
    assert client.calls == [(
        "PUT",
        "/api/admin/browser-publishing/org-1/bindings",
        {"provider": "bitbrowser", "profileId": "window-1", "name": "品牌运营",
            "platforms": ["tiktok"]},
    )]
    assert result["id"] == "binding-1"
    assert "BINDING_ID=binding-1" in writes
    assert "CHANNEL[tiktok]=channel-tiktok" in writes


def test_bind_enables_the_org_first_when_asked():
    client = Recorder(
        {"organizationId": "org-1", "merchantId": "merchant-1", "enabled": True},
        binding_response(),
    )
    bindings.bind(client, "window-1", "品牌运营", "bitbrowser", ["tiktok"],
        enable_org=True, merchant="merchant-1", write=lambda line: None)
    assert [call[:2] for call in client.calls] == [
        ("PUT", "/api/admin/browser-publishing/org-1"),
        ("PUT", "/api/admin/browser-publishing/org-1/bindings"),
    ]
    assert client.calls[0][2] == {"merchantId": "merchant-1", "enabled": True}


def test_bind_rejects_a_response_that_describes_another_profile():
    client = Recorder(binding_response(profileId="window-2"))
    with pytest.raises(ValueError, match="does not match"):
        bindings.bind(client, "window-1", "品牌运营", "bitbrowser", ["tiktok"],
            write=lambda line: None)


def test_operator_binds_only_the_expected_workspace_provider_and_window(tmp_path):
    class Admin(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_PUT(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.server.requests.append((self.path, body["provider"], body["profileId"]))
            reply = binding_response(organizationId=self.headers["showorg"], **{
                key: body[key] for key in ("provider", "profileId")
            })
            reply.update(self.server.override)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(reply).encode())

    def bind_to(admin, namespace):
        return subprocess.run([
            sys.executable, "-IB", Path(bindings.__file__), "bind", "--org", namespace + "-org",
            "--merchant", namespace + "-merchant", "--provider", "bitbrowser",
            "--profile", namespace + "-window", "--name", "Synthetic", "--platforms", "tiktok",
            "--url", f"http://127.0.0.1:{admin.server_port}",
        ], cwd=tmp_path, env={"HOME": str(tmp_path), "POSTIZ_SESSION": "fixture"},
            capture_output=True, timeout=5, text=True)

    with ExitStack() as stack:
        admins = {}
        for namespace in ("dev", "uat"):
            admin = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Admin))
            admin.requests, admin.override = [], {}
            threading.Thread(target=admin.serve_forever, daemon=True).start()
            stack.callback(admin.shutdown)
            admins[namespace] = admin
            assert bind_to(admin, namespace).returncode == 0
        for namespace, admin in admins.items():
            assert admin.requests == [(f"/api/admin/browser-publishing/{namespace}-org/bindings",
                                       "bitbrowser", namespace + "-window")]
        for mismatch in ({"organizationId": "dev-org"}, {"provider": "adspower"}, {"profileId": "dev-window"}):
            admins["uat"].override = mismatch
            result = bind_to(admins["uat"], "uat")
            assert result.returncode != 0 and "BINDING_ID=" not in result.stdout


def test_bind_rejects_a_response_without_the_requested_channel():
    client = Recorder(binding_response(channels=[
        {"id": "channel-instagram", "providerIdentifier": "browser-instagram"},
    ]))
    with pytest.raises(ValueError, match="browser-tiktok"):
        bindings.bind(client, "window-1", "品牌运营", "bitbrowser", ["tiktok"],
            write=lambda line: None)


def test_bind_warns_about_the_local_chrome_flags():
    client = Recorder(binding_response(provider="local-chrome", profileId="alias", channels=[
        {"id": "channel-tiktok", "providerIdentifier": "browser-tiktok"},
    ]))
    writes = []
    bindings.bind(client, "alias", "品牌运营", "local-chrome", ["tiktok"],
        write=writes.append)
    assert any("BROWSER_PUBLISHING_DEV_TEST_TARGETS" in line for line in writes)


def test_unbind_requires_an_inactive_binding():
    client = Recorder({"id": "binding-1", "active": False})
    writes = []
    bindings.unbind(client, " binding-1 ", write=writes.append)
    assert client.calls == [
        ("DELETE", "/api/admin/browser-publishing/org-1/bindings/binding-1", None)
    ]
    assert any("已解绑" in line for line in writes)

    with pytest.raises(ValueError, match="inactive"):
        bindings.unbind(Recorder({"id": "binding-1", "active": True}), "binding-1",
            write=lambda line: None)


def test_unbind_rejects_a_mismatched_id_and_a_blank_id():
    with pytest.raises(ValueError, match="inactive"):
        bindings.unbind(Recorder({"id": "binding-2", "active": False}), "binding-1",
            write=lambda line: None)
    with pytest.raises(ValueError):
        bindings.unbind(Recorder(), " ", write=lambda line: None)


def test_set_enabled_validates_the_merchant_and_the_answer():
    client = Recorder({"organizationId": "org-1", "merchantId": "merchant-1", "enabled": False})
    bindings.set_enabled(client, "merchant-1", False, write=lambda line: None)
    assert client.calls == [
        ("PUT", "/api/admin/browser-publishing/org-1",
            {"merchantId": "merchant-1", "enabled": False})
    ]
    with pytest.raises(ValueError, match="does not match"):
        bindings.set_enabled(Recorder({"merchantId": "other", "enabled": True}),
            "merchant-1", True, write=lambda line: None)
    with pytest.raises(ValueError):
        bindings.set_enabled(Recorder(), "merchant1", True, write=lambda line: None)


def test_read_session_accepts_a_jwt_or_an_auth_header(tmp_path):
    plain = tmp_path / "session"
    plain.write_text("# operator\njwt-plain\n", encoding="utf-8")
    header = tmp_path / "header"
    header.write_text("auth: jwt-header\n", encoding="utf-8")
    assert bindings.read_session(plain) == "jwt-plain"
    assert bindings.read_session(header) == "jwt-header"
    empty = tmp_path / "empty"
    empty.write_text("# nothing\n", encoding="utf-8")
    with pytest.raises(ValueError):
        bindings.read_session(empty)


def test_session_token_prefers_the_flag_then_the_environment(tmp_path, monkeypatch):
    flag = tmp_path / "flag"
    flag.write_text("jwt-flag\n", encoding="utf-8")
    env_file = tmp_path / "env"
    env_file.write_text("jwt-env\n", encoding="utf-8")

    args = type("Args", (), {"session_file": str(flag)})()
    assert bindings.session_token(args) == "jwt-flag"

    monkeypatch.setenv("POSTIZ_SESSION_FILE", str(env_file))
    assert bindings.session_token(type("Args", (), {"session_file": None})()) == "jwt-env"

    monkeypatch.delenv("POSTIZ_SESSION_FILE")
    monkeypatch.setenv("POSTIZ_SESSION", " jwt-env-var ")
    assert bindings.session_token(type("Args", (), {"session_file": None})()) == "jwt-env-var"

    monkeypatch.delenv("POSTIZ_SESSION")
    with pytest.raises(ValueError, match="POSTIZ_SESSION"):
        bindings.session_token(type("Args", (), {"session_file": None})())

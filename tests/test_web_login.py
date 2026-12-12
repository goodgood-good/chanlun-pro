"""使用临时账号验证真实表单、会话身份和注销。"""

import json
import re

from werkzeug.security import generate_password_hash

from chanlun import config
from cl_app import create_app


def test_unicode_account_round_trip(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_PATH", str(tmp_path))
    monkeypatch.setenv("CHANLUN_HTTPS", "0")
    monkeypatch.setenv("CHANLUN_WEB_HOST", "127.0.0.1")
    monkeypatch.setenv("CHANLUN_LOGIN_USERS", json.dumps({
        "测试Ａ": generate_password_hash("offline-test"),
    }))
    app = create_app({"TESTING": True})
    assert app.extensions["runtime_status"]()["status"] == "stopped"
    with app.test_client() as client:
        html = client.get("/login").get_data(as_text=True)
        token = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', html)[1]
        form = {"username": "测试a", "password": "wrong", "csrf_token": token}
        assert "用户名或密码错误" in client.post("/login", data=form).get_data(as_text=True)
        form.update(password="offline-test", next="/screening")
        response = client.post("/login", data=form)
        assert response.status_code == 302 and response.location == "/screening"
        session = client.get("/api/session").get_json()
        assert session["account"]["username"] == "测试a"
        assert client.post("/logout", data={"csrf_token": session["csrf_token"]}).status_code == 302
        assert client.get("/api/session").status_code == 401

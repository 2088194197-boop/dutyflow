from sqlalchemy import select

from app.db import SessionLocal
from app.models import AuditLog
from app.sessions import SESSION_COOKIE

HTML = {"Accept": "text/html"}


def test_anonymous_requests_are_blocked(client):
    root = client.get("/", headers=HTML, follow_redirects=False)
    assert root.status_code == 303
    assert root.headers["location"] == "/login"

    detail = client.get("/incidents/1", headers=HTML, follow_redirects=False)
    assert detail.status_code == 303
    assert detail.headers["location"] == "/login?next=%2Fincidents%2F1"

    api = client.get("/api/v1/incidents")
    assert api.status_code == 401
    assert api.json()["detail"] == "authentication required"

    verify = client.get("/api/v1/audit/verify")
    assert verify.status_code == 401

    login_page = client.get("/login")
    assert login_page.status_code == 200
    assert "值班控制台登录" in login_page.text
    assert "事故值班台" not in login_page.text

    # 浏览器跟随跳转后落在登录页，看不到任何事故内容。
    followed = client.get("/", headers=HTML)
    assert followed.status_code == 200
    assert "值班控制台登录" in followed.text


def test_wrong_credentials_are_rejected_without_a_session(client, credentials):
    wrong_password = client.post(
        "/login",
        data={"username": credentials["username"], "password": "wrong-password-123"},
        follow_redirects=False,
    )
    assert wrong_password.status_code == 401
    assert "账号或密码不正确" in wrong_password.text

    wrong_user = client.post(
        "/login",
        data={"username": "someone-else", "password": credentials["password"]},
        follow_redirects=False,
    )
    assert wrong_user.status_code == 401
    assert "账号或密码不正确" in wrong_user.text

    assert SESSION_COOKIE not in wrong_password.cookies
    assert SESSION_COOKIE not in wrong_user.cookies
    assert client.get("/", headers=HTML, follow_redirects=False).status_code == 303


def test_login_grants_access_and_persists_across_requests(client, credentials):
    response = client.post("/login", data=credentials, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/"
    set_cookie = response.headers.get("set-cookie", "")
    assert "httponly" in set_cookie.lower()
    assert "samesite=lax" in set_cookie.lower()
    assert "path=/" in set_cookie.lower()
    assert SESSION_COOKIE in response.cookies

    page = client.get("/", headers=HTML)
    assert page.status_code == 200
    assert "事故值班台" in page.text
    # 刷新 / 再次请求仍保持登录。
    assert client.get("/", headers=HTML).status_code == 200
    assert client.get("/api/v1/incidents").status_code == 200
    # 已登录访问登录页会被送回控制台。
    again = client.get("/login", headers=HTML, follow_redirects=False)
    assert again.status_code == 303
    assert again.headers["location"] == "/"


def test_login_honors_safe_next_and_blocks_open_redirects(login, client):
    external = login(next_path="https://evil.example/steal")
    assert external.status_code == 303
    assert external.headers["location"] == "/"

    protocol_relative = login(next_path="//evil.example/steal")
    assert protocol_relative.status_code == 303
    assert protocol_relative.headers["location"] == "/"

    internal = login(next_path="/incidents/7?tab=audit")
    assert internal.status_code == 303
    assert internal.headers["location"] == "/incidents/7?tab=audit"

    hostile_get = client.get("/login?next=//evil.example", headers=HTML, follow_redirects=False)
    assert hostile_get.status_code == 303
    assert hostile_get.headers["location"] == "/"


def test_logout_invalidates_server_side_session(client, credentials):
    response = client.post("/login", data=credentials, follow_redirects=False)
    old_cookie = response.cookies[SESSION_COOKIE]
    assert old_cookie

    out = client.get("/logout", headers=HTML, follow_redirects=False)
    assert out.status_code == 303
    assert out.headers["location"] == "/login"

    # 即使客户端保留并重放旧 cookie，服务端会话也已失效。
    replay_page = client.get(
        "/",
        headers={**HTML, "Cookie": f"{SESSION_COOKIE}={old_cookie}"},
        follow_redirects=False,
    )
    assert replay_page.status_code == 303
    assert replay_page.headers["location"] == "/login"

    replay_api = client.get(
        "/api/v1/incidents",
        headers={"Cookie": f"{SESSION_COOKIE}={old_cookie}"},
    )
    assert replay_api.status_code == 401

    assert client.get("/", headers=HTML, follow_redirects=False).status_code == 303


def test_login_and_logout_are_audited(client, login):
    assert login().status_code == 303
    assert client.get("/logout", headers=HTML, follow_redirects=False).status_code == 303

    with SessionLocal() as db:
        entries = list(
            db.execute(select(AuditLog).order_by(AuditLog.id.asc())).scalars().all()
        )
    assert [entry.action for entry in entries] == ["auth.login", "auth.logout"]
    assert all(entry.actor == "user:opsadmin" for entry in entries)
    assert all(entry.incident_id is None for entry in entries)
    assert entries[0].payload_json["username"] == "opsadmin"
    assert entries[0].payload_json["ip"]
    assert "user_agent" in entries[0].payload_json
    assert entries[1].payload_json["username"] == "opsadmin"


def test_unknown_page_renders_styled_404(auth_client):
    page = auth_client.get("/no-such-page", headers=HTML)
    assert page.status_code == 404
    assert "页面不存在" in page.text
    assert "/no-such-page" in page.text

    missing_incident = auth_client.get("/incidents/999999", headers=HTML)
    assert missing_incident.status_code == 404
    assert "页面不存在" in missing_incident.text

    api_missing = auth_client.get("/api/v1/incidents/999999")
    assert api_missing.status_code == 404
    assert api_missing.json()["detail"] == "incident not found"


def test_security_headers_and_no_inline_code(client):
    response = client.get("/login")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "same-origin"
    assert response.headers["cache-control"] == "no-store"
    csp = response.headers["content-security-policy"]
    assert "default-src 'self'" in csp
    assert "script-src 'self'" in csp
    assert "style-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    # 登录页不依赖内联脚本、内联样式或内联事件处理器。
    assert "<script>" not in response.text
    assert "style=" not in response.text
    assert "onclick=" not in response.text


def test_static_assets_are_public_and_cacheable(client):
    css = client.get("/static/app.css")
    assert css.status_code == 200
    assert "text/css" in css.headers.get("content-type", "")
    assert "max-age=3600" in css.headers.get("cache-control", "")

    js = client.get("/static/app.js")
    assert js.status_code == 200
    assert "javascript" in js.headers.get("content-type", "")

    favicon = client.get("/favicon.ico", follow_redirects=False)
    assert favicon.status_code == 307
    assert favicon.headers["location"] == "/static/favicon.svg"

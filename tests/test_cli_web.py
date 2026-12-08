from newcode import cli
from newcode.application import ApplicationService


def test_web_server_binds_only_loopback_and_caps_websocket_frame(monkeypatch):
    calls = []
    app_calls = []
    output = []
    monkeypatch.setitem(__import__("sys").modules, "uvicorn", type("U", (), {"run": staticmethod(lambda *args, **kwargs: calls.append(kwargs))})())
    monkeypatch.setattr("newcode.web.app.create_web_app", lambda application, **kwargs: app_calls.append(kwargs) or type("A", (), {"state": type("S", (), {"access_token": "opaque-token"})()})())
    monkeypatch.setattr(cli, "print", lambda *args, **kwargs: output.append(" ".join(map(str, args))), raising=False)
    assert cli._serve_web(object(), 9321, dev_mode=True) == 0
    assert app_calls == [{"port": 9321, "dev_origin": "http://127.0.0.1:5173"}]
    assert calls[0]["host"] == "127.0.0.1"
    assert calls[0]["port"] == 9321
    assert calls[0]["ws_max_size"] == 64 * 1024
    assert output == [
        "NewCode 网页地址：http://127.0.0.1:9321",
        "NewCode 网页访问令牌：opaque-token",
        "请打开网页并输入令牌连接。",
    ]
    assert "opaque-token" not in output[0]


def test_cli_web_option_reuses_one_application_and_closes_it(monkeypatch):
    built = []
    served = []
    app = ApplicationService(startup_diagnostics=())
    app.register_cleanup("probe", lambda: built.append("closed"), order=1)
    monkeypatch.setattr(cli, "create_cli_application", lambda *args, **kwargs: built.append("created") or app)
    monkeypatch.setattr(cli, "_serve_web", lambda selected, port, *, dev_mode=False: served.append((selected, port, dev_mode)) or 0)
    assert cli.main(["--web", "--web-dev", "--config", "fake.yaml", "--web-port", "8765"]) == 0
    assert built == ["created", "closed"]
    assert served == [(app, 8765, True)]


def test_cli_rejects_invalid_web_port_before_server_start(monkeypatch):
    app = ApplicationService(startup_diagnostics=())
    monkeypatch.setattr(cli, "create_cli_application", lambda *args, **kwargs: app)
    called = []
    monkeypatch.setattr(cli, "_serve_web", lambda *_args: called.append(True) or 0)
    assert cli.main(["--web", "--web-port", "80"]) == 1
    assert called == []


def test_regular_cli_mode_does_not_print_web_hint(monkeypatch, capsys):
    from types import SimpleNamespace

    app = ApplicationService(
        startup_diagnostics=(), provider=object(), session=object(), registry=object(),
        tool_context=object(), config=SimpleNamespace(permission_mode=object()),
        permission_rules=object(), session_archive=object(), memory_service=object(),
        mcp_status_summary="MCP 未配置。", subagent_provider_factory=None,
    )
    monkeypatch.setattr(cli, "create_cli_application", lambda *args, **kwargs: app)
    monkeypatch.setattr(cli, "run_conversation", lambda *_args, **_kwargs: 0)

    assert cli.main(["--config", "fake.yaml"]) == 0
    captured = capsys.readouterr()
    assert "网页地址" not in captured.out + captured.err
    assert "网页访问令牌" not in captured.out + captured.err

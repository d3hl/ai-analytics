from ai_analytics import cli


def test_serve_binds_localhost_only(monkeypatch, tmp_path):
    seen = {}
    monkeypatch.setattr(cli.uvicorn.Server, "run", lambda self: seen.update(
        host=self.config.host, port=self.config.port,
        timeout_graceful_shutdown=self.config.timeout_graceful_shutdown))
    monkeypatch.setattr(cli, "_start_background", lambda *a, **k: (lambda: None))
    rc = cli.main(["serve", "--db", str(tmp_path / "u.db"), "--no-open", "--port", "8799"])
    assert rc == 0
    assert seen["host"] == "127.0.0.1"
    assert seen["port"] == 8799
    assert seen["timeout_graceful_shutdown"] == 3


def test_missing_toml_names_flag(tmp_path, capsys):
    rc = cli.main(["serve", "--db", str(tmp_path / "u.db"), "--prices", str(tmp_path / "nope.toml")])
    assert rc != 0
    assert "--prices" in capsys.readouterr().err

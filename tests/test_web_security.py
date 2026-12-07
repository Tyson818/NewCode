from newcode.web.security import new_access_token, token_matches, valid_web_origin


def test_loopback_origin_host_is_exact_and_token_is_not_reflected():
    token = new_access_token()
    assert len(token) >= 40
    assert token_matches(token, token)
    assert not token_matches(token, "wrong")
    assert valid_web_origin(host="127.0.0.1:8765", origin="http://127.0.0.1:8765", port=8765)
    assert valid_web_origin(host="127.0.0.1:8765", origin="http://127.0.0.1:5173", port=8765,
                            dev_origin="http://127.0.0.1:5173")
    for host, origin in (
        ("localhost:8765", "http://localhost:8765"),
        ("127.0.0.1:8765", "http://127.0.0.1:5174"),
        ("evil.example:8765", "http://127.0.0.1:8765"),
        ("127.0.0.1:8765", None),
    ):
        assert not valid_web_origin(host=host, origin=origin, port=8765)

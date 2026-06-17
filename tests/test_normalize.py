from log_analyzer.parsing.normalize import normalize_message, parse_frame


def test_strips_ids_and_timestamps():
    a = normalize_message("Couldn't find User with 'id'=12345 at 2024-01-15T10:23:45Z")
    b = normalize_message("Couldn't find User with 'id'=98765 at 2024-06-01T03:11:09Z")
    assert a == b
    assert "<NUM>" in a and "<TS>" in a


def test_strips_uuid_ip_hex_email():
    msg = normalize_message(
        "req 3f2504e0-4f89-11d3-9a0c-0305e82c3301 from 10.0.0.5 ptr 0x7fff for a@b.com"
    )
    assert "<UUID>" in msg and "<IP>" in msg and "<HEX>" in msg and "<EMAIL>" in msg


def test_parse_frame_signature_drops_line_number():
    f1 = parse_frame("app/controllers/users_controller.rb:15:in `show'")
    f2 = parse_frame("app/controllers/users_controller.rb:88:in `show'")
    assert f1 and f2
    assert f1["signature"] == f2["signature"]
    assert f1["signature"] == "controllers/users_controller.rb:show"


def test_parse_frame_trims_install_prefix():
    f = parse_frame("/usr/local/lib/ruby/gems/3.2/actionpack-7.0/lib/x.rb:9:in `call'")
    assert f["signature"] == "lib/x.rb:call"


def test_non_frame_returns_none():
    assert parse_frame("Completed 500 Internal Server Error in 23ms") is None

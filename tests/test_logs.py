"""Redaction, log patterns and stack traces."""

from __future__ import annotations

import subprocess

import pytest

from incidentpilot.gitctx import GitRepo
from incidentpilot.logs import PatternMiner, log_changes, mask, parse_line, surprise
from incidentpilot.redact import redact
from incidentpilot.stacktrace import frames, locate, sites

# ------------------------------------------------------------------------- redaction


@pytest.mark.parametrize("text, gone, kept", [
    ("login failed for ana@example.com", "ana@example.com", "login failed for [email]"),
    ("password=hunter2 user=7", "hunter2", "password=[secret] user=7"),
    ('{"api_key": "abc12345678"}', "abc12345678", '{"api_key": "[secret]"}'),
    ("Authorization: Bearer abcdef.123456", "abcdef.123456", "Authorization: "),
    ("connect postgres://svc:pa55@db.internal/orders", "pa55", "postgres://[login]@db.internal/orders"),
    ("key AKIAABCDEFGHIJKLMNOP rejected", "AKIAABCDEFGHIJKLMNOP", "key [key] rejected"),
    ("charging 4111 1111 1111 1111 now", "4111 1111", "charging [card] now"),
    ("client 8.8.8.8 to 10.0.3.7", "8.8.8.8", "client [ip] to 10.0.3.7"),
    ("-----BEGIN RSA PRIVATE KEY-----\nMIIE\n-----END RSA PRIVATE KEY----- x", "MIIE", "[private key] x"),
])
def test_secrets_and_people_are_removed(text, gone, kept):
    out = redact(text)
    assert gone not in out and kept in out
    assert redact(out) == out


@pytest.mark.parametrize("text", [
    "token_count=512 max_tokens: 16000", "unexpected token: foo at line 3", "order 1234567890123456 shipped",
    "version 1.2.3.4000", "took 1234.5678 ms", "commit 9fceb02d0ae598e95dc970b74767f19372d61af8",
])
def test_ordinary_text_is_left_alone(text):
    assert redact(text) == text


# -------------------------------------------------------------------------- patterns


def test_lines_that_differ_only_in_details_are_one_pattern():
    miner = PatternMiner()
    ids = {miner.add(f"GET /cart/{i} from 10.0.0.{i} took {i * 3}ms", "info") for i in range(40)}
    assert len(ids) == 1
    assert miner.add("connection refused by inventory:8080", "error") not in ids


def test_the_status_code_is_part_of_the_message():
    assert mask("upstream returned status 503 after 1200ms") == "upstream returned status 503 after <*>"
    assert mask("status=200") != mask("status=500")


def test_words_that_vary_become_wildcards_without_losing_the_level():
    miner = PatternMiner()
    a = miner.add("user alice could not reserve item in warehouse north", "warn")
    b = miner.add("user bob could not reserve item in warehouse north", "warn")
    c = miner.add("user bob could not reserve item in warehouse north", "error")
    assert a == b != c
    assert miner.patterns[a].text == "user <*> could not reserve item in warehouse north"


@pytest.mark.parametrize("raw, level, message", [
    ('{"severity":"error","message":"charge failed","error":"deadline"}', "error", "charge failed: deadline"),
    ("2026-01-01 10:00:00 WARN pool at 90%", "warn", "2026-01-01 10:00:00 WARN pool at 90%"),
    ("java.lang.NullPointerException: x", "error", "java.lang.NullPointerException: x"),
    ("served 200 in 3ms", "info", "served 200 in 3ms"),
    ("{not json}", "info", "{not json}"),
])
def test_levels_are_found_in_json_and_in_text(raw, level, message):
    assert parse_line(raw) == (level, message)


def test_what_is_new_outranks_what_is_merely_common():
    miner = PatternMiner()
    noise = miner.add("cache miss for key", "warn")
    chatter = miner.add("request served", "info")
    crash = miner.add("NullPointerException in OrderService", "error")
    found = log_changes({("a", noise): (600, 52, 0), ("a", chatter): (6000, 900, 0), ("b", crash): (0, 40, 7)},
                        miner.patterns, 60, 5)
    assert found[0].service == "b" and found[0].kind == "new" and found[0].count == 40
    assert "cache miss for key" not in [c.pattern for c in found]      # 10 a minute, as always


def test_a_service_going_silent_is_noticed():
    assert surprise(600, 60, 0, 5) < -50
    assert surprise(0, 60, 0, 5) == 0
    assert abs(surprise(600, 60, 50, 5)) < 1


# ---------------------------------------------------------------------- stack traces


PYTHON = '''Traceback (most recent call last):
  File "/usr/local/lib/python3.13/site-packages/flask/app.py", line 880, in dispatch
    return view()
  File "/app/src/cart/api.py", line 12, in checkout
    total(items)
  File "/app/src/cart/pricing.py", line 3, in total
    return sum(i.price for i in items)
AttributeError: 'NoneType' object has no attribute 'price'
'''


@pytest.mark.parametrize("text, first", [
    (PYTHON, ("/app/src/cart/pricing.py", 3, "total")),
    ("java.lang.NullPointerException\n\tat org.springframework.web.X.run(X.java:9)\n"
     "\tat order.service.OrderServiceImpl$1.create(OrderServiceImpl.java:142)",
     ("order/service/OrderServiceImpl.java", 142, "order.service.OrderServiceImpl$1.create")),
    ("TypeError: x\n    at node:internal/main:1:1\n    at getCart (/usr/src/app/lib/cart.js:33:7)",
     ("/usr/src/app/lib/cart.js", 33, "getCart")),
    ("panic: nil map\n\ngoroutine 1 [running]:\nmain.main()\n\t/src/cmd/main.go:27 +0x1d",
     ("/src/cmd/main.go", 27, "")),
    ("   at Shop.Cart.Add(String id) in /src/cart/CartStore.cs:line 51", ("/src/cart/CartStore.cs", 51, "Shop.Cart.Add")),
    ("app/models/order.rb:8:in `total'", ("app/models/order.rb", 8, "total")),
])
def test_the_failing_frame_comes_first(text, first):
    f = frames(text)[0]
    assert (f.path, f.line, f.function) == first


def test_plain_text_has_no_frames():
    assert frames("could not open /etc/app/config.yaml: line 3 is bad") == []


def test_container_paths_find_their_file_unless_it_is_ambiguous():
    files = ["services/cart/src/cart/pricing.py", "services/order/src/order/pricing.py", "README.md"]
    assert locate("/app/src/cart/pricing.py", files) == files[0]
    assert locate("/x/pricing.py", files) is None


def test_a_trace_leads_to_the_commit_that_wrote_the_line(tmp_path):
    def git(*args):
        return subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                              capture_output=True, text=True, check=True).stdout.strip()
    git("init", "-q")
    source = tmp_path / "services/cart/src/cart/pricing.py"
    source.parent.mkdir(parents=True)
    source.write_text("def total(items):\n    # sum\n    return 0\n")
    git("add", "."), git("commit", "-qm", "first")
    source.write_text("def total(items):\n    # sum\n    return sum(i.price for i in items)\n")
    git("commit", "-qam", "second")
    guilty = git("rev-parse", "HEAD")
    (tmp_path / "other.txt").write_text("x")
    git("add", "."), git("commit", "-qm", "third")

    found = sites(GitRepo(tmp_path), PYTHON)
    assert [(s.path, s.line, s.sha) for s in found] == [("services/cart/src/cart/pricing.py", 3, guilty)]
    assert sites(GitRepo(tmp_path), "nothing here") == []

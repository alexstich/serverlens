from __future__ import annotations

import itertools
import json
import threading
import time

import pytest

from serverlens.config import Config
from serverlens.module import line_search
from serverlens.module.journal_reader import JournalReader
from serverlens.module.line_search import LinePattern, search_lines
from serverlens.module.log_reader import LogReader
from serverlens.security.log_masker import LogMasker
from serverlens.security.redactor import Redactor

EMAIL = {"pattern": r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", "replacement": "[EMAIL]"}


@pytest.fixture
def reader(tmp_path):
    lines = [
        json.dumps({"event": "final", "text": "секретная фраза", "ts": "2026-01-01T10:00:00"}, ensure_ascii=False),
        json.dumps({"event": "nested", "ctx": [{"Text": "секретная два"}], "ts": "2026-01-01T10:00:01"}, ensure_ascii=False),
        'api | {"event": "cut", "text": "секретная \\"три',
        "2026-01-01T10:00:02 plain error for user@example.com",
    ]
    (tmp_path / "app.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
    source = {"path": str(tmp_path), "type": "directory", "pattern": "*.log"}
    return LogReader(Config({"logs": {"sources": [
        {**source, "name": "masked", "mask_fields": ["text"], "redact": [EMAIL]},
        {**source, "name": "raw"},
    ]}}))


def call(reader, tool, **args):
    return reader.handle_tool_call(tool, args)["content"][0]["text"]


@pytest.mark.parametrize("tool,args", [
    ("logs_tail", {}),
    ("logs_search", {"query": ".", "regex": True}),
    ("logs_time_range", {"from": "2026-01-01T00:00:00", "to": "2026-01-02T00:00:00"}),
])
def test_every_reading_tool_masks(reader, tool, args):
    out = call(reader, tool, source="masked/app.log", **args)
    assert "секретная" not in out and "user@example.com" not in out
    assert "[MASKED]" in out and "[EMAIL]" in out
    assert '"event": "final"' in out


@pytest.mark.parametrize("query", ["секретная", "user@example.com"])
def test_search_cannot_probe_for_hidden_values(reader, query):
    assert call(reader, "logs_search", source="masked/app.log", query=query).startswith("No matches")
    assert query in call(reader, "logs_search", source="raw/app.log", query=query)


def test_source_without_rules_is_untouched(reader):
    out = call(reader, "logs_tail", source="raw/app.log")
    assert "секретная фраза" in out and "user@example.com" in out


def masker(fields=(), redact=()):
    return LogMasker(list(fields), list(redact))


@pytest.mark.parametrize("line", [
    'api | {"text": ["secret one", "secret two"], "a": 1}',
    'api | {"text": {"a": "secret w b"}, "a": 1}',
    '[{"text": ["secret one", "secret two"]}]',
    'api | {"a": 1, "text": ["secret one", "secret',
    '{"a": 1, "text": secret one}',
    r'{"msg": "{\"text\": \"secret \\\"x\\\" y\"}", "a": 1}',
    r'{"msg": "{\"text\": [\"secret x\", \"secret y\"]}", "a": 1}',
    r'{"m": "{\"n\": \"{\\\"text\\\": \\\"secret x\\\"}\"}", "a": 1}',
    r'api | {"a": 1, "msg": "{\"text\": \"secret x',
    r'{"\u0074ext": 1, "a": 1, "TEXT": "secret"}',
])
def test_hidden_value_never_leaks(line):
    out = masker(["text"]).mask(line)
    assert "secret" not in out and "[MASKED]" in out
    if line.startswith("{") and line != '{"a": 1, "text": secret one}':
        assert json.loads(out)["a"] == 1


def test_escaped_non_ascii_field_name():
    line = json.dumps({"текст": "secret", "a": 1})
    assert "secret" not in masker(["Текст"]).mask(line)


def test_only_hidden_values_change():
    line = '{"level":"error","text":"x","path":"\\/a","n":1.50,"cut":"abc \\ud83d"}'
    assert masker(["text"]).mask(line) == line.replace('"x"', '"[MASKED]"')


def test_lone_surrogate_stays_encodable():
    line = r'{"cut":"я \ud83d","msg":"{\"text\":\"x\",\"cut\":\"\ud83d\"}"}'
    out = masker(["text"]).mask(line)
    out.encode("utf-8")
    assert json.loads(json.loads(out)["msg"])["text"] == "[MASKED]"


@pytest.mark.parametrize("line", [
    '{"password": "hunter2 x", "db_password":"hunter2", "api_key": "hunter2", "session": "hunter2", "a": 1}',
    "password=hunter2 session=hunter2",
    r'{"msg": "{\"token\": \"hunter2 x\"}"}',
])
def test_secrets_are_redacted_in_json_and_text(line):
    out = masker(redact=["session"]).mask(line)
    assert "hunter2" not in out
    if line.startswith("{"):
        assert json.loads(out).get("a", 1) == 1


@pytest.mark.parametrize("text,expected", [
    ("password = 'a b' # note", "password: [REDACTED] # note"),
    ('{"password": "a b", "user": "x"}', '{"password": "[REDACTED]", "user": "x"}'),
    ("'password' => 'a b', 'user' => 'x'", "'password' => '[REDACTED]', 'user' => 'x'"),
    ('pass="ab"cd', "pass: [REDACTED]"),
    ('"max_tokens": 5', '"max_tokens": 5'),
])
def test_redactor_handles_quotes(text, expected):
    assert Redactor().redact(text) == expected


def test_source_name_with_slash_is_masked(tmp_path):
    path = tmp_path / "a.log"
    path.write_text('{"text":"secret"}\n')
    reader = LogReader(Config({"logs": {"sources": [
        {"name": "nginx/access", "path": str(path), "mask_fields": "text"},
    ]}}))
    assert call(reader, "logs_tail", source="nginx/access") == '{"text":"[MASKED]"}'


@pytest.mark.parametrize("rules", [
    {"mask_fields": {"a": 1}}, {"mask_fields": [1]}, {"mask_fields": 5},
    {"redact": 5}, {"redact": [{"pattern": "x"}]}, {"redact": [{"pattern": "(", "replacement": ""}]},
])
def test_malformed_rules_are_a_config_error(rules):
    stdio = {"server": {"transport": "stdio"}}
    with pytest.raises(RuntimeError, match="logs source 'a'"):
        Config({**stdio, "logs": {"sources": [{"name": "a", "path": "/a", **rules}]}})._validate()
    with pytest.raises(RuntimeError, match="journal"):
        Config({**stdio, "journal": rules})._validate()


def test_search_finds_compact_json(tmp_path):
    path = tmp_path / "a.log"
    path.write_text('{"level":"error","text":"x"}\n')
    reader = LogReader(Config({"logs": {"sources": [{"name": "m", "path": str(path), "mask_fields": ["text"]}]}}))
    for query in ('"level":"error"', '"text":"[MASKED]"'):
        assert call(reader, "logs_search", source="m", query=query) == '{"level":"error","text":"[MASKED]"}'


def test_plain_search_reaches_the_end_of_a_large_masked_log():
    line = json.dumps({"level": "info", "text": "x", "msg": "y" * 200})
    lines = itertools.chain(itertools.repeat(line, 700_000), ["needle"])
    assert search_lines(lines, "needle", None, 10, masker(["text"])) == ["needle"]


def test_docker_search_has_a_time_limit(monkeypatch):
    monkeypatch.setattr(line_search, "SEARCH_TIMEOUT", 0.05)
    reader = LogReader(Config({"logs": {"sources": [
        {"name": "d", "type": "docker", "container": "c", "mask_fields": ["text"]},
    ]}}))
    reader._docker_logs = lambda *_a, **_k: '{"text": "x"}\n' * 200_000
    assert "[TIMEOUT" in call(reader, "logs_search", source="d", query="zzz", regex=True)


def test_slow_regex_stops_and_does_not_block_other_threads(monkeypatch):
    monkeypatch.setattr(line_search, "SEARCH_TIMEOUT", 0.5)
    pattern = LinePattern(r"^(a|aa)+$")
    worker = threading.Thread(target=search_lines, args=(["a" * 60 + "!"], "", pattern, 10))
    start = last = time.monotonic()
    longest = 0.0
    worker.start()
    while worker.is_alive():
        time.sleep(0.01)
        now = time.monotonic()
        longest, last = max(longest, now - last), now
    assert 0.4 < time.monotonic() - start < 2 and longest < 0.3


def test_journal_uses_its_own_rules():
    line = '2026-01-01T10:00:00 host app[1]: {"email":"a@b.c","ok":1}'
    reader = JournalReader(
        Config({"journal": {"enabled": True, "allowed_units": ["app"], "mask_fields": ["email"]}}),
        lambda _cmd: line + "\n",
    )
    for tool, args in (("journal_tail", {}), ("journal_search", {"query": '"ok":1'})):
        assert call(reader, tool, unit="app", **args) == line.replace("a@b.c", "[MASKED]")
    assert call(reader, "journal_search", unit="app", query="a@b.c").startswith("No matches")

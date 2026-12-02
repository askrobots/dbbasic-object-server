"""A failed ai_usage write never turns a successful chat into a 500.

When the permission policy file is unparseable and no ai_usage schema exists,
the server's own usage-row write used to raise after the provider call had
succeeded, and the user got a 500 instead of the reply. Recording usage is
bookkeeping: failures are logged and the reply is still delivered. No
permission check is relaxed -- the write is simply allowed to fail.
"""

import json
import logging

import object_permission_store
import object_records
import object_server
from ai_fakes import anthropic_message, chat_server, install_fake_transport, text_block
from test_object_server import request


def _chat(headers):
    return request(
        "/api/ai/chat", method="POST",
        body=json.dumps({"message": "hi"}).encode(), headers=headers,
    )


def test_broken_policy_and_no_usage_schema_still_returns_the_reply(tmp_path, monkeypatch, caplog):
    data_dir, headers = chat_server(tmp_path, monkeypatch)
    monkeypatch.setenv(object_server.PERMISSION_ENFORCEMENT_ENV, "true")
    (data_dir / "schemas" / "ai_usage.json").unlink()
    object_permission_store.policy_path(data_dir).parent.mkdir(parents=True, exist_ok=True)
    object_permission_store.policy_path(data_dir).write_text("{not json")
    install_fake_transport(monkeypatch, [anthropic_message([text_block("hello there")])])

    with caplog.at_level(logging.WARNING):
        status, _, payload = _chat(headers)

    assert status == 200, payload
    assert payload["reply"] == "hello there"
    assert any("ai_usage" in r.getMessage() for r in caplog.records)


def test_a_raising_usage_write_is_logged_not_fatal(tmp_path, monkeypatch, caplog):
    data_dir, headers = chat_server(tmp_path, monkeypatch)
    install_fake_transport(monkeypatch, [anthropic_message([text_block("still here")])])
    real = object_records.create_collection_record

    def boom(collection, *args, **kwargs):
        if collection == "ai_usage":
            raise RuntimeError("disk on fire")
        return real(collection, *args, **kwargs)

    monkeypatch.setattr(object_records, "create_collection_record", boom)
    with caplog.at_level(logging.WARNING):
        status, _, payload = _chat(headers)
    assert status == 200 and payload["reply"] == "still here"
    assert any("ai_usage" in r.getMessage() for r in caplog.records)

"""Prompt-cache tokens are counted, recorded and priced -- or left unpriced.

Anthropic reports cached prompt tokens beside ``input_tokens``, not inside
it. Before this, a turn that hit the cache was recorded with only its
small uncached remainder, so ai_usage understated both the tokens and the
spend. A cache rate nobody has entered is unknown, not zero: such a turn
gets a null cost (its tokens still recorded), the same rule a model with
no price row already follows.
"""

import csv
import json
from pathlib import Path

import object_ai
import object_records
from ai_fakes import (
    PRICES_HEADER,
    anthropic_message,
    chat_server,
    install_fake_transport,
    text_block,
    tool_block,
)
from test_object_server import request

SEED = Path(__file__).resolve().parents[1] / "packages" / "app-settings" / "seed" / "ai_prices.tsv"

CACHED_USAGE = {
    "input_tokens": 1_000,
    "output_tokens": 2_000,
    "cache_creation_input_tokens": 0,
    "cache_read_input_tokens": 3_000_000,
}


def test_run_chat_sums_cache_tokens_across_rounds_and_tracks_largest_prompt():
    responses = [
        anthropic_message([tool_block("global_search", {"query": "x"})], stop_reason="tool_use",
                          usage={"input_tokens": 100, "output_tokens": 10,
                                 "cache_creation_input_tokens": 5_000,
                                 "cache_read_input_tokens": 0}),
        anthropic_message([text_block("done")],
                          usage={"input_tokens": 300, "output_tokens": 20,
                                 "cache_creation_input_tokens": 0,
                                 "cache_read_input_tokens": 5_000}),
    ]
    result = object_ai.run_chat(
        send_http=lambda url, headers, body: responses.pop(0),
        dispatch_tool=lambda name, arguments: {"http_status": 200, "response": {}},
        service="anthropic", model="claude-haiku-5-5", key="sk-test",
        message="find x",
    )
    assert result["usage"] == {
        "input_tokens": 400,
        "output_tokens": 30,
        "cache_creation_input_tokens": 5_000,
        "cache_read_input_tokens": 5_000,
        # Not a sum: the bigger of 5,100 and 5,300.
        "largest_prompt_tokens": 5_300,
    }


def test_cache_read_tokens_are_priced_at_the_cache_read_rate():
    row = {"input_per_million_cents": 200, "output_per_million_cents": 1000,
           "cache_read_per_million_cents": 10, "cache_write_per_million_cents": ""}
    # 1K*200 + 2K*1000 + 3M*10 = 200,000 + 2,000,000 + 30,000,000 = 32,200,000 -> 32c
    assert object_ai.cost_cents_for_usage(dict(CACHED_USAGE), row) == 32


def test_unknown_cache_rate_makes_the_cost_null_not_free():
    row = {"input_per_million_cents": 200, "output_per_million_cents": 1000,
           "cache_read_per_million_cents": "", "cache_write_per_million_cents": ""}
    assert object_ai.cost_cents_for_usage(dict(CACHED_USAGE), row) is None
    # A row from before the cache columns existed reads the same way.
    old_row = {"input_per_million_cents": 200, "output_per_million_cents": 1000}
    assert object_ai.cost_cents_for_usage(dict(CACHED_USAGE), old_row) is None
    writes = dict(CACHED_USAGE, cache_read_input_tokens=0, cache_creation_input_tokens=50)
    assert object_ai.cost_cents_for_usage(writes, row) is None


def test_unknown_cache_rate_does_not_matter_when_the_turn_used_no_cache():
    row = {"input_per_million_cents": 10, "output_per_million_cents": 50,
           "cache_read_per_million_cents": "", "cache_write_per_million_cents": ""}
    usage = {"input_tokens": 1_000_000, "output_tokens": 1_000_000}
    assert object_ai.cost_cents_for_usage(usage, row) == 60


def test_a_prompt_over_the_rows_limit_is_unpriced_rather_than_underpriced():
    """Claude Haiku 5.5 costs 5x more per token above 100K prompt tokens.
    The table holds one rate per row, so a turn with a request past the
    line gets a null cost instead of the lower rate."""
    row = {"input_per_million_cents": 10, "output_per_million_cents": 50,
           "price_max_prompt_tokens": "100000"}
    under = {"input_tokens": 100_000, "output_tokens": 10, "largest_prompt_tokens": 100_000}
    over = {"input_tokens": 100_001, "output_tokens": 10, "largest_prompt_tokens": 100_001}
    assert object_ai.cost_cents_for_usage(under, row) == 1
    assert object_ai.cost_cents_for_usage(over, row) is None


def test_compute_cost_cents_keeps_its_two_argument_form():
    """The template runner and older callers pass only input/output."""
    row = {"input_per_million_cents": 100, "output_per_million_cents": 500}
    assert object_ai.compute_cost_cents(2_500_000, 1_500_000, row) == 1000


def test_seeded_cache_rates_are_only_the_known_ones():
    with SEED.open(newline="", encoding="utf-8") as handle:
        rows = {r["model"]: r for r in csv.DictReader(handle, delimiter="\t")}
    assert rows["claude-sonnet-5-5"]["cache_read_per_million_cents"] == "10"
    assert rows["claude-opus-5-5"]["cache_read_per_million_cents"] == "20"
    assert rows["claude-haiku-5-5"]["price_max_prompt_tokens"] == "100000"
    known = {("claude-sonnet-5-5", "cache_read_per_million_cents"),
             ("claude-opus-5-5", "cache_read_per_million_cents"),
             ("claude-haiku-5-5", "price_max_prompt_tokens")}
    for model, row in rows.items():
        for field in ("cache_read_per_million_cents", "cache_write_per_million_cents",
                      "price_max_prompt_tokens"):
            if (model, field) not in known:
                assert row[field] == "", (model, field)


def test_endpoint_records_cache_tokens_and_prices_them(tmp_path, monkeypatch):
    data_dir, headers = chat_server(
        tmp_path, monkeypatch,
        prices_tsv=PRICES_HEADER
        + "p1\tanthropic\tclaude-sonnet-5-5\t200\t1000\t10\t\t\t2026-12-01\n",
    )
    install_fake_transport(monkeypatch, [
        anthropic_message([text_block("cached hello")], usage=dict(CACHED_USAGE)),
    ])
    status, _, chat = request(
        "/api/ai/chat", method="POST", headers=headers,
        body=json.dumps({"message": "hi", "model": "anthropic:claude-sonnet-5-5"}).encode(),
    )
    assert status == 200, chat
    assert chat["usage"]["cache_read_input_tokens"] == 3_000_000
    assert chat["usage"]["cost_cents"] == 32
    [row] = object_records.read_collection_records("ai_usage", base_dir=data_dir)
    assert row["tokens_in"] == "1000"
    assert row["tokens_cache_read"] == "3000000"
    assert row["tokens_cache_write"] == "0"
    assert row["cost_cents"] == "32"


def test_endpoint_records_tokens_with_null_cost_when_cache_rate_unknown(tmp_path, monkeypatch):
    data_dir, headers = chat_server(
        tmp_path, monkeypatch,
        prices_tsv=PRICES_HEADER
        + "p1\tanthropic\tclaude-haiku-5-5\t10\t50\t\t\t100000\t2026-12-01\n",
    )
    usage = {"input_tokens": 50, "output_tokens": 20,
             "cache_creation_input_tokens": 4_000, "cache_read_input_tokens": 0}
    install_fake_transport(monkeypatch, [anthropic_message([text_block("hi")], usage=usage)])
    status, _, chat = request(
        "/api/ai/chat", method="POST", headers=headers,
        body=json.dumps({"message": "hi"}).encode(),
    )
    assert status == 200, chat
    assert chat["usage"]["cost_cents"] is None
    [row] = object_records.read_collection_records("ai_usage", base_dir=data_dir)
    assert row["tokens_cache_write"] == "4000"
    assert row.get("cost_cents", "") == ""

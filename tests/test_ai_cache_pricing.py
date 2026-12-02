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


def _seed_rows():
    with SEED.open(newline="", encoding="utf-8") as handle:
        return {r["model"]: r for r in csv.DictReader(handle, delimiter="\t")}


def _ceil_cents(numerator, denominator):
    return -(-numerator // denominator)


def test_seeded_5_5_cache_rates_follow_the_published_multipliers_rounded_up():
    """Reads 0.05x input, 5-minute writes 1.25x input, rounded UP to whole
    cents so a recorded cost never under-reports. The Sonnet and Opus read
    rates are also the published prices."""
    rows = _seed_rows()
    for model in ("claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5"):
        row = rows[model]
        cents_in = int(row["input_per_million_cents"])
        read = int(row["cache_read_per_million_cents"])
        write = int(row["cache_write_per_million_cents"])
        assert read == _ceil_cents(cents_in * 5, 100), model
        assert write == _ceil_cents(cents_in * 125, 100), model
        assert read * 100 >= cents_in * 5 and write * 100 >= cents_in * 125
    assert (rows["claude-haiku-5-5"]["cache_read_per_million_cents"],
            rows["claude-haiku-5-5"]["cache_write_per_million_cents"]) == ("1", "13")
    assert (rows["claude-sonnet-5-5"]["cache_read_per_million_cents"],
            rows["claude-sonnet-5-5"]["cache_write_per_million_cents"]) == ("10", "250")
    assert (rows["claude-opus-5-5"]["cache_read_per_million_cents"],
            rows["claude-opus-5-5"]["cache_write_per_million_cents"]) == ("20", "500")
    assert rows["claude-haiku-5-5"]["price_max_prompt_tokens"] == "100000"


def test_older_rows_keep_blank_cache_rates():
    for model, row in _seed_rows().items():
        if model.endswith("-5-5"):
            continue
        assert row["cache_read_per_million_cents"] == "", model
        assert row["cache_write_per_million_cents"] == "", model
        assert row["price_max_prompt_tokens"] == "", model


def test_a_cached_haiku_5_5_turn_now_has_a_cost():
    row = _seed_rows()["claude-haiku-5-5"]
    usage = {"input_tokens": 2_000, "output_tokens": 1_000,
             "cache_creation_input_tokens": 0, "cache_read_input_tokens": 90_000,
             "largest_prompt_tokens": 92_000}
    # 2K*10 + 1K*50 + 90K*1 = 20,000 + 50,000 + 90,000 = 160,000 -> 0c (floored once)
    assert object_ai.cost_cents_for_usage(usage, row) == 0
    big = {"input_tokens": 20_000_000, "output_tokens": 4_000_000,
           "cache_creation_input_tokens": 0, "cache_read_input_tokens": 60_000_000,
           "largest_prompt_tokens": 90_000}
    # 20M*10 + 4M*50 + 60M*1 = 200M + 200M + 60M = 460M -> 460c
    assert object_ai.cost_cents_for_usage(big, row) == 460


def test_a_first_turn_cache_write_on_sonnet_5_5_now_has_a_cost():
    row = _seed_rows()["claude-sonnet-5-5"]
    usage = {"input_tokens": 500, "output_tokens": 800,
             "cache_creation_input_tokens": 3_000_000, "cache_read_input_tokens": 0,
             "largest_prompt_tokens": 3_000_500}
    # 500*200 + 800*1000 + 3M*250 = 100,000 + 800,000 + 750,000,000 = 750,900,000 -> 750c
    assert object_ai.cost_cents_for_usage(usage, row) == 750


def test_endpoint_prices_a_cached_haiku_5_5_turn_from_the_seeded_row(tmp_path, monkeypatch):
    row = _seed_rows()["claude-haiku-5-5"]
    line = "\t".join(row[k] for k in (
        "id", "provider", "model", "input_per_million_cents", "output_per_million_cents",
        "cache_read_per_million_cents", "cache_write_per_million_cents",
        "price_max_prompt_tokens", "effective_date"))
    data_dir, headers = chat_server(tmp_path, monkeypatch, prices_tsv=PRICES_HEADER + line + "\n")
    # The default model, reading and writing cache, prompt under 100K tokens.
    usage = {"input_tokens": 10_000, "output_tokens": 2_000_000,
             "cache_creation_input_tokens": 9_000, "cache_read_input_tokens": 80_000}
    install_fake_transport(monkeypatch, [anthropic_message([text_block("hi")], usage=usage)])
    status, _, chat = request("/api/ai/chat", method="POST", headers=headers,
                              body=json.dumps({"message": "hi"}).encode())
    assert status == 200, chat
    # 10K*10 + 2M*50 + 80K*1 + 9K*13 = 100,000 + 100,000,000 + 80,000 + 117,000
    # = 100,297,000 -> 100c
    assert chat["usage"]["cost_cents"] == 100
    [recorded] = object_records.read_collection_records("ai_usage", base_dir=data_dir)
    assert recorded["cost_cents"] == "100"
    assert recorded["tokens_cache_read"] == "80000" and recorded["tokens_cache_write"] == "9000"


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

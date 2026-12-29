import json
import subprocess
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest import mock

import pytest

import ai_token_rpg as rpg


def write_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")


def usage(**values):
    record = rpg.empty_usage()
    record.update(values)
    return record


def test_parse_date_uses_configured_timezone():
    assert rpg.parse_date("2026-07-17T16:00:00Z", "Asia/Seoul") == "2026-07-18"
    assert rpg.parse_date("bad", "Asia/Seoul") is None


def test_legacy_store_migrates_to_claude_provider():
    legacy = {
        "tz": "Asia/Seoul",
        "days": {
            "2026-06-13": {
                "input": 10,
                "output": 20,
                "cache_creation": 30,
                "cache_read": 40,
                "records": 1,
                "cost": 1.25,
            }
        },
    }
    store = rpg.normalize_store(legacy)
    assert store["tracked_since"] == "2026-06-13"
    assert store["days"]["2026-06-13"]["claude"]["cache_read"] == 40
    assert rpg.provider_tokens("claude", store["days"]["2026-06-13"]["claude"]) == 100


def test_merge_is_monotonic_when_old_logs_disappear():
    old = {
        "days": {"2026-07-20": {"codex": usage(input=100, output=20, records=2)}}
    }
    partial_rescan = {
        "days": {"2026-07-20": {"codex": usage(input=60, output=10, records=1)}}
    }
    merged = rpg.merge_stores(old, partial_rescan)
    record = merged["days"]["2026-07-20"]["codex"]
    assert record["input"] == 100
    assert record["output"] == 20
    assert record["records"] == 2


def test_aggregate_claude_deduplicates_and_counts_cache(tmp_path):
    rows = [
        {
            "timestamp": "2026-07-20T01:00:00Z",
            "requestId": "request-1",
            "message": {
                "id": "message-1",
                "model": "claude-opus-4-8",
                "usage": {
                    "input_tokens": 10,
                    "output_tokens": 20,
                    "cache_creation": {
                        "ephemeral_5m_input_tokens": 30,
                        "ephemeral_1h_input_tokens": 40,
                    },
                    "cache_read_input_tokens": 50,
                },
            },
        }
    ]
    write_jsonl(tmp_path / "project" / "session.jsonl", rows + rows)
    days = rpg.aggregate_claude(tmp_path)
    record = days["2026-07-20"]
    assert record["input"] == 10
    assert record["output"] == 20
    assert record["cache_creation"] == 70
    assert record["cache_read"] == 50
    assert record["records"] == 1
    assert record["cost"] > 0


def codex_rows():
    return [
        {
            "timestamp": "2026-07-19T14:00:00Z",
            "type": "session_meta",
            "payload": {"id": "session-1", "source": "cli"},
        },
        {
            "timestamp": "2026-07-19T14:01:00Z",
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "total_token_usage": {
                        "input_tokens": 100,
                        "cached_input_tokens": 80,
                        "output_tokens": 20,
                        "reasoning_output_tokens": 5,
                        "total_tokens": 120,
                    }
                },
            },
        },
        {
            "timestamp": "2026-07-19T16:01:00Z",
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "total_token_usage": {
                        "input_tokens": 160,
                        "cached_input_tokens": 100,
                        "output_tokens": 35,
                        "reasoning_output_tokens": 8,
                        "total_tokens": 195,
                    }
                },
            },
        },
    ]


def test_aggregate_codex_diffs_cumulative_and_deduplicates_archived_copy(tmp_path):
    rows = codex_rows()
    write_jsonl(tmp_path / "sessions" / "2026" / "07" / "session.jsonl", rows)
    write_jsonl(tmp_path / "archived_sessions" / "session-copy.jsonl", rows)

    days = rpg.aggregate_codex(tmp_path, "Asia/Seoul")
    first = days["2026-07-19"]
    second = days["2026-07-20"]

    assert first["input"] == 100
    assert first["output"] == 20
    assert second["input"] == 60
    assert second["output"] == 15
    assert first["cached_input"] + second["cached_input"] == 100
    assert first["reasoning_output"] + second["reasoning_output"] == 8
    assert first["records"] + second["records"] == 2
    # Cached input and reasoning output are detail fields, not additive totals.
    assert sum(rpg.provider_tokens("codex", value) for value in days.values()) == 195


def test_codex_parser_ignores_partial_and_non_usage_lines(tmp_path):
    path = tmp_path / "sessions" / "session.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "x"}})
        + "\n"
        + json.dumps({"type": "response_item", "payload": {"message": "private"}})
        + "\n{partial",
        encoding="utf-8",
    )
    assert rpg.aggregate_codex(tmp_path) == {}


def test_level_curve_matches_current_example():
    state = rpg.level_state(2_875_254_193)
    assert state["level"] == 54
    assert state["progress"] == pytest.approx(0.4787906, rel=1e-5)
    assert state["remaining"] == 123_888_453


def test_level_200_requires_one_trillion_tokens():
    almost = rpg.level_state(rpg.MAX_TOKENS - 1)
    maximum = rpg.level_state(rpg.MAX_TOKENS)
    assert almost["level"] == 199
    assert almost["maxed"] is False
    assert maximum == {"level": 200, "progress": 1.0, "remaining": 0, "maxed": True}
    assert rpg.render_gauge(maximum).startswith("MAX " + "💠" * 10)


@pytest.mark.parametrize(
    ("level", "symbol"),
    [(1, "🟩"), (20, "🟦"), (40, "🟪"), (70, "🟨"), (100, "🟧"), (150, "🟥"), (200, "💠")],
)
def test_gauge_color_changes_by_level(level, symbol):
    assert rpg.gauge_symbol(level) == symbol


@pytest.mark.parametrize(
    ("claude_share", "codex_share", "expected"),
    [(0.9, 0.1, "Context Mage"), (0.1, 0.9, "Code Knight"), (0.5, 0.5, "Dual Caster")],
)
def test_character_class_uses_provider_affinity(claude_share, codex_share, expected):
    assert rpg.character_class(54, claude_share, codex_share) == expected


def test_render_card_has_five_profile_lines_plus_updated():
    store = rpg.normalize_store(
        {
            "days": {
                "2026-02-03": {"codex": usage(input=1_500_000)},
                "2026-06-13": {"claude": usage(input=2_873_700_000, cost=3112.96)},
                "2026-07-20": {"claude": usage(input=16_505)},
            }
        }
    )
    card = rpg.render_card(store, date(2026, 7, 20), "2026-07-20 23:00 KST")
    lines = card.rstrip().split("\n")
    assert len(lines) == 6
    assert lines[0].startswith("🧙 Lv.54/200 · Context Mage · created Feb 3, 2026")
    assert lines[1].startswith("XP 🟪")
    assert lines[2].startswith("📊 2.9B tokens · ~$3,112.96")
    assert lines[3].startswith("🔥 today ")
    assert "Claude 2.9B" in lines[4] and "Codex 1.5M" in lines[4]
    assert lines[5] == "🕐 updated 2026-07-20 23:00 KST"


def test_normalize_gist_id_accepts_url():
    assert rpg.normalize_gist_id("https://gist.github.com/user/abc123/") == "abc123"
    assert rpg.normalize_gist_id("abc123") == "abc123"


def test_push_due_respects_interval(tmp_path):
    now = datetime.fromisoformat("2026-07-20T12:00:00+09:00")
    marker = tmp_path / ".last_push"
    marker.write_text((now - timedelta(minutes=10)).isoformat(), encoding="utf-8")
    assert rpg.push_due(marker, now, 30) is False
    assert rpg.push_due(marker, now, 5) is True


def test_fetch_gist_store_reads_aggregate_backup():
    remote = {"days": {"2026-07-20": {"codex": usage(input=123)}}}
    response = {"files": {"ai-token-rpg-data.json": {"content": json.dumps(remote)}}}
    with mock.patch("ai_token_rpg.gh_api", return_value=json.dumps(response)):
        store = rpg.fetch_gist_store("gist", "ai-token-rpg-data.json", "Asia/Seoul")
    assert store["days"]["2026-07-20"]["codex"]["input"] == 123


def run_args(tmp_path, **overrides):
    values = dict(
        tz="Asia/Seoul",
        gist_id="",
        lock_path=str(tmp_path / ".lock"),
        data_path=str(tmp_path / "data.json"),
        card_path=str(tmp_path / "card.txt"),
        last_push_path=str(tmp_path / ".last_push"),
        import_legacy=None,
        claude_root=str(tmp_path / "claude"),
        codex_home=str(tmp_path / "codex"),
        push=False,
        force=False,
        push_interval_minutes=30,
        card_filename="ai-token-rpg",
        data_filename="ai-token-rpg-data.json",
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def test_run_writes_local_card_and_data_without_push(tmp_path):
    args = run_args(tmp_path)
    with mock.patch("ai_token_rpg.aggregate_claude", return_value={"2026-07-20": usage(input=100)}):
        card, status = rpg.run(args)
    assert status is None
    assert "tokens" in card
    assert (tmp_path / "data.json").exists()
    assert (tmp_path / "card.txt").read_text(encoding="utf-8") == card


@pytest.mark.parametrize(
    ("model", "input_output", "cache_read"),
    [
        ("claude-fable-5-2", 48.0, 0.20),
        ("claude-fable-5-1", 60.0, 0.25),
        ("claude-fable-5", 60.0, 1.00),
        ("claude-opus-5-6", 24.0, 0.20),
        ("claude-opus-5-5", 24.0, 0.20),
        ("claude-opus-5", 30.0, 0.50),
        ("claude-sonnet-5-6", 12.0, 0.10),
        ("claude-sonnet-5-5", 12.0, 0.10),
        ("claude-sonnet-5", 12.0, 0.20),
        ("claude-haiku-4-5-20251001", 6.0, 0.10),
    ],
)
def test_claude_cost_matches_price_list(model, input_output, cache_read):
    million = 1_000_000
    cost = rpg.claude_record_cost(model, {"input_tokens": million, "output_tokens": million})
    assert cost == pytest.approx(input_output)
    assert rpg.claude_record_cost(model, {"cache_read_input_tokens": million}) == pytest.approx(cache_read)


def test_haiku_5_5_cost_depends_on_prompt_length():
    short = {"input_tokens": 50_000, "cache_read_input_tokens": 50_000, "output_tokens": 1_000}
    long = {"input_tokens": 50_001, "cache_read_input_tokens": 50_000, "output_tokens": 1_000}
    assert rpg.claude_record_cost("claude-haiku-5-5", short) == pytest.approx(0.006)
    assert rpg.claude_record_cost("claude-haiku-5-5", long) == pytest.approx(0.0300005)


def test_merge_takes_cost_from_the_more_complete_record():
    stored = usage(input=100, cost=5.0)
    assert rpg.merge_usage(stored, usage(input=100, cost=2.0))["cost"] == 2.0
    assert rpg.merge_usage(stored, usage(input=60, cost=9.0))["cost"] == 5.0
    other_machine = usage(cache_read=1_000, cost=2.0)
    assert rpg.merge_usage(stored, other_machine)["cost"] == 5.0
    assert rpg.merge_usage(other_machine, stored)["cost"] == 5.0


def test_import_legacy_reads_usage_card_store(tmp_path):
    legacy = tmp_path / "usage-card.json"
    legacy.write_text(json.dumps({"days": {"2026-01-05": {"input": 7, "output": 1}}}), encoding="utf-8")
    rpg.run(run_args(tmp_path, import_legacy=str(legacy)))
    saved = json.loads((tmp_path / "data.json").read_text(encoding="utf-8"))
    assert saved["days"]["2026-01-05"]["claude"]["input"] == 7


@pytest.mark.parametrize("content", [None, "{broken", '{"days": {}}'])
def test_import_legacy_stops_when_nothing_can_be_imported(tmp_path, content):
    legacy = tmp_path / "usage-card.json"
    if content is not None:
        legacy.write_text(content, encoding="utf-8")
    with pytest.raises(SystemExit, match="--import-legacy"):
        rpg.run(run_args(tmp_path, import_legacy=str(legacy)))
    assert not (tmp_path / "data.json").exists()


@pytest.mark.parametrize("broken", ['{"days": {"2025-01-05": {"cla', "[]"])
def test_run_keeps_a_copy_of_unreadable_store(tmp_path, capsys, broken):
    (tmp_path / "data.json").write_text(broken, encoding="utf-8")
    rpg.run(run_args(tmp_path))
    copies = list(tmp_path.glob("data.json.corrupt-*"))
    assert [copy.read_text(encoding="utf-8") for copy in copies] == [broken]
    assert "data.json.corrupt-" in capsys.readouterr().err


def test_gh_timeout_is_reported_as_push_failure(tmp_path):
    args = run_args(tmp_path, push=True, force=True, gist_id="abc")
    with mock.patch("ai_token_rpg.subprocess.run", side_effect=subprocess.TimeoutExpired("gh", 60)):
        _, status = rpg.run(args)
    assert status.startswith("push failed")

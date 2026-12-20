import argparse
import json
from urllib.parse import parse_qs, urlparse

import pytest

from hotvect.cli.demo import DemoCommand, _edit_patch, _run_summary


@pytest.mark.parametrize(
    "arguments",
    [
        ["--url", "http://localhost:12001", "examples"],
        ["examples", "--url", "http://localhost:12001"],
    ],
)
def test_demo_url_option_works_before_or_after_operation(arguments):
    parser = argparse.ArgumentParser()
    DemoCommand().add_arguments(parser)

    assert parser.parse_args(arguments).url == "http://localhost:12001"


def test_demo_edit_patch_supports_nested_json_in_string_path():
    assert _edit_patch(
        ['.features.shared_features.data__json.request_features.query.query_string="example-brand-a"', ".limit=10"]
    ) == {
        "features": {
            "shared_features": {"data__json": {"request_features": {"query": {"query_string": "example-brand-a"}}}}
        },
        "limit": 10,
    }


@pytest.mark.parametrize(
    "edit",
    ["no-equals", ".query.value=", ".items[0]=1", "=true"],
)
def test_demo_edit_patch_rejects_malformed_or_array_paths(edit):
    with pytest.raises(ValueError):
        _edit_patch([edit])


def test_demo_edit_patch_rejects_conflicting_paths():
    with pytest.raises(ValueError, match="Conflicting"):
        _edit_patch([".query=1", ".query.value=2"])


def test_demo_run_summary_reports_eligible_count_for_interactive_search():
    run = {
        "view_id": "algorithm.b",
        "kind": "algorithm",
        "type": "interactive_search",
        "algorithm_runtime_id": "b",
        "eligible_count": 40,
        "suggestions": [{"kind": "relax", "label": "All coats", "assignments": {"categories": []}}],
        "decisions": [1, 2],
    }

    assert _run_summary(run, 1) == {
        "view_id": "algorithm.b",
        "kind": "algorithm",
        "algorithm_runtime_id": "b",
        "eligible_count": 40,
        "top": [1],
    }


def test_demo_run_summary_reports_top_decisions_per_theme():
    run = {
        "view_id": "algorithm.b",
        "kind": "algorithm",
        "type": "multi_themed_topk",
        "algorithm_runtime_id": "b",
        "themes": [{"action_list_id": "brand", "decisions": [1, 2]}, {"action_list_id": "size", "decisions": [3]}],
    }

    assert _run_summary(run, 1) == {
        "view_id": "algorithm.b",
        "kind": "algorithm",
        "algorithm_runtime_id": "b",
        "themes": [{"action_list_id": "brand", "top": [1]}, {"action_list_id": "size", "top": [3]}],
    }


def test_demo_run_controls_and_views_reach_request_summary_and_share_url(monkeypatch, capsys):
    posted = {}

    def fake_post(url, body):
        posted.update(body)
        return {
            "runs": [
                {
                    "view_id": "algorithm.b",
                    "kind": "algorithm",
                    "type": "search",
                    "eligible_count": 40,
                    "algorithm_runtime_id": "b",
                    "decisions": [1, 2],
                },
                {"view_id": "online.impression", "kind": "online", "algorithm_runtime_id": "a", "decisions": [3]},
            ],
            "recorded_slot_assignments": [{"slot": "search", "variant_id": "7"}],
        }

    monkeypatch.setattr(DemoCommand, "_post", staticmethod(fake_post))
    parser = argparse.ArgumentParser()
    command = DemoCommand()
    command.add_arguments(parser)
    command.execute(
        parser.parse_args(
            [
                "run",
                "--url",
                "http://demo",
                "--example",
                "3",
                "--control",
                "query=example-brand-a",
                "--control",
                "sort=PRICE_ASC",
                "--control",
                'brands=["BRAND_A","BRAND_B"]',
                "--control",
                "k=5",
                "--control",
                "max_price=",
                "--control",
                "min_price=56.5",
                "--control",
                "categories=[7,42]",
                "--control",
                'sizes=[{"key":"shoes","value":["38","39"]},{"key":"tops","value":["M"]}]',
                "--view",
                "algorithm.b",
                "--view",
                "online.impression",
                "--view-controls",
                '{"algorithm.b":["categories=[42]"]}',
                "--top",
                "1",
            ]
        )
    )

    assert posted == {
        "example_index": 3,
        "controls": [
            "query=example-brand-a",
            "sort=PRICE_ASC",
            'brands=["BRAND_A","BRAND_B"]',
            "k=5",
            "max_price=",
            "min_price=56.5",
            "categories=[7,42]",
            'sizes=[{"key":"shoes","value":["38","39"]},{"key":"tops","value":["M"]}]',
        ],
        "view_ids": ["algorithm.b", "online.impression"],
        "view_controls": {"algorithm.b": ["categories=[42]"]},
    }
    output = json.loads(capsys.readouterr().out)
    assert output["runs"] == [
        {"view_id": "algorithm.b", "kind": "algorithm", "algorithm_runtime_id": "b", "eligible_count": 40, "top": [1]},
        {"view_id": "online.impression", "kind": "online", "top": [3]},
    ]
    assert output["recorded_slot_assignments"] == [{"slot": "search", "variant_id": "7"}]
    assert parse_qs(urlparse(output["share_url"]).query) == {
        "example": ["3"],
        "control": posted["controls"],
        "view": ["algorithm.b", "online.impression"],
        "view_controls": ['{"algorithm.b":["categories=[42]"]}'],
    }


def _run_demo(monkeypatch, capsys, *arguments):
    def fake_post(url, body):
        return {
            "runs": [
                {"view_id": view_id, "kind": "algorithm", "algorithm_runtime_id": view_id, "decisions": []}
                for view_id in body["view_ids"]
            ]
        }

    monkeypatch.setattr(DemoCommand, "_post", staticmethod(fake_post))
    parser = argparse.ArgumentParser()
    command = DemoCommand()
    command.add_arguments(parser)
    command.execute(parser.parse_args(["run", "--url", "http://demo", "--example", "3", *arguments]))
    return json.loads(capsys.readouterr().out)


def test_demo_run_share_url_gives_both_panes_the_edits_and_each_its_own_view_controls(monkeypatch, capsys):
    output = _run_demo(
        monkeypatch,
        capsys,
        "--set",
        ".limit=10",
        "--view",
        "algorithm.a",
        "--view",
        "algorithm.b",
        "--view-controls",
        '{"algorithm.a":["categories=[1]"],"algorithm.b":["categories=[2]"]}',
    )

    assert parse_qs(urlparse(output["share_url"]).query) == {
        "example": ["3"],
        "edits": ['{"limit":10}'],
        "compare_edits": ['{"limit":10}'],
        "view": ["algorithm.a", "algorithm.b"],
        "view_controls": ['{"algorithm.a":["categories=[1]"]}'],
        "compare_view_controls": ['{"algorithm.b":["categories=[2]"]}'],
    }


def test_demo_run_has_no_share_url_for_more_than_two_views(monkeypatch, capsys):
    output = _run_demo(monkeypatch, capsys, "--view", "algorithm.a", "--view", "algorithm.b", "--view", "algorithm.c")

    assert [run["view_id"] for run in output["runs"]] == ["algorithm.a", "algorithm.b", "algorithm.c"]
    assert "share_url" not in output


@pytest.mark.parametrize("value", ["[]", '{"algorithm.b":null}', '{"algorithm.b":[3]}'])
def test_demo_run_rejects_malformed_view_controls(value):
    parser = argparse.ArgumentParser()
    command = DemoCommand()
    command.add_arguments(parser)
    with pytest.raises(ValueError, match="--view-controls must be a JSON object"):
        command.execute(parser.parse_args(["run", "--example", "0", "--view-controls", value]))

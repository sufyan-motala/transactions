"""Absurdly nested ``extra`` objects in SimpleFIN data.

A server can nest JSON far deeper than Python can recurse. One such record must not fail the
fetch: its ``extra`` is cut off at ``MAX_EXTRA_DEPTH`` levels and everything else is kept.
"""

import copy
import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import respx

from transactions_core import ProviderUnavailableError, SimpleFinProvider
from transactions_core.providers.simplefin import provider as simplefin
from transactions_core.providers.simplefin.parsing import MAX_EXTRA_DEPTH, parse_account_set

ACCESS_URL = "https://fake-user:fake-pass@bridge.example/simplefin"
ACCOUNTS_URL = "https://bridge.example/simplefin/accounts"
LONE_HIGH = json.loads('"\\ud83c"')
REPLACEMENT = "\ufffd"

type Wrap = Callable[[Any, int], Any]
"""Puts a value inside one more container; the number is the container's distance from the innermost one."""


def _in_list(value: Any, _index: int) -> Any:
    return [value]


def _in_object(value: Any, _index: int) -> Any:
    return {"k": value}


def _in_either(value: Any, index: int) -> Any:
    return [value] if index % 2 else {"k": value}


SHAPES = pytest.mark.parametrize("wrap", [_in_list, _in_object, _in_either], ids=["lists", "objects", "mixed"])
LEVELS = pytest.mark.parametrize("level", ["account", "transaction"])


def _nested(wrap: Wrap, containers: int, innermost: Any) -> Any:
    """``innermost`` inside ``containers`` containers, built without recursion."""
    value = innermost
    for index in range(containers):
        value = wrap(value, index)
    return value


def _containers(value: Any) -> tuple[int, Any]:
    """How many single-item containers surround the innermost value, and that value. Does not recurse."""
    count = 0
    while isinstance(value, dict | list):
        [value] = value.values() if isinstance(value, dict) else value
        count += 1
    return count, value


def _with_extra(account_set: dict, level: str, extra: dict) -> dict:
    account = account_set["accounts"][0]
    (account if level == "account" else account["transactions"][0])["extra"] = extra
    return account_set


def _parsed_extra(account_set: dict, level: str) -> dict[str, Any]:
    result = parse_account_set(account_set)
    return dict((result.accounts if level == "account" else result.transactions)[0].extra)


@LEVELS
@SHAPES
@pytest.mark.parametrize("depth", [1100, 20000])
def test_absurd_nesting_changes_only_the_nested_value(v2_account_set, level, wrap, depth):
    siblings = {"before": "kept", "list": [1, {"a": None}], "after": True}
    expected = parse_account_set(_with_extra(copy.deepcopy(v2_account_set), level, {**siblings, "deep": None}))
    extra = {"before": "kept", "deep": _nested(wrap, depth, "bottom"), "list": [1, {"a": None}], "after": True}

    result = parse_account_set(_with_extra(v2_account_set, level, extra))

    record = (result.accounts if level == "account" else result.transactions)[0]
    kept = dict(record.extra)
    # The extra object is the first level, so one fewer remains for the value inside it.
    assert _containers(kept.pop("deep")) == (MAX_EXTRA_DEPTH - 1, None)
    assert kept == siblings
    # Apart from that value the result, issues included, is the same as without any nesting.
    assert isinstance(record.extra, dict)
    record.extra["deep"] = None
    assert result == expected


def test_the_limit_is_64_levels():
    assert MAX_EXTRA_DEPTH == 64


@LEVELS
@SHAPES
def test_nesting_up_to_the_limit_is_kept_exactly(v2_account_set, level, wrap):
    extra = {"deep": _nested(wrap, MAX_EXTRA_DEPTH - 1, "bottom"), "other": 1}

    assert _parsed_extra(_with_extra(v2_account_set, level, copy.deepcopy(extra)), level) == extra


@LEVELS
@SHAPES
@pytest.mark.parametrize("too_deep", [[], {}, ["x"], {"k": "x"}], ids=["empty-list", "empty-object", "list", "object"])
def test_only_containers_past_the_limit_become_none(v2_account_set, level, wrap, too_deep):
    # The innermost kept container holds scalars next to the container that is one level too deep.
    scalars = ["text", 7, 1.5, True, None]
    extra = {"deep": _nested(wrap, MAX_EXTRA_DEPTH - 2, [*scalars, too_deep, "last"])}

    parsed = _parsed_extra(_with_extra(v2_account_set, level, extra), level)

    assert parsed == {"deep": _nested(wrap, MAX_EXTRA_DEPTH - 2, [*scalars, None, "last"])}


@LEVELS
@SHAPES
def test_lone_surrogates_are_replaced_down_to_the_deepest_kept_level(v2_account_set, level, wrap):
    extra = {"deep": _nested(wrap, MAX_EXTRA_DEPTH - 2, {f"key{LONE_HIGH}": f"value{LONE_HIGH}", "cut": [LONE_HIGH]})}

    parsed = _parsed_extra(_with_extra(v2_account_set, level, extra), level)

    innermost = {f"key{REPLACEMENT}": f"value{REPLACEMENT}", "cut": None}
    assert parsed == {"deep": _nested(wrap, MAX_EXTRA_DEPTH - 2, innermost)}


@LEVELS
@SHAPES
def test_capped_extra_survives_a_json_round_trip(v2_account_set, level, wrap):
    parsed = _parsed_extra(_with_extra(v2_account_set, level, {"deep": _nested(wrap, 20000, 1), "other": "é"}), level)

    assert json.loads(json.dumps(parsed)) == parsed


# A response body nested too deeply for the JSON decoder itself


@pytest.mark.anyio
async def test_body_nested_too_deeply_to_decode_is_a_provider_error(monkeypatch):
    # Simulated, since how deep the real decoder goes depends on the Python version and stack size.
    def loads(*args: Any, **kwargs: Any) -> Any:
        raise RecursionError("maximum recursion depth exceeded while decoding a JSON array")

    monkeypatch.setattr(simplefin.json, "loads", loads)
    with respx.mock() as router:
        route = router.get(url__startswith=ACCOUNTS_URL).respond(content=b"{}")
        async with httpx.AsyncClient() as client:
            with pytest.raises(ProviderUnavailableError) as caught:
                await SimpleFinProvider({"access_url": ACCESS_URL}, client).fetch(datetime(2026, 1, 1, tzinfo=UTC))

    assert route.called
    assert str(caught.value)
    for secret in ("fake-user", "fake-pass"):
        assert secret not in str(caught.value)

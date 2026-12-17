"""Playbook グラフ実行器 (`sea/langgraph_runner.py`) の契約テスト。

SEA の他のテストは `compile_playbook` を偽物に差し替えているものが多いため、
実物の実行器を通る境界契約をここで固定する。守りたい契約:
- `compile_playbook` は `async (initial_state, config=None) -> dict` を返し、
  戻り値は常に素の `dict` (`sea/runtime_graph.py` の `isinstance(final_state, dict)` 判定)。
- 外部パッケージ (`langgraph` / `meteorjson` 等) を一切 import しない
  (2026-12-17: Windows スマートアプリコントロールが `meteorjson` の未署名 `.pyd` を
  ブロックし `langgraph_sdk` 経由でグラフ構築が全滅した障害を受け、純 Python 化)。
- 同期・非同期ノードの混在、`None` 返却時の state 維持、`conditional_next` (文字列・数値)、
  `EXEC` ノードの `error_next`、`recursion_limit` 超過時の停止、不正グラフの `None` 返却。
"""
from __future__ import annotations

import asyncio
import json
import sys
import warnings
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from sea.langgraph_runner import compile_playbook
from sea.playbook_models import PlaybookSchema

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def _compile(playbook: PlaybookSchema, **extra_factories):
    def set_factory(node_def):
        # 実物の SET ノードは runtime 側の関数。ここでは「どのノードを通ったか」を
        # state に刻むだけの最小の代替で、グラフの配線だけを試す。
        def _node(state: dict) -> dict:
            return {**state, "visited": [*state.get("visited", []), node_def.id]}
        return _node

    factories = {
        "llm_node_factory": MagicMock(),
        "tool_node_factory": MagicMock(),
        "speak_node": MagicMock(),
        "think_node": MagicMock(),
        "set_node_factory": set_factory,
    }
    factories.update(extra_factories)
    compiled = compile_playbook(playbook, **factories)
    assert compiled is not None, "正常な Playbook で compile_playbook は None を返さない"
    return compiled


def _run(compiled, state: dict, config: dict | None = None):
    # runtime_graph.py と同じ呼び方 (config を渡す)。
    return asyncio.run(compiled(state, config if config is not None else {"recursion_limit": 1000}))


def test_ainvoke_result_is_a_plain_dict_without_langgraph_deprecation():
    playbook = PlaybookSchema(
        name="boundary_linear",
        description="t",
        input_schema=[],
        start_node="a",
        nodes=[
            {"id": "a", "type": "set", "assignments": {"x": 1}, "next": "b"},
            {"id": "b", "type": "pass", "next": None},
        ],
    )
    compiled = _compile(playbook)

    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        result = _run(compiled, {"k": "v"})

    assert type(result) is dict
    assert result["k"] == "v"
    assert result["visited"] == ["a"]


def test_conditional_next_routes_through_real_langgraph():
    playbook = PlaybookSchema(
        name="boundary_conditional",
        description="t",
        input_schema=[],
        start_node="gate",
        nodes=[
            {
                "id": "gate", "type": "pass",
                "conditional_next": {"field": "route", "cases": {"left": "l", "default": "r"}},
            },
            {"id": "l", "type": "set", "assignments": {"x": 1}, "next": None},
            {"id": "r", "type": "set", "assignments": {"x": 2}, "next": None},
        ],
    )
    compiled = _compile(playbook)

    assert _run(compiled, {"route": "left"})["visited"] == ["l"]
    assert _run(compiled, {"route": "other"})["visited"] == ["r"]


@pytest.mark.parametrize("value, expected", [(5, ["hi"]), (1, ["lo"])])
def test_numeric_conditional_next_routes_through_real_langgraph(value, expected):
    playbook = PlaybookSchema(
        name="boundary_numeric",
        description="t",
        input_schema=[],
        start_node="gate",
        nodes=[
            {
                "id": "gate", "type": "pass",
                "conditional_next": {"field": "n", "operator": "gte", "cases": {"3": "hi", "default": "lo"}},
            },
            {"id": "hi", "type": "set", "assignments": {"x": 1}, "next": None},
            {"id": "lo", "type": "set", "assignments": {"x": 2}, "next": None},
        ],
    )
    compiled = _compile(playbook)

    assert _run(compiled, {"n": value})["visited"] == expected


def test_mixed_async_and_sync_nodes_and_none_return_preserves_state():
    playbook = PlaybookSchema(
        name="boundary_mixed",
        description="t",
        input_schema=[],
        start_node="step_llm",
        nodes=[
            {"id": "step_llm", "type": "llm", "next": "step_speak"},
            {"id": "step_speak", "type": "speak", "next": "step_set"},
            {"id": "step_set", "type": "set", "assignments": {"done": True}, "next": None},
        ],
    )

    def llm_factory(node_def):
        async def _llm(state: dict) -> dict:
            await asyncio.sleep(0)
            state["visited"] = [*state.get("visited", []), node_def.id]
            return state
        return _llm

    def speak_in_place_none(state: dict):
        state["visited"] = [*state.get("visited", []), "step_speak"]
        return None  # returning None must keep state intact

    compiled = _compile(
        playbook,
        llm_node_factory=llm_factory,
        speak_node=speak_in_place_none,
    )
    result = _run(compiled, {"k": "v"})
    assert type(result) is dict
    assert result["k"] == "v"
    assert result["visited"] == ["step_llm", "step_speak", "step_set"]


@pytest.mark.parametrize("exec_error, expected_branch", [(False, "ok_node"), (True, "err_node")])
def test_exec_error_next_routes_on_flag(exec_error: bool, expected_branch: str):
    playbook = PlaybookSchema(
        name="boundary_exec_error",
        description="t",
        input_schema=[],
        start_node="run_sub",
        nodes=[
            {"id": "run_sub", "type": "exec", "playbook": "child", "next": "ok_node", "error_next": "err_node"},
            {"id": "ok_node", "type": "set", "assignments": {"x": 1}, "next": None},
            {"id": "err_node", "type": "set", "assignments": {"x": 2}, "next": None},
        ],
    )

    def exec_factory(_node_def):
        def _exec(state: dict) -> dict:
            return {**state, "_exec_error": exec_error}
        return _exec

    compiled = _compile(playbook, exec_node_factory=exec_factory)
    result = _run(compiled, {})
    assert result["visited"] == [expected_branch]


def test_recursion_limit_stops_infinite_loop():
    playbook = PlaybookSchema(
        name="boundary_loop",
        description="t",
        input_schema=[],
        start_node="a",
        nodes=[
            {"id": "a", "type": "pass", "next": "b"},
            {"id": "b", "type": "pass", "next": "a"},
        ],
    )
    compiled = _compile(playbook)

    with pytest.raises(RecursionError, match="Recursion limit of 5"):
        _run(compiled, {}, config={"recursion_limit": 5})


def test_invalid_graph_targets_return_none():
    from sea.playbook_models import NodeType, PassNodeDef

    bad_start = PlaybookSchema.model_construct(
        name="bad_start",
        description="t",
        input_schema=[],
        start_node="missing",
        nodes=[PassNodeDef(id="a", type=NodeType.PASS, next=None)],
    )
    assert compile_playbook(
        bad_start,
        llm_node_factory=MagicMock(),
        tool_node_factory=MagicMock(),
        speak_node=MagicMock(),
        think_node=MagicMock(),
    ) is None

    bad_edge = PlaybookSchema.model_construct(
        name="bad_edge",
        description="t",
        input_schema=[],
        start_node="a",
        nodes=[PassNodeDef(id="a", type=NodeType.PASS, next="ghost")],
    )
    assert compile_playbook(
        bad_edge,
        llm_node_factory=MagicMock(),
        tool_node_factory=MagicMock(),
        speak_node=MagicMock(),
        think_node=MagicMock(),
    ) is None

    duplicate_nodes = PlaybookSchema.model_construct(
        name="dup",
        description="t",
        input_schema=[],
        start_node="a",
        nodes=[
            PassNodeDef(id="a", type=NodeType.PASS, next=None),
            PassNodeDef(id="a", type=NodeType.PASS, next=None),
        ],
    )
    assert compile_playbook(
        duplicate_nodes,
        llm_node_factory=MagicMock(),
        tool_node_factory=MagicMock(),
        speak_node=MagicMock(),
        think_node=MagicMock(),
    ) is None


def test_conditional_next_edge_cases_and_validation():
    """default 無し不一致は END 終端、None ターゲットも END、テンプレート展開・不正ターゲット検証。"""
    from sea.playbook_models import ConditionalNext, PassNodeDef, NodeType

    playbook = PlaybookSchema(
        name="boundary_cond_extra",
        description="t",
        input_schema=[],
        start_node="gate",
        nodes=[
            {
                "id": "gate", "type": "pass",
                "conditional_next": {
                    "field": "choice",
                    "cases": {"{expected}": "matched", "stop": None},
                },
            },
            {"id": "matched", "type": "set", "assignments": {"x": 1}, "next": None},
        ],
    )
    compiled = _compile(playbook)
    # テンプレート展開マッチ
    assert _run(compiled, {"choice": "go", "expected": "go"})["visited"] == ["matched"]
    # 明示 None ターゲット -> END
    assert _run(compiled, {"choice": "stop", "expected": "go"}).get("visited") is None
    # default 無し不一致 -> __end__ -> END
    assert _run(compiled, {"choice": "unmatched", "expected": "go"}).get("visited") is None

    # conditional_next の遷移先に存在しないノード ID があると compile は None を返す
    bad_cond = PlaybookSchema.model_construct(
        name="bad_cond",
        description="t",
        input_schema=[],
        start_node="gate",
        nodes=[
            PassNodeDef(
                id="gate",
                type=NodeType.PASS,
                conditional_next=ConditionalNext(field="k", cases={"a": "ghost"}),
            ),
        ],
    )
    assert compile_playbook(
        bad_cond,
        llm_node_factory=MagicMock(),
        tool_node_factory=MagicMock(),
        speak_node=MagicMock(),
        think_node=MagicMock(),
    ) is None


def test_config_default_and_invalid_values_and_exception_propagation():
    from sea.cancellation import ExecutionCancelledException

    playbook = PlaybookSchema(
        name="boundary_cfg",
        description="t",
        input_schema=[],
        start_node="a",
        nodes=[{"id": "a", "type": "set", "assignments": {"x": 1}, "next": None}],
    )
    compiled = _compile(playbook)

    # config=None でも既定の recursion_limit で実行できる
    res = asyncio.run(compiled({"k": "v"}))
    assert type(res) is dict and res["visited"] == ["a"]

    # 不正な recursion_limit は ValueError
    with pytest.raises(ValueError, match="recursion_limit"):
        _run(compiled, {}, config={"recursion_limit": 0})
    with pytest.raises(ValueError, match="recursion_limit"):
        _run(compiled, {}, config={"recursion_limit": True})

    # dict / None 以外を返すノードは TypeError
    bad_ret = _compile(playbook, set_node_factory=lambda _nd: (lambda _s: "not-a-dict"))
    with pytest.raises(TypeError, match="must return a dict or None"):
        _run(bad_ret, {})

    # ExecutionCancelledException は握り潰されずそのまま伝播する
    def cancelling_factory(_nd):
        def _cancel(_s):
            raise ExecutionCancelledException("cancelled")
        return _cancel

    cancelling = _compile(playbook, set_node_factory=cancelling_factory)
    with pytest.raises(ExecutionCancelledException):
        _run(cancelling, {})


def test_track_user_conversation_compiles_without_langgraph_or_meteorjson(monkeypatch):
    """Builtin track_user_conversation reloads & runs even if langgraph/meteorjson are blocked."""
    import importlib
    import sea.langgraph_runner as runner_mod

    class _BlockExternal:
        def find_spec(self, fullname, path, target=None):
            if fullname.split(".")[0] in ("langgraph", "langgraph_sdk", "langchain_core", "langsmith", "meteorjson"):
                raise ImportError(f"blocked by test: {fullname}")
            return None

    monkeypatch.setattr(sys, "meta_path", [_BlockExternal(), *sys.meta_path])
    # トップレベル import 回帰も検知するためモジュール自体をリロードする
    reloaded = importlib.reload(runner_mod)

    pb_path = REPO_ROOT / "builtin_data" / "playbooks" / "public" / "track_user_conversation.json"
    playbook = PlaybookSchema(**json.loads(pb_path.read_text(encoding="utf-8")))

    def llm_factory(_node_def):
        async def _llm(state: dict) -> dict:
            return {**state, "last": "hello"}
        return _llm

    compiled = reloaded.compile_playbook(
        playbook,
        llm_node_factory=llm_factory,
        tool_node_factory=MagicMock(),
        speak_node=MagicMock(),
        think_node=MagicMock(),
    )
    assert compiled is not None
    result = _run(compiled, {"input": "hi"})
    assert type(result) is dict
    assert result["last"] == "hello"

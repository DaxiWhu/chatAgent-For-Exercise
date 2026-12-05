"""agent 侧模型配置（``AGENT_LLM_*``）的优先级与回显。

为什么值得单独钉
----------------
这组变量是**可选的覆盖**：不填时 agent 必须与主链路完全一致（既有行为不变），
填了则 agent 链路的**全部**模型调用（主线、历史压缩、反思闸门、长记忆提炼）一起
换。两种失效都是静默的：

  · 回落写错（比如整组回落而不是逐项）⇒ 只换 Key 的人会莫名其妙丢 model/base；
  · 覆盖只生效一半（某个旁路调用点还在读 ``LLM_*``）⇒ 主链路正常，压缩/反思还在
    打旧网关，而那两个地方失败只落 warning。

所以这里既钉解析函数本身（含逐项回落与空白回退），也钉 ``app.config`` 暴露的
生效值与启动回显（密钥不许出现在回显里）。

⚠️ 常量是**导入期**求值的，所以凡是验 ``config.*`` 的用例都走
``tests.conftest.reload_app_config()``（直接 ``importlib.reload`` 会把测试身份里的
``AUTH_SESSION_SECRET`` 一起求值成空，后面几十条用例会 401 —— 见 conftest 的说明）。
"""

from __future__ import annotations

import logging

import pytest

from src import model_env

# ---------------------------------------------------------------------------
# 解析函数（无缓存、每次读环境 ⇒ 直接 monkeypatch 即可，不需要 reload）
# ---------------------------------------------------------------------------


@pytest.fixture
def clean_model_env(monkeypatch):
    """清掉两组模型变量，再让用例自己摆。"""
    for name in ("AGENT_LLM_MODEL", "AGENT_LLM_API_KEY", "AGENT_LLM_API_BASE",
                 "LLM_MODEL", "LLM_API_KEY", "LLM_API_BASE"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_without_overrides_it_is_exactly_the_main_chain(clean_model_env):
    """不填 ``AGENT_LLM_*`` ⇒ 与主链路逐项相同（既有行为不变）。"""
    clean_model_env.setenv("LLM_MODEL", "main-model")
    clean_model_env.setenv("LLM_API_KEY", "sk-main")
    clean_model_env.setenv("LLM_API_BASE", "https://main.example/v1")

    assert model_env.agent_model_config() == (
        "main-model", "sk-main", "https://main.example/v1",
    )
    assert model_env.agent_model_overrides() == ()


def test_agent_values_win_over_the_main_chain(clean_model_env):
    """填了 ⇒ 以 agent 那份为准，且三项互不牵连。"""
    clean_model_env.setenv("LLM_MODEL", "main-model")
    clean_model_env.setenv("LLM_API_KEY", "sk-main")
    clean_model_env.setenv("LLM_API_BASE", "https://main.example/v1")
    clean_model_env.setenv("AGENT_LLM_MODEL", "agent-model")
    clean_model_env.setenv("AGENT_LLM_API_KEY", "sk-agent")
    clean_model_env.setenv("AGENT_LLM_API_BASE", "https://agent.example/v1")

    assert model_env.agent_model_config() == (
        "agent-model", "sk-agent", "https://agent.example/v1",
    )
    assert model_env.agent_model_overrides() == ("model", "api_key", "base_url")


def test_fields_fall_back_one_by_one(clean_model_env):
    """**逐项**回落：只换 Key 的人不该被迫重写 model/base。

    整组回落的写法在这里会红：它会把 model/base 也换成 agent 的（空）值。
    """
    clean_model_env.setenv("LLM_MODEL", "main-model")
    clean_model_env.setenv("LLM_API_KEY", "sk-main")
    clean_model_env.setenv("LLM_API_BASE", "https://main.example/v1")
    clean_model_env.setenv("AGENT_LLM_API_KEY", "sk-agent")

    assert model_env.agent_model_config() == (
        "main-model", "sk-agent", "https://main.example/v1",
    )
    assert model_env.agent_model_overrides() == ("api_key",)


def test_blank_override_falls_back(clean_model_env):
    """只写了空白（``AGENT_LLM_MODEL=  ``）等于没填 —— 不能把模型名变成空串。

    这是 ``.env`` 里最常见的形态：复制了模板但没填值。空串送进 client 会在调用期
    报一个与配置无关的错，所以这里按"没填"处理。
    """
    clean_model_env.setenv("LLM_MODEL", "main-model")
    clean_model_env.setenv("LLM_API_KEY", "sk-main")
    clean_model_env.setenv("AGENT_LLM_MODEL", "   ")
    clean_model_env.setenv("AGENT_LLM_API_KEY", "  ")

    model, key, _base = model_env.agent_model_config()
    assert model == "main-model"
    assert key == "sk-main"
    assert model_env.agent_model_overrides() == ()


def test_everything_unset_returns_empty_and_the_caller_defaults(clean_model_env):
    """谁也没配 ⇒ 返回空串，**不猜默认值**（默认值由各调用点决定）。

    本模块若擅自补 ``deepseek-chat``，会在"谁也没配"时把摘要 client 悄悄指向一个
    与主链路不同的 gateway（它 base 为空时走 SDK 默认地址）。
    """
    assert model_env.agent_model_config() == ("", "", "")


# ---------------------------------------------------------------------------
# app.config 暴露的生效值
# ---------------------------------------------------------------------------


@pytest.fixture
def fresh_config(monkeypatch):
    """让 ``app.config`` 的导入期常量按当前环境**重算**，用例结束再重算回去。"""
    from tests.conftest import reload_app_config

    yield reload_app_config

    # 先还原环境，再重算 —— 顺序反了会把本用例摆的值算进"基线"，
    # 之后整场测试都带着它（而症状出现在别的文件里）。
    monkeypatch.undo()
    reload_app_config()


def test_config_exposes_the_effective_agent_values(clean_model_env, fresh_config):
    clean_model_env.setenv("LLM_MODEL", "main-model")
    clean_model_env.setenv("LLM_API_KEY", "sk-main")
    clean_model_env.setenv("AGENT_LLM_MODEL", "agent-model")

    import app.config as config

    fresh_config()
    assert config.AGENT_MODEL_NAME == "agent-model"
    # 没填的两项仍回落到主链路；Key 在测试里由 conftest 注入。
    assert config.AGENT_MODEL_API_BASE == config.API_BASE
    assert config.AGENT_MODEL_API_KEY == config.API_KEY
    assert config.AGENT_MODEL_OVERRIDES == ("model",)


def test_startup_echo_never_contains_the_key(clean_model_env, fresh_config):
    """启动回显只给"覆盖了哪些字段 + 生效地址"，密钥一位都不许出现。"""
    secret = "sk-agent-SECRET-must-not-be-logged"
    clean_model_env.setenv("AGENT_LLM_MODEL", "agent-model")
    clean_model_env.setenv("AGENT_LLM_API_KEY", secret)
    clean_model_env.setenv("AGENT_LLM_API_BASE", "https://token@agent.example/v1")

    import app.config as config

    fresh_config()
    blob = repr(config.as_dict())
    assert secret not in blob
    assert "token@" not in blob, "回显里的 URL 必须去掉 userinfo"
    assert config.as_dict()["agent_model"] == {
        "overrides": ["model", "api_key", "base_url"],
        "model": "agent-model",
        "base_url": "https://agent.example/v1",
    }


def test_startup_echo_omits_the_block_when_not_overridden(fresh_config):
    """没覆盖 ⇒ 回显里**没有** ``agent_model`` 这个键。

    省略而不是回显一份与主链路相同的值：否则运维会以为这里配过自定义模型，
    而"配过"和"恰好相同"在排查时必须能区分。
    """
    import app.config as config

    fresh_config()
    assert "agent_model" not in config.as_dict()


# ---------------------------------------------------------------------------
# 半覆盖的点名（只警告，不拒绝启动）
# ---------------------------------------------------------------------------


def test_half_override_is_called_out(monkeypatch, caplog):
    """只换 base 没换 model ⇒ 启动时点名（那是"每次调用 400"的常见来源）。"""
    import app.main as main

    monkeypatch.setattr(main.config, "AGENT_MODEL_OVERRIDES", ("base_url",))
    monkeypatch.setattr(main.config, "AGENT_MODEL_NAME", "main-model")
    monkeypatch.setattr(main.config, "AGENT_MODEL_API_BASE_ECHO", "https://gw.example/v1")

    with caplog.at_level(logging.WARNING):
        main._warn_half_overridden_agent_model()

    assert any("只换了一半" in str(r.message) for r in caplog.records), (
        "半覆盖没有被点名 —— 这种情况下网关会一直回 400，而失败会被 agent 的重试"
        "折叠成'答不出来'"
    )


# ---------------------------------------------------------------------------
# 旁路调用点建 client 时拿到的到底是哪一份（只测解析函数不够）
# ---------------------------------------------------------------------------


def test_byway_clients_follow_the_agent_model(clean_model_env):
    """历史压缩 / 长记忆摘要建 client 时拿到的必须是 agent 生效值。

    这两处各自 ``os.getenv`` 过 ``LLM_*``：漏改一处，换网关之后主线正常、旁路
    还在打旧网关，而旁路失败只落一条 warning（压缩=这轮不压，提炼=记忆不更新），
    看板上与"没触发"长得一样。
    """
    from src.agents import compaction, memory_digest

    clean_model_env.setenv("LLM_MODEL", "main-model")
    clean_model_env.setenv("LLM_API_KEY", "sk-main")
    clean_model_env.setenv("LLM_API_BASE", "https://main.example/v1")
    clean_model_env.setenv("AGENT_LLM_MODEL", "agent-model")
    clean_model_env.setenv("AGENT_LLM_API_KEY", "sk-agent")
    clean_model_env.setenv("AGENT_LLM_API_BASE", "https://agent.example/v1")

    assert compaction._model_config() == (
        "agent-model", "sk-agent", "https://agent.example/v1",
    )
    assert memory_digest._model_config() == (
        "agent-model", "sk-agent", "https://agent.example/v1",
    )


def test_byway_clients_keep_the_legacy_default_model_name(clean_model_env):
    """什么都没配时摘要 client 仍补 ``deepseek-chat``（历史默认值不能变）。

    解析层刻意不补默认值（各调用点的默认地址不同），默认模型名由调用点自己补 ——
    这一条钉住"没人配置时与改动前一致"。
    """
    from src.agents import compaction, memory_digest

    assert compaction._model_config() == ("deepseek-chat", "", "")
    assert memory_digest._model_config() == ("deepseek-chat", "", "")


def test_health_detail_names_the_override(monkeypatch):
    """readiness 报的是 agent 生效值，且点名覆盖项（否则"绿着不能答"查不出来）。"""
    from app import health

    import app.config as config

    monkeypatch.setattr(config, "AGENT_MODEL_API_KEY", "sk-agent")
    monkeypatch.setattr(config, "AGENT_MODEL_NAME", "agent-model")
    monkeypatch.setattr(config, "AGENT_MODEL_OVERRIDES", ("model", "api_key"))

    ok, detail = health._check_llm()

    assert ok is True
    assert "agent-model" in detail
    assert "自定义覆盖" in detail
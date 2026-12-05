"""闸门落闸自检：判断口径与指标（``AGENT_MULTISTEP_GUARD`` / token / 墙钟）。

为什么值得单独测
--------------
这三项都是"默认关"的，所以代码上线而闸门没落是**常态**，不是事故 —— 也正因为如此，
它只能靠告警说话。而启动日志与 ``deploy/alerts.yml`` 都建立在
``guardaudit.disabled()`` 这一份判断上：它一旦判错（比如把 ``AGENT_MULTISTEP_GUARD=0``
当成"开了"），日志与看板会**同时**沉默，那正是最需要它们说话的时刻。

所以这里既钉"谁算没落闸"（文本口径，不是 envutil 的解析口径），也钉"播了几条指标"。
"""

from __future__ import annotations

import pytest

from src import observability
from src.agents import guardaudit


class _Sink:
    def __init__(self) -> None:
        self.counters: list[tuple[str, dict]] = []

    def counter(self, name: str, amount: int = 1, **labels) -> None:
        self.counters.append((name, dict(labels, amount=amount)))

    def histogram(self, name: str, value: float, **labels) -> None:
        pass

    def gauge(self, name: str, value: float, **labels) -> None:
        pass


@pytest.fixture()
def sink():
    recorder = _Sink()
    observability.set_sink(recorder)
    try:
        yield recorder
    finally:
        observability.reset_sink()


@pytest.fixture()
def clean_env(monkeypatch):
    """把三项都恢复成"没写"的状态 —— 宿主环境里可能已经配好了。"""
    for name, _label, _why, _kind in guardaudit.SWITCHES:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def _labels() -> list[str]:
    return [label for _name, label, _why in guardaudit.disabled()]


def test_all_three_are_off_by_default(clean_env):
    """没写 = 没落闸。这条是默认值的钉子：三项的默认都是"关"。"""
    assert guardaudit.disabled() == [
        ("AGENT_MULTISTEP_GUARD", "multistep_guard", "反思闸门（提醒 / 撤回 / 停止三级全不生效）"),
        ("AGENT_RUN_TOKEN_BUDGET", "token_budget", "一次运行没有 token 上限"),
        ("AGENT_RUN_TIMEOUT_SECONDS", "run_timeout", "一次运行没有墙钟上限"),
    ]


def test_a_written_zero_still_counts_as_off(clean_env):
    """``=0`` 与不写等价 —— 告警不该因为多写了一行 ``=0`` 就闭嘴。"""
    clean_env.setenv("AGENT_MULTISTEP_GUARD", "0")
    clean_env.setenv("AGENT_RUN_TOKEN_BUDGET", "0")
    clean_env.setenv("AGENT_RUN_TIMEOUT_SECONDS", "0.0")
    assert _labels() == ["multistep_guard", "token_budget", "run_timeout"]


def test_truthy_flag_and_positive_numbers_clear_the_list(clean_env):
    """落了闸就不该再报 —— 否则这条告警迟早被静音。"""
    clean_env.setenv("AGENT_MULTISTEP_GUARD", "on")
    clean_env.setenv("AGENT_RUN_TOKEN_BUDGET", "200000")
    clean_env.setenv("AGENT_RUN_TIMEOUT_SECONDS", "600")
    assert guardaudit.disabled() == []


def test_a_non_numeric_value_counts_as_off(clean_env):
    """写错的值是**尤其**该点名的一种：看着配了、实际走默认（关）。

    与 ``envutil.env_int`` 的口径差别就在这里 —— 那种函数会静默回落到默认值，
    于是一个拼错的值永远不进任何日志。
    """
    clean_env.setenv("AGENT_RUN_TOKEN_BUDGET", "200k")
    assert "token_budget" in _labels()
    clean_env.setenv("AGENT_MULTISTEP_GUARD", "yes-please")
    assert "multistep_guard" in _labels()


def test_report_emits_one_counter_per_unset_switch(sink, clean_env):
    items = guardaudit.report(production=True)
    assert len(items) == 3
    emitted = [(name, labels) for name, labels in sink.counters if name == "agent_guard_unset_total"]
    assert [labels["switch"] for _name, labels in emitted] == [
        "multistep_guard",
        "token_budget",
        "run_timeout",
    ]
    assert all(labels["amount"] == 1 for _name, labels in emitted)


def test_report_is_silent_outside_production(sink, clean_env):
    """开发机上三项本来就该关着：播出去会让所有环境的告警同时变红。"""
    items = guardaudit.report(production=False)
    assert len(items) == 3  # 判断照给，调用方自己决定要不要打日志
    assert [name for name, _labels in sink.counters] == []


def test_report_says_nothing_when_every_switch_is_on(sink, clean_env):
    clean_env.setenv("AGENT_MULTISTEP_GUARD", "1")
    clean_env.setenv("AGENT_RUN_TOKEN_BUDGET", "100000")
    clean_env.setenv("AGENT_RUN_TIMEOUT_SECONDS", "300")
    assert guardaudit.report(production=True) == []
    assert sink.counters == []


def test_metric_labels_are_unique_and_are_documented_in_the_config_table():
    """把改名钉住：改环境变量名却忘了配置表，运维会按旧名去配。

    标签唯一性同样重要：``agent_guard_unset_total{switch}`` 是**合计**口径，
    两个开关共用一个标签的话，"哪道闸没落"就再也分不出来了。
    """
    from pathlib import Path

    labels = [label for _name, label, _why, _kind in guardaudit.SWITCHES]
    assert len(labels) == len(set(labels))

    doc = Path(__file__).resolve().parents[1] / "PRODUCTION_CONFIG.md"
    text = doc.read_text(encoding="utf-8")
    for name, _label, _why, _kind in guardaudit.SWITCHES:
        assert name in text, f"{name} 没写进 PRODUCTION_CONFIG.md 的闸门表"

def test_the_production_template_actually_arms_all_three(clean_env):
    """生产模板里的值必须真的算"落闸" —— 用同一份判据验，不是肉眼看着像。

    为什么值得一条守卫：模板的价值全在"抄过去就对了"。它一旦写成
    ``AGENT_RUN_TOKEN_BUDGET=200k``（写错值）或 ``AGENT_MULTISTEP_GUARD=0``，
    抄过去的人得到的是**看起来配了**的一份环境，而闸门一道没开 —— 这正是这个
    模块存在的理由，模板自己不该成为它的反例。

    ⚠️ 用 ``guardaudit._off`` 验而不是 ``"1" in line``：判据只有一份，
    模板与运行时的口径必须同源，否则守卫会替一个错的判据背书。
    """
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "deploy" / "app" / "production.env"
    assert path.is_file(), "生产模板不见了：deploy/app/production.env"

    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _sep, value = line.partition("=")
        values[name.strip()] = value.strip()

    for name, _label, _why, kind in guardaudit.SWITCHES:
        assert name in values, f"生产模板里没有 {name}"
        clean_env.setenv(name, values[name])
        assert not guardaudit._off(name, kind), (
            f"生产模板把 {name} 写成 {values[name]!r}，按本模块的判据仍算没落闸"
        )

def test_the_production_template_turns_the_number_check_on(clean_env):
    """数字核算也是"生产该开、代码默认关"的一项，模板必须显式给值。

    它与三道闸门放在一起，原因相同：默认关是为了让单测快、让开发机安静；
    生产环境默认关意味着"交付里的数字没人核过"，而那是最难在事后发现的一类错。
    这里只断言模板给了**有效值**，``claims.mode()`` 的取值口径仍由
    ``tests/test_agent_delivery_claims.py`` 钉。
    """
    from pathlib import Path

    from src.agents import claims

    path = Path(__file__).resolve().parents[1] / "deploy" / "app" / "production.env"
    values = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and "=" in line:
            name, _sep, value = line.partition("=")
            values[name.strip()] = value.strip()

    assert "AGENT_DELIVERY_VERIFY_NUMBERS" in values, "生产模板没有打开数字核算"
    mode = values["AGENT_DELIVERY_VERIFY_NUMBERS"]
    assert mode in claims.VERIFY_MODES and mode != "off", f"模板给的是 {mode!r}，等于没开"

"""工具层"纯逻辑 + 降级"路径的钉住用例（不连库、不联网、不落真盘）。

与 ``test_agent_tools_basic.py`` 的分工：那边钉的是**已经覆盖到的**正常路径与几条
典型拒绝文案；这里补的是**同一批工具里那些只在坏情况下才走到的分支** ——
名字规范化、参数契约检查、AST 白名单的每一类拒绝、检索的四种降级、落盘前的空内容
检查、长期记忆在"没有 DB_URL"时的确定性返回。

为什么这些分支值得单独钉：它们的共同点是**失败时也返回一句人话**。没有异常、
没有 5xx，所以坏掉的唯一症状是"模型被一句错话带偏"或者"用户以为交付了其实没有"。
文件系统只用到**已存在的**仓库文件（``tests/`` 目录），不建临时目录 —— 本机沙箱
对临时目录的 mkdir/rmdir 会直接 ``PermissionError``。
"""

from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from agents.tool_context import ToolContext
from agents.usage import Usage

import src.agents.tools as T
from src.agents.steps import ToolContractError
from tests._agents_testkit import EmptyRetriever, FakeRetriever, make_ctx

#: 一个**不会被创建**的字面路径：``list_assets`` / ``read_asset`` 只看它是不是目录。
NO_DIR = Path(__file__).resolve().parent / "_no_such_assets"

#: 真实存在的目录（本测试文件所在目录），用来测"读得到"与"列得出"。
HERE = Path(__file__).resolve().parent


class _RecordingWorkspace:
    """假的 workspace：只记录"写了哪个名字、什么正文"，不落盘。

    为什么不能再 monkeypatch ``Path.write_text``：落盘已经走
    ``workspace.Workspace.write``（原子写用 ``open(..., "wb")`` + ``os.replace``），
    绕过了 ``write_text`` —— 继续盯着它只会让用例"看起来绿、其实什么都没验"，
    而且真实写入会落到 ``NO_DIR``，把后面列目录的断言带歪。
    """

    def __init__(self, record: dict) -> None:
        self.record = record

    def write(self, rel: str, text: str, **kwargs) -> Path:
        self.record["rel"] = rel
        self.record["data"] = text
        return NO_DIR / rel


def _invoke(tool, ctx, **kwargs) -> str:
    """按真实链路调一次工具（走 ``on_invoke_tool``，参数是 JSON 串）。

    直接调底层函数不行：``@function_tool`` 之后它已经不是函数，而且只有这条口子
    会经过 ``failure_error_function`` —— "坏情况下回给模型哪句话"正是本文件的对象。
    """
    payload = json.dumps(kwargs, ensure_ascii=False)
    tool_ctx = ToolContext(
        context=ctx,
        usage=Usage(),
        tool_name=tool.name,
        tool_call_id="c1",
        tool_arguments=payload,
    )
    return asyncio.run(tool.on_invoke_tool(tool_ctx, payload))


# --------------------------------------------------------------------------- #
# 一、名字规范化与参数契约（进工具之前的纯函数）
# --------------------------------------------------------------------------- #
def test_safe_name_replaces_illegal_chars_and_caps_length():
    """钉住文件名主干：非法字符变 ``_``、长度截到 60、空结果回落 fallback。

    错的话：模型给的名字里带 ``/`` 或 ``..`` 会直接落成目录穿越；不截长度则在
    Windows 上撞 MAX_PATH，写文件抛 OSError，而报错点离"名字太长"很远。
    """
    assert T._safe_name("My File!!.txt", "asset") == "My_File_txt"
    assert T._safe_name("中文 名字", "asset") == "中文_名字"
    assert T._safe_name("!!!", "asset") == "asset"
    assert T._safe_name("", "asset") == "asset"
    assert len(T._safe_name("a" * 80, "asset")) == 60


def test_declared_names_returns_empty_for_opaque_callable():
    """钉住取不到签名时返回空集（跳过检查），而不是抛异常。

    错的话：某个 C 扩展/内建函数形状的工具会在**调用期**抛 TypeError ——
    等于"这个工具整体不可用"，而它本来只是没法检查多余参数。
    """
    assert T._declared_names(lambda a, b=1: None) == frozenset({"a", "b"})
    assert T._declared_names(42) == frozenset()


def test_extra_args_ignores_unusable_payloads():
    """钉住参数契约检查的四种"不判"：拿不到原始串、不是 JSON、不是对象、没有形参。

    错的话：官方自己会报的 JSON 错被这里抢先报成"多给了参数"，模型会去改参数名
    （而真正的问题是它生成了坏 JSON）；或者非对象载荷让 ``.keys()`` 抛 AttributeError。
    """

    def fn(a):
        return a

    assert T._extra_args("t", fn, SimpleNamespace(tool_arguments='{"a":1,"b":2}')) == frozenset({"b"})
    assert T._extra_args("t", fn, SimpleNamespace()) == frozenset()
    assert T._extra_args("t", fn, SimpleNamespace(tool_arguments="not-json")) == frozenset()
    assert T._extra_args("t", fn, SimpleNamespace(tool_arguments="[]")) == frozenset()
    assert T._extra_args("t", 42, SimpleNamespace(tool_arguments='{"a":1}')) == frozenset()


def test_reject_extra_args_lists_fields_and_accepted_names():
    """钉住拒绝文案同时给出"多了什么"与"只接受什么"。

    错的话：只说"参数错了"模型会换个名字再撞一次；而不列已声明参数，它不知道
    自己以为存在的 ``filters`` 根本不在契约里。
    """

    def fn(a):
        return a

    T._reject_extra_args("demo", fn, SimpleNamespace(tool_arguments='{"a":1}'))

    with pytest.raises(ToolContractError) as info:
        T._reject_extra_args("demo", fn, SimpleNamespace(tool_arguments='{"a":1,"zz":2}'))
    message = str(info.value)
    assert "不认识这些参数" in message
    assert "zz" in message
    assert "它只接受：a" in message


# --------------------------------------------------------------------------- #
# 二、AST 白名单求值：每一类拒绝都要有文案
# --------------------------------------------------------------------------- #
def test_eval_node_rejects_non_numeric_constants():
    """钉住 ``True`` / 复数 / 字符串字面量一律拒。

    错的话：``True`` 是 ``int`` 的子类，会静默算成 1 —— 模型写 ``True + 1``
    想要的是逻辑判断，得到的却是一个看起来正常的数字。
    """
    for source in ("True", "1j", "'abc'"):
        with pytest.raises(ToolContractError) as info:
            T._eval_node(ast.parse(source, mode="eval"))
        assert "只支持数字字面量" in str(info.value)


def test_eval_node_rejects_unlisted_operator_and_node_types():
    """钉住黑名单之外的三类形态：非白名单运算符、未知名字、非表达式写法。

    错的话：``@``（矩阵乘）漏进白名单会在 ``operator.matmul`` 上抛 TypeError；
    ``foo`` 被当成名字查表得到 KeyError；列表字面量走到最后的兜底之前先 AttributeError。
    """
    with pytest.raises(ToolContractError) as info:
        T._eval_node(ast.parse("2 @ 3", mode="eval"))
    assert "不支持这个运算符" in str(info.value)

    with pytest.raises(ToolContractError) as info:
        T._eval_node(ast.parse("foo + 1", mode="eval"))
    assert "不认识名字" in str(info.value)

    with pytest.raises(ToolContractError) as info:
        T._eval_node(ast.parse("[1, 2]", mode="eval"))
    assert "不支持这种写法" in str(info.value)


def test_eval_node_rejects_keyword_calls_and_method_calls():
    """钉住两次调用形态的拒绝：关键字参数、对象方法。

    错的话：``min(1, b=2)`` 直接传给 ``min`` 会 TypeError（而不是给模型一句可操作的话）；
    ``(1).bit_length()`` 如果不是在 ``func`` 上被拦，会执行任意属性调用 —— 这是
    "不用 eval" 的边界本身。
    """
    with pytest.raises(ToolContractError) as info:
        T._eval_node(ast.parse("min(1, b=2)", mode="eval"))
    assert "不接受关键字参数" in str(info.value)

    with pytest.raises(ToolContractError) as info:
        T._eval_node(ast.parse("(1).bit_length()", mode="eval"))
    assert "不支持这个函数" in str(info.value)


def test_format_number_boundaries():
    """钉住结果格式化的四个边界：整数化、10 位有效、超大整数、非有限数/复数。

    错的话：``3.0`` 会显示成 ``3.0``（模型据此以为有小数精度）；``10**41``
    直接拼进上下文（几十位数字没有信息量却占 token）；``inf`` 被当成正常结果
    返回给用户 —— 这是"算错了但看起来算完了"的典型。
    """
    assert T._format_number(3.0) == "3"
    assert T._format_number(0.5) == "0.5"
    assert T._format_number(1 / 3) == "0.3333333333"
    assert T._format_number(10) == "10"

    for bad in (complex(1, 2), float("inf"), 10**41, object()):
        with pytest.raises(ToolContractError):
            T._format_number(bad)


def test_calculate_rejects_bad_syntax_long_input_and_overflow():
    """钉住 ``calculate`` 在 AST 之外的三条拒绝：语法错、超长、非有限结果。

    错的话：``1+`` 会让 ``ast.parse`` 抛 SyntaxError 冒到模型侧变成"工具崩了"；
    超长输入会白占一个工具线程去解析一段散文；``1e308*10`` 得到 ``inf`` 后如果
    不拦，返回的是 ``"1e308*10 = inf"`` —— 一个看似成功的错误答案。
    """
    assert "不是一个合法的算术表达式" in _invoke(T.calculate, make_ctx(NO_DIR), expression="1+")
    assert "超过上界 300" in _invoke(T.calculate, make_ctx(NO_DIR), expression="1" * 301)
    assert "不是有限数" in _invoke(T.calculate, make_ctx(NO_DIR), expression="1e308*10")
    # 定义域错误（log(0)）走 ValueError 分支，必须与"除数是零"分开报。
    assert "计算失败" in _invoke(T.calculate, make_ctx(NO_DIR), expression="log(0)")


# --------------------------------------------------------------------------- #
# 三、资产：列目录 / 读文件
# --------------------------------------------------------------------------- #
def test_list_assets_without_directory_says_nothing_saved():
    """钉住"目录不存在"与"目录为空"给同一句话。

    错的话：目录不存在时 ``iterdir()`` 抛 FileNotFoundError —— 一个只是"还没写过文件"
    的状态被报成工具故障。
    """
    assert _invoke(T.list_assets, make_ctx(NO_DIR)) == "本次任务还没有落盘任何文件。"


def test_list_assets_caps_at_fifty_and_reports_the_rest(monkeypatch):
    """钉住 50 条上限与"其余 N 个未列出"的提示。

    错的话：一次任务落了几百个文件时，目录清单会把上下文顶爆 —— 而它本来只是
    让模型确认文件名；不提示"还有剩余"则模型会以为清单是全集。
    """

    class _Entry:
        def __init__(self, index: int) -> None:
            self.name = f"f{index}.txt"
            self.index = index

        def is_file(self) -> bool:
            return True

        def stat(self):
            return SimpleNamespace(st_size=self.index, st_mtime=1_700_000_000 + self.index)

    class _Base:
        def is_dir(self) -> bool:
            return True

        def iterdir(self):
            return iter([_Entry(i) for i in range(51)])

    monkeypatch.setattr(T, "_asset_base", lambda ctx: _Base())
    text = _invoke(T.list_assets, make_ctx(NO_DIR))

    assert "共 51 个文件" in text
    assert "最多列 50 个" in text
    assert "…其余 1 个未列出。" in text
    assert "- f50.txt（50 字节" in text


def test_list_assets_hides_directories(monkeypatch):
    """钉住只列文件：子目录不能混进资产清单。

    错的话：模型会拿到一个"文件"名去 ``read_asset``，而它是个目录 ⇒ 必然读失败，
    且失败信息说"没有这个文件"，与清单自相矛盾。
    """

    class _Entry:
        def __init__(self, name: str, is_file: bool) -> None:
            self.name = name
            self._is_file = is_file

        def is_file(self) -> bool:
            return self._is_file

        def stat(self):
            return SimpleNamespace(st_size=1, st_mtime=1_700_000_000)

    class _Base:
        def is_dir(self) -> bool:
            return True

        def iterdir(self):
            return iter([_Entry("keep.txt", True), _Entry("subdir", False)])

    monkeypatch.setattr(T, "_asset_base", lambda ctx: _Base())
    text = _invoke(T.list_assets, make_ctx(NO_DIR))

    assert "keep.txt" in text
    assert "subdir" not in text


def test_read_asset_rejects_empty_name_and_traversal():
    """钉住 ``name`` 的空值与目录穿越两条拒绝。

    错的话：空名字会读到目录本身（``read_text`` 抛 IsADirectoryError）；
    ``../`` 不被拦就能读到仓库里任意文件（凭证、源码）—— 这是工具层唯一的边界检查，
    且 ``name`` 是**模型生成**的，完全可能写出 ``../../.env``。
    """
    ctx = make_ctx(NO_DIR)
    ctx.asset_dir = HERE

    assert "name 是空的" in _invoke(T.read_asset, ctx, name="  ")
    assert "指到了目录外面" in _invoke(T.read_asset, ctx, name="../escape.txt")


def test_read_asset_missing_file_lists_available_names():
    """钉住"文件不存在"时把可读清单一起回给模型。

    错的话：只说"没有这个文件"，模型只能盲猜下一个名字 —— 而名字是
    ``save_text_asset`` 规范化过的（与它写的不一定一致），猜十次也猜不中。
    """
    ctx = make_ctx(NO_DIR)
    ctx.asset_dir = HERE

    text = _invoke(T.read_asset, ctx, name="no_such_asset_zz.txt")
    assert "没有这个文件：no_such_asset_zz.txt" in text
    assert "当前可读的：" in text
    # 清单只列前 20 个（按名字排序），所以断言的是排序最靠前那个文件，而不是某个特定名字。
    assert "当前可读的：__init__.py" in text


def test_read_asset_reports_empty_directory_hint():
    """钉住资产目录还不存在时的提示是"目录里还没有文件"，不是空字符串。

    错的话：``base.iterdir()`` 在目录不存在时被调用 ⇒ FileNotFoundError；
    或者 hint 拼成 ``"当前可读的：。"`` —— 模型会以为清单被截断了。
    """
    text = _invoke(T.read_asset, make_ctx(NO_DIR), name="anything.txt")
    assert "（目录里还没有文件）" in text


def test_read_asset_reads_utf8_text(monkeypatch):
    """钉住成功路径：按 UTF-8 读回原样正文。

    错的话：用系统默认编码（Windows 是 GBK）读 UTF-8 文件会乱码或 UnicodeDecodeError，
    而模型拿到乱码正文后仍会把它当事实引用。
    """
    ctx = make_ctx(NO_DIR)
    ctx.asset_dir = HERE

    text = _invoke(T.read_asset, ctx, name="test_guard.py")
    assert "def test_" in text


def test_read_asset_degrades_on_binary_and_os_error(monkeypatch):
    """钉住两条读失败分支：非 UTF-8 与 OSError 都要返回人话而不是抛。

    错的话：读到图片/压缩包时 UnicodeDecodeError 直接冒到工具层，按通用错误报
    "工具崩了"；而权限/占用（OSError）在 Windows 上很常见，抛出去会让一条只读
    动作打断整轮对话。
    """
    ctx = make_ctx(NO_DIR)
    ctx.asset_dir = HERE
    original = Path.read_text

    def raise_unicode(self, *args, **kwargs):
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    monkeypatch.setattr(Path, "read_text", raise_unicode)
    assert "不是 UTF-8 文本" in _invoke(T.read_asset, ctx, name="test_guard.py")

    def raise_oserror(self, *args, **kwargs):
        raise OSError("文件被占用")

    monkeypatch.setattr(Path, "read_text", raise_oserror)
    assert "读取 test_guard.py 失败" in _invoke(T.read_asset, ctx, name="test_guard.py")

    monkeypatch.setattr(Path, "read_text", original)


# --------------------------------------------------------------------------- #
# 四、检索：四种降级 + 编号偏移
# --------------------------------------------------------------------------- #
def test_kb_search_unavailable_without_retriever_factory():
    """钉住"没有装配检索器"时的确定性返回。

    错的话：``None.search(...)`` 抛 AttributeError，被通用错误兜住后模型看到的是
    "工具坏了"，而真实原因是这个部署没有知识库 —— 它会一直重试同一个工具。
    """
    ctx = make_ctx(NO_DIR)
    ctx.retriever_factory = None

    assert "检索不可用" in _invoke(T.kb_search, ctx, query="限流")


def test_kb_search_numbers_citations_globally(monkeypatch):
    """钉住引用编号按**已有条数**偏移，而不是每次从 [1] 重新开始。

    错的话：第二轮检索的 [1] 与第一轮的 [1] 撞号，出口护栏会把引用判成重复或错配，
    用户看到的出处指向错误的文档。
    """
    ctx = make_ctx(NO_DIR, FakeRetriever())

    first = _invoke(T.kb_search, ctx, query="限流")
    assert "[1] rate_limit.md" in first
    assert "限流采用加权滑动窗口" in first
    assert len(ctx.citations) == 1

    second = _invoke(T.kb_search, ctx, query="限流再查")
    assert "[2] rate_limit.md" in second
    assert [c["n"] for c in ctx.citations] == [1, 2]
    assert ctx.stats.retrieval_calls == 2
    assert ctx.stats.retrieved_chunks == 2


def test_kb_search_empty_recall_is_not_an_error():
    """钉住空召回：返回"检索不到"并记一次空召回计数。

    错的话：空列表被当成异常处理，模型会被告知"知识库暂时不可用" ——
    它会据此拒绝回答，而实际上知识库里就是没有这条。
    """
    ctx = make_ctx(NO_DIR, EmptyRetriever())

    assert "检索不到与这个问题相关的片段" in _invoke(T.kb_search, ctx, query="不存在的问题")
    assert ctx.stats.empty_retrievals == 1
    assert ctx.stats.retrieved_chunks == 0


def test_kb_search_retriever_error_degrades(monkeypatch):
    """钉住检索器抛错：吞掉、返回"暂时不可用"，不把异常带进 agent 链路。

    错的话：向量库抖动一次就让整轮对话 500 —— 而检索是增强，不是必须成功。
    """

    class _Boom:
        def search(self, query, top_k=3):
            raise RuntimeError("索引崩了")

    ctx = make_ctx(NO_DIR)
    ctx.retriever_factory = lambda: _Boom()

    assert "检索失败（知识库暂时不可用）" in _invoke(T.kb_search, ctx, query="限流")


def test_kb_search_unparsable_snippets_degrade(monkeypatch):
    """钉住"检索到了但正文全空"：按失败处理，而不是拼一堆空条目进上下文。

    错的话：模型拿到 ``[1] x.md`` 后面什么都没有的条目，会当成"查过了、没结论"，
    最终交出一份没有依据却看起来很确定的答复。
    """
    monkeypatch.setattr(T, "build_citations", lambda hits: [{"source": "x.md", "snippet": "   "}])
    ctx = make_ctx(NO_DIR, FakeRetriever())

    assert "检索到的片段没有正文" in _invoke(T.kb_search, ctx, query="限流")
    assert ctx.citations == []


# --------------------------------------------------------------------------- #
# 五、落盘前的空内容检查
# --------------------------------------------------------------------------- #
def test_save_text_asset_rejects_empty_content():
    """钉住空正文拒绝：不能写出一个空文件还回"已保存"的路径。

    错的话：失败要到用户打开文件时才发现，而步骤清单上这一步是成功的 ——
    "隐形失败"里最难查的一类。
    """
    assert "content 是空的" in _invoke(T.save_text_asset, make_ctx(NO_DIR), name="note", content="   ")


def test_generate_image_rejects_empty_prompt():
    """钉住空画面描述拒绝（与 ``save_text_asset`` 同一条纪律）。

    错的话：会落一份只有 ``prompt: `` ``style: flat`` 的 sidecar，返回值仍是资产路径，
    下游以为图已经"生成"了。
    """
    assert "prompt 是空的" in _invoke(T.generate_image, make_ctx(NO_DIR), prompt="  ")


def test_save_text_asset_writes_and_registers_without_touching_disk(monkeypatch):
    """钉住落盘成功路径：文件名规范化、登记到 ``ctx.assets``、计数 +1。

    错的话：文件写到了别处（模型 ``read_asset`` 找不到），或者没登记 ——
    收尾时"本次产出了哪些文件"就是空的，用户拿不到东西却显示完成。
    """
    written = {}

    monkeypatch.setattr(T, "_ensure_dir", lambda path: Path(path))
    monkeypatch.setattr(T, "_asset_workspace", lambda base: _RecordingWorkspace(written))

    ctx = make_ctx(NO_DIR)
    result = _invoke(T.save_text_asset, ctx, name="会议纪要", content="正文正文")

    assert result.endswith("会议纪要.txt")
    assert written["rel"] == "会议纪要.txt"
    assert written["data"] == "正文正文"
    assert ctx.assets == [result]
    assert ctx.stats.assets == 1


def test_generate_image_records_sidecar_params(monkeypatch):
    """钉住占位图实现写出的 sidecar 内容与登记。

    错的话：sidecar 里没有 prompt/style，接真实图像服务时无法复现"当时要的是什么图"；
    或资产没登记，交付时这张"图"凭空消失。
    """
    written = {}

    monkeypatch.setattr(T, "_ensure_dir", lambda path: Path(path))
    monkeypatch.setattr(T, "_asset_workspace", lambda base: _RecordingWorkspace(written))

    ctx = make_ctx(NO_DIR)
    result = _invoke(T.generate_image, ctx, prompt="一只猫", style="watercolor")

    assert result.endswith("一只猫.prompt.txt")
    assert written["rel"] == "一只猫.prompt.txt"
    assert "prompt: 一只猫" in written["data"]
    assert "style: watercolor" in written["data"]
    assert ctx.assets == [result]
    assert ctx.stats.assets == 1


# --------------------------------------------------------------------------- #
# 六、交付与长期记忆：没有上下文时的确定性降级
# --------------------------------------------------------------------------- #
def test_deliver_requires_task_context_and_records_review_flag():
    """钉住交付的三态：没有上下文→失败；普通交付→"已交付"；要复核→"已过目"。

    错的话：没有上下文时仍返回"已交付"（用户什么都没收到）；或者 ``needs_review``
    没写进 ``delivered``，收尾的判定表读不到这次"模型自己要求审核"的声明。
    """
    assert "缺少任务上下文" in _invoke(T.deliver, None, content="正文")

    ctx = make_ctx(NO_DIR)
    assert _invoke(T.deliver, ctx, content="  正文  ") == "已交付。"
    assert ctx.delivered["delivery"] == "正文"
    assert ctx.delivered["delivery_reviewed"] is False

    reviewed = make_ctx(NO_DIR)
    assert "已过目" in _invoke(T.deliver, reviewed, content="敏感结论", needs_review=True)
    assert reviewed.delivered["delivery_reviewed"] is True


def test_deliver_rejects_empty_content():
    """钉住空交付必须抛（不能返回一句"失败"）。

    错的话：返回文本在步骤清单里算 ``ok``，收尾判定会把这一步记成"做成了"，
    而用户实际收到一片空白 —— 看板上这一轮是成功的。
    """
    assert "content 是空的" in _invoke(T.deliver, make_ctx(NO_DIR), content="  ")


def test_remember_degrades_without_context_or_owner(monkeypatch):
    """钉住记忆写入前的三条早退：无上下文、无归属用户、功能关闭。

    错的话：匿名调用也去写库（写入一个没有主人的记忆，永远查不回来）；
    或者功能关闭时仍返回"已记住"，用户以为说过的规矩下一轮会生效。
    """
    assert "缺少任务上下文" in _invoke(T.remember, None, content="记住这条")

    anonymous = make_ctx(NO_DIR)
    assert "没有可归属的用户" in _invoke(T.remember, anonymous, content="记住这条")

    owned = make_ctx(NO_DIR, owner_key="u-1")
    monkeypatch.setattr(T.memory, "remember_memory", lambda **kwargs: {"ok": False, "reason": "disabled"})
    assert "长期记忆功能未开启" in _invoke(T.remember, owned, content="记住这条")


def test_remember_reports_store_failure_instead_of_claiming_success(monkeypatch):
    """钉住写入失败时的返回：必须说"没记住"，不能吞掉。

    错的话：下一轮注入里没有这条，而模型以为记住了 —— 用户发现"说了三遍还是忘"，
    而日志里没有任何错误。
    """
    monkeypatch.setattr(
        T.memory, "remember_memory", lambda **kwargs: {"ok": False, "reason": "RuntimeError"}
    )
    text = _invoke(T.remember, make_ctx(NO_DIR, owner_key="u-1"), content="以后都用中文")
    assert text == "未记住：写入失败（RuntimeError），下一轮不会带上这条。"


def test_remember_reports_digest_and_refresh(monkeypatch):
    """钉住三条成功文案：新增（带编号）、已存在（refreshed）、原文被提炼后的提示。

    错的话：``refreshed`` 被当成新增 ⇒ 模型以为存了两条；提炼发生却不告知 ⇒
    模型下次仍把整段原文塞进来，反复走一遍提炼。
    """
    monkeypatch.setattr(T.memory_digest, "digest_above", lambda: 10)
    monkeypatch.setattr(T.memory_digest, "digest", lambda raw, kind, stats=None: "压缩后")

    added = {"ok": True, "action": "added", "id": "m-1", "superseded": []}
    monkeypatch.setattr(T.memory, "remember_memory", lambda **kwargs: added)
    raw = "这是一条很长很长的记忆正文"
    text = _invoke(T.remember, make_ctx(NO_DIR, owner_key="u-1"), content=raw)
    assert "已记住（编号 m-1）" in text
    assert f"原文 {len(raw)} 字，已提炼成 3 字再保存" in text

    refreshed = {"ok": True, "action": "refreshed", "id": "m-1"}
    monkeypatch.setattr(T.memory, "remember_memory", lambda **kwargs: refreshed)
    assert "已经记过" in _invoke(T.remember, make_ctx(NO_DIR, owner_key="u-1"), content="短记忆")


def test_forget_degrades_and_reports_hits(monkeypatch):
    """钉住作废工具的早退与两种结果：没给标识、没命中、命中 N 条。

    错的话：两个参数都空时按"没找到"返回，模型会以为**查过了**，实际上它连
    要找什么都没说；命中数没报出来则模型无法确认到底撤掉了几条。
    """
    assert "缺少任务上下文" in _invoke(T.forget, None)

    anonymous = make_ctx(NO_DIR)
    assert "没有可归属的用户" in _invoke(T.forget, anonymous)

    owned = make_ctx(NO_DIR, owner_key="u-1")
    assert "至少给一个" in _invoke(T.forget, owned)

    monkeypatch.setattr(T.memory, "forget_memory", lambda **kwargs: 0)
    assert "没找到匹配的记忆" in _invoke(T.forget, owned, content="不存在")

    monkeypatch.setattr(T.memory, "forget_memory", lambda **kwargs: 2)
    assert "已作废 2 条" in _invoke(T.forget, owned, memory_id="m-1")


def test_recall_memory_renders_empty_and_pinned_items(monkeypatch):
    """钉住查询结果的三种渲染：查不了、没查到、查到（pinned 带 ★ 与编号）。

    错的话："查不了"被渲染成"没查到"，模型会据此断言"用户没说过这件事" ——
    而真实原因是库没连上；pinned 标记丢了则排序信息在渲染层被抹平。
    """
    assert "缺少任务上下文" in _invoke(T.recall_memory, None)

    anonymous = make_ctx(NO_DIR)
    assert "没有可归属的用户" in _invoke(T.recall_memory, anonymous)

    owned = make_ctx(NO_DIR, owner_key="u-1")
    monkeypatch.setattr(T.memory, "recall", lambda **kwargs: {"ok": False, "reason": "RuntimeError"})
    assert "查询失败（RuntimeError）" in _invoke(T.recall_memory, owned)

    monkeypatch.setattr(T.memory, "recall", lambda **kwargs: {"ok": True, "items": []})
    assert "没查到相关记忆" in _invoke(T.recall_memory, owned)

    monkeypatch.setattr(
        T.memory,
        "recall",
        lambda **kwargs: {
            "ok": True,
            "items": [
                {"id": "m-1", "kind": "preference", "content": "先给结论", "pinned": True},
                {"id": "m-2", "kind": "project", "content": "用 Postgres", "pinned": False},
            ],
        },
    )
    text = _invoke(T.recall_memory, owned, query="怎么答")
    assert "查到 2 条相关记忆" in text
    assert "★[preference] (m-1) 先给结论" in text
    assert "[project] (m-2) 用 Postgres" in text


# --------------------------------------------------------------------------- #
# 七、大纲渲染（确定性步骤，不是工具）
# --------------------------------------------------------------------------- #
def test_render_slide_deck_renders_title_subtitle_and_notes(monkeypatch):
    """钉住 Markdown 渲染的固定形状：标题、副标题、编号、要点、备注。

    错的话：``speaker_notes`` 被丢（讲课的人看不到备注）；或编号从 0 开始
    （PPT 页码与正文对不上）；或空行没插，Markdown 会把相邻条目并成一段。
    """
    written = {}

    def fake_write(self, data, *args, **kwargs):
        written["data"] = data
        return len(data)

    monkeypatch.setattr(T, "_ensure_dir", lambda path: Path(path))
    monkeypatch.setattr(Path, "write_text", fake_write)

    deck = json.dumps(
        {
            "title": "季度复盘",
            "subtitle": "Q3",
            "slides": [
                {"title": "结论", "bullets": ["一", "二"], "speaker_notes": "讲慢一点"},
                {"title": "下一步", "bullets": ["三"]},
            ],
        },
        ensure_ascii=False,
    )
    result = T.render_slide_deck(deck, NO_DIR)

    assert result.endswith("deck.md")
    text = written["data"]
    assert text.startswith("# 季度复盘\n")
    assert "_Q3_" in text
    assert "## 1. 结论" in text
    assert "- 一" in text and "- 二" in text
    assert "  > 备注：讲慢一点" in text
    assert "## 2. 下一步" in text
    # 兼容别名必须指向同一个实现（示例/文档里用的是 render_deck）。
    assert T.render_deck is T.render_slide_deck
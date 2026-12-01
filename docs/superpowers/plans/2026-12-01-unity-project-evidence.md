# Unity Project MCP 工程查询 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让 LoopForge Chat 在同一个 Unity Git 快照中查到相关定义、配置、测试入口及场景和 Prefab 绑定。

**Architecture:** `Project.invoke` 统一校验快照与查询预算。排序搜索复用授权 Git 目录及文本读取，场景和 Prefab 通过独立的 Unity 文本对象解析器查询。现有 MCP 网关接入新工具，项目 Bot 提示词指导实际使用。

**Tech Stack:** Python 3.11+，现有 MCP Python SDK，Git for Windows，pytest。继续使用现有依赖。

**Spec:** `docs/superpowers/specs/2026-12-01-unity-project-evidence-design.md`

## Global Constraints

- 实现范围限定在 Unity Project MCP 仓库及 LoopForge 项目 Bot 配置。LoopForge 接入使用现有项目 MCP、角色和 Chat API。
- 新工具要求从 `get_project_info` 取得完整 `expected_commit`。响应保留 `success`、`commit`、`data`、`meta` 和业务错误码。路径为 Git 仓库相对路径，文本行号从 1 开始。
- 复用当前的路径权限、Git blob、Package 脱敏、快照保留、并发、期限及大小限制。文本和结构化 MCP 结果保持一致。
- 本期证据来源是 Git 快照。测试结果、现场 Console 与运行时行为需要相应的实测证据。
- 从独立工作树开始。在每个任务中先运行新测试确认它锁定缺失行为，再实现并运行相关测试。提交前检查变更和测试结果。
- 用已有的 Windows Python 环境运行 pytest。工作树在 WSL 时将项目和测试路径转为 Windows 路径。完整 Windows admin 用例需在含项目本地 `.venv` 的检出运行。

## Review Focus

- 后续页改变查询、路径或模式时拒绝旧游标。完整分页无重复、无遗漏。见任务 1。
- 内含 Unicode 的配置和 C# 查询在排序中保持字面匹配。原始 Package URL、禁止路径及跳过的二进制文件遵守现有范围。见任务 2。
- 排序扫描超时时清楚报告覆盖缺口。已返回的完整前页只能用同一次查询的稳定排序续查。见任务 2。
- 重名和循环父引用返回可定位的候选或缺口。长 FileID 精确保持，空的持久监听列表保留其显式含义。见任务 3。
- 两个 Prefab 中相同的 FileID 仍按 GUID 解析。缺失、跨级或不完整的目标保留来源和原因。见任务 4。

## 文件职责

| 文件 | 职责 |
| --- | --- |
| `src/unity_project_mcp/models.py` | 现有分页和游标签名，供排序查询复用校验。 |
| `src/unity_project_mcp/project.py` | 工具路由、快照校验、到期处理和现有文本查询。 |
| `src/unity_project_mcp/project_search.py` | 工程发现的类别、命中和排序。 |
| `src/unity_project_mcp/serialized_objects.py` | Unity YAML 对象块、层级、字段、监听和直接 Prefab 关联。 |
| `src/unity_project_mcp/assets.py` | 资源域入口和现有 GUID 索引。 |
| `src/unity_project_mcp/server.py` | MCP 工具签名、工具描述及传输。 |
| `README.md`、`docs/main-bot-system-prompt.md`、`docs/loopforge-integration.md` | 工具用法、Bot 指引和接入验收。 |

## Task 1 — 现有文本查询续页

**Files** `src/unity_project_mcp/project.py`、`src/unity_project_mcp/server.py`、`tests/test_project.py`、`tests/test_transport.py`。

**Interfaces** 为 `Project.search_code(..., cursor: str | None = None) -> Page`、`Project.find_references(..., cursor: str | None = None) -> Page` 及相应 MCP 签名追加可选参数。`Project.matches` 把它传入 `Pagination.page`。

- [ ] 在 `tests/test_project.py` 写 `test_text_search_pages_and_binds_query`。用同一个 SHA 和 `limit=1` 多次查 `InventoryManager`，拼接数据等于默认顺序，跨页结果唯一。将游标传给不同词、不同路径或另一工具，断言 `INVALID_CURSOR`。覆盖原有的 `find_references` 的 `confidence="text_candidate"`。在 `tests/test_transport.py` 验证两个工具的公开 schema 声明了可选 `cursor`，并使用 LoopForge 的文本块调用 `search_code` 的第二页。

  ```python
  assert first["data"] + second["data"] == complete["data"]
  assert second["meta"]["next_cursor"] is None
  assert changed_query["error"]["code"] == "INVALID_CURSOR"
  ```
- [ ] 运行 `pytest -q tests/test_project.py -k pages_and_binds_query`，确认现有参数或续页行为导致新测试失败。
- [ ] 给流式 `matches(..., cursor=None)` 加绑定。绑定包括有效目录或文件、词、扩展名、大小写、上下文、符号与普通查询模式。按照现有路径和行顺序使用签名偏移。页大小可变，查询本身保持一致。保持 `partial_reason`、`skipped_files` 及文本裁剪标记。MCP 工具描述说明 `meta.next_cursor`。
- [ ] 运行 `pytest -q tests/test_project.py tests/test_transport.py`，检查新续页及旧参数约定。
- [ ] 提交 `feat: paginate Unity text searches`。

## Task 2 — 工程定位

**Files** 新建 `src/unity_project_mcp/project_search.py`、`tests/test_project_search.py`。修改 `models.py`、`project.py`、`server.py` 和 `tests/test_transport.py`。

**Interfaces** `search_project(project: Project, query: str, path: str | None = None, kinds: list[SearchKind] | None = None, limit: int | None = None, cursor: str | None = None) -> Page`。`SearchKind` 为 `file`、`definition`、`config`、`test`、`documentation` 的 Literal。工具 `search_project(query, expected_commit, path=None, kinds=None, limit=None, cursor=None)` 通过 `Project.invoke` 调用。每条记录含 `kind`、`match`、`path`，文本命中还含 `line`、`text` 和行裁剪状态。类型声明的 `match` 为 `declaration_candidate`。

- [ ] 在独立 Git fixture 写 `test_search_project_ranks_and_paginates`。查 `InventoryManager` 时 C# 声明在同名文件路径之前，注释里的签名不当作声明，按 `kinds=["test"]` 查到命名或目录标明的测试入口。多页拼接等于完整排序，不同类别的请求拒绝旧游标。
- [ ] 写 `test_search_project_reads_config_without_exposing_excluded_content`。分别查 UTF-16 文本或 `.asset` 中的 `Straße`，查询 `STRASSE` 返回实际行。只按字段名即可定位 ScriptableObject 配置。显式受禁路径返回 `PATH_NOT_ALLOWED`，二进制和 LFS 按覆盖缺口计数，包清单返回脱敏文本。写 `test_search_project_reports_incomplete_ranking`，在扫描有结果后模拟超时。首页保留已得命中及 `SEARCH_TIMEOUT`，续页超时时返回该错误，避免推进未知排序。在 Project 入口断言缺 SHA 时 `INVALID_ARGUMENT`，错配时 `COMMIT_MISMATCH`。

  ```python
  assert ranked["data"][0]["kind"] == "definition"
  assert ranked["data"][0]["match"] == "declaration_candidate"
  assert partial["meta"]["partial_reason"] == "SEARCH_TIMEOUT"
  assert partial["meta"]["next_cursor"] is None
  ```
- [ ] 运行 `pytest -q tests/test_project_search.py`，确认缺少新工具是失败原因。
- [ ] 实现 `project_search.search_project`。从 `Project._files_in` 取授权文件，通过 `Git.blobs`、`decode_text` 和 `Project._redact_file_text` 批读可索引格式。按文件及类别保留最佳命中。使用精确查询词匹配优先级、类别顺序 definition/config/test/documentation/file、路径和行号构建稳定排序。文件名允许二进制资源，场景和 Prefab 的内容由对象工具读取。文本配置包含 `.asset`、可读 ProjectSettings、包 JSON、程序集和常见文本配置文件。使用 `Project._line` 保持原文及字节预算。
- [ ] 复用分页签名和校验偏移，为排序检索有界保留足够生成当前页的候选。绑定规范化的词、范围及类别。将工具加入声明和 Git 快照调度，沿用查询剩余时间检查与部分结果处理。更新传输测试的工具集合，检查该工具有只读注解、必填 SHA，以及文本和结构化数据相同。
- [ ] 运行 `pytest -q tests/test_project_search.py tests/test_project.py tests/test_transport.py`，确认排序、游标和传输断言通过。
- [ ] 提交 `feat: discover Unity project evidence by category`。

## Task 3 — 场景和 Prefab 对象、组件与事件

**Files** 新建 `src/unity_project_mcp/serialized_objects.py` 和 `tests/test_serialized_objects.py`。修改 `assets.py`、`project.py`、`server.py` 和 `tests/test_transport.py`。

**Interfaces** `read_asset_objects(assets: Assets, path: str, object_path: str | None = None, file_id: str | None = None, limit: int | None = None, cursor: str | None = None) -> Page`，由 `Assets.get_unity_asset_objects` 和必填 `expected_commit` 的 MCP 签名暴露。返回行 `kind` 为 `game_object`、`prefab_instance`、`component`、`field`、`event_listener` 或 `prefab_override`，都带源 `path`、`line` 和十进制字符串 ID。任务 4 补齐 `prefab_override`。

- [ ] 写 `test_object_paths_are_selectable_and_ambiguous_names_keep_ids`。合成 Prefab 包含 `Canvas/Buy` 重名对象、RectTransform 父链、FileID `9007199254740993` 和 `-7`。按路径返回两个候选及 `meta.selection="ambiguous"`，按 FileID 返回指定对象。路径和 ID 同时传入返回 `INVALID_ARGUMENT`，无匹配选择器返回 `OBJECT_NOT_FOUND`。覆盖跨页顺序、错误绑定游标、非 Unity 文本和权限边界。
- [ ] 写 `test_component_script_fields_and_persistent_listener`。用同一 Git 提交上的 `.cs.meta` 解析脚本路径。核对组件 `m_Enabled`、可交互字段、`m_OnClick` 下的持久目标、`m_MethodName`、`m_CallState` 和各自行号。加入文件内循环父引用和显式空监听列表，分别检查未解析父路径的原因及该序列化空列表的证据行。

  ```python
  assert {row["file_id"] for row in ambiguous["data"]} == {"9007199254740993", "-7"}
  assert selected["data"][0]["object_path"] == "Canvas/Buy"
  assert listener["method_name"] == "OnBuy"
  assert listener["call_state"] == 2
  ```
- [ ] 运行 `pytest -q tests/test_serialized_objects.py`，确认缺少工具是失败原因。
- [ ] 在 `serialized_objects.py` 用 Unity 对象块头识别 class ID、FileID 和 `stripped`。保留来源行号，按字段和列表边界解析 Unity 写出的缩进与流式引用。通过 GameObject 的组件引用及 Transform/RectTransform 的父级引用找到层级。对异常父链提供状态并保留 ID。详情输出组件、标量或对象引用字段及事件监听条目，使用既有 GUID 权限和响应上限。
- [ ] 在 Assets、Project 与 MCP 注册读取路径和签名。保持文件顺序，与规范化的资产路径和选择器绑定游标。更新传输测试的工具集合，检查只读注解、必填 SHA、成功和错误的业务 JSON。
- [ ] 运行 `pytest -q tests/test_serialized_objects.py tests/test_p1.py tests/test_transport.py`，确认对象、监听和工具入口断言通过。
- [ ] 提交 `feat: read Unity object and event evidence`。

## Task 4 — Prefab 实例与直接 override 证据

**Files** `src/unity_project_mcp/serialized_objects.py`、`tests/test_serialized_objects.py`。继续使用任务 3 的接口。

- [ ] 写 `test_prefab_instance_resolves_only_the_named_source_guid`。场景里放 `stripped` 对象和一个直接 Prefab 实例，源文件与另一个资源含相同 FileID。断言通过目标 GUID 到正确源路径和目标锚点，标量与对象引用 override 带 `property_path` 和原行号，源对象与当前选择关联有证据。
- [ ] 写 `test_unresolved_prefab_targets_keep_the_override_source`。覆盖缺少 GUID、FileID 锚点、包含跨级继承的直接源和受限目标。可读的显式 override 保留，跨级源位置可用，缺失或授权范围之外的引用保持未解析状态。重复调用或分页时避免混用相同 FileID。

  ```python
  assert override["target"]["path"] == "client/Assets/Prefabs/Source.prefab"
  assert override["target"]["file_id"] == "9007199254740993"
  assert override["property_path"] == "m_Interactable"
  assert missing_target["target"]["status"] == "unresolved_file_id"
  ```
- [ ] 运行 `pytest -q tests/test_serialized_objects.py -k 'prefab_instance or unresolved_prefab'`，确认新断言失败。
- [ ] 解析 `m_SourcePrefab`、`m_PrefabInstance`、`m_CorrespondingSourceObject` 和 `m_Modifications`。只在同一快照和授权范围内打开直接源文本，核对 GUID 和 FileID，按查询内源路径复用已解析对象块。实例选择返回 override 序列，`stripped` 对象选择提供自己的源定位与可关联字段。保持每条 override 的来源行号和既有预算。
- [ ] 运行 `pytest -q tests/test_serialized_objects.py tests/test_p1.py tests/test_transport.py`，确认直接源和未解析原因均可核对。
- [ ] 提交 `feat: trace direct Unity prefab overrides`。

## Task 5 — Chat 指引、部署与验收

**Files** `README.md`、`docs/main-bot-system-prompt.md`、`docs/loopforge-integration.md`，以及用户授权的项目 Bot 角色配置。

- [ ] 准备三道可复查问题和同一快照 SHA。分别验证现有机制的入口和数据去向、背包需求的已有规则和测试、现有按钮的绑定及 override。固定模型和推理配置，从独立只读 Chat 会话取得当前服务版本的回答与调用摘要。把期望事实、实际引用、工具调用次数和耗时写入工作区外的验收记录。
- [ ] 更新文档和角色提示词范本。给出从 `get_project_info` 到 `search_project`、现有精读工具、`get_unity_asset_objects` 的选择方式。覆盖部分命中、Git 刷新、上下文读、持久监听与运行时验证边界。说明 `next_cursor` 及直接源 Prefab 的使用。
- [ ] 运行计划中的功能与传输测试，核对 `initialize`、`tools/list`、`tools/call` 与旧客户端的文本 JSON。核对文档中的公开名和字段。
- [ ] 提交 `docs: guide LoopForge Chat Unity project investigation`。
- [ ] 完成独立分支评审与最终功能验证后，确认 Windows 部署检出目录 `/mnt/d/unity-project-mcp` 清洁并可快进到功能版本。快进本地部署分支后，用该目录已有的 `.venv` 运行完整 `python -m pytest -q`，包含 Windows 管理脚本用例。
- [ ] 完整 pytest 通过后，用现有 `scripts/restart.ps1` 和已有鉴权配置启动功能版本并确认服务就绪。版本变动时使用固定参考快照或保留的可验证快照得到可比对照。
- [ ] 用 LoopForge API 查看目标项目现有 MCP 绑定与角色的当前版本。向负责这三类问题的绑定角色补充工程查询段落，保存并复读角色以确认版本和绑定。令牌从用户给出的本地路径读取，只用于请求头。
- [ ] 从项目 Chat 重跑三题。核对两个新增工具以只读模式进入调用跟踪，检查 `expected_commit` 与实际引用一致。逐题比对关键事实覆盖、误判及总耗时，验证按钮题取得相同或更多证据所需调用更少。记录任何实际验证缺口和对应的状态。

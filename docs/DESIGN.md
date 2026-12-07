# 系统设计文档 · 工业电缆线规简写查询改写与阻燃词典换版（`cable_gauge_query`）

## 1. 系统定位与架构概览

- 领域：AI/ML - 搜索与推荐
- 核心机制：面向机电采购 AWG/截面积混写查询与阻燃耐火替代词典，提供 NFKC 偏移对齐词法器、Viterbi BIO 阻燃规整、无环同义改写 DAG、温度校准 OOD 与低阻燃错代拦截门、在线 Softmax 载流量排序，以及 WAL 乐观锁词典换版与跨模块缓存失效传播。
- 使用者与场景：工业品搜索与电气采购系统工程师校验混写线规归一化、低阻燃错代拦截单签发、极端得分数值稳定及词典换版原子性。
- **业务对象与输出**：对象：机电采购 AWG/截面积混写电缆查询与阻燃耐火替代词典；结果：规范化导体截面绝缘改写树与低阻燃错代拦截单
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| 线规混写词法器 (`awg_gauge_lexer`) | 解析全半角 AWG/截面积/多芯简写并保留原文字符跨度 | `POST /api/v1/cable/lex` | `src/cable_gauge_query/awg_gauge_lexer/contracts.py` `src/cable_gauge_query/awg_gauge_lexer/gauge_scanner.py` `src/cable_gauge_query/awg_gauge_lexer/service.py` | `tests/test_awg_gauge_lexer.py` |
| 阻燃耐火规整器 (`flame_grade_norm`) | 执行 Viterbi 合法 BIO 解码并映射四维阻燃安全格 | `POST /api/v1/cable/flame/normalize` | `src/cable_gauge_query/flame_grade_norm/contracts.py` `src/cable_gauge_query/flame_grade_norm/flame_mapper.py` `src/cable_gauge_query/flame_grade_norm/service.py` | `tests/test_flame_grade_norm.py` |
| 同义改写树 (`cable_syngraph`) | 检测同义规则环并按长度归一化束搜索生成改写树 | `POST /api/v1/cable/syngraph/rewrite` | `src/cable_gauge_query/cable_syngraph/contracts.py` `src/cable_gauge_query/cable_syngraph/synonym_dag.py` `src/cable_gauge_query/cable_syngraph/service.py` | `tests/test_cable_syngraph.py` |
| 低阻燃错代拦截门 (`sheath_block_gate`) | 校准置信度、拒识 OOD 查询并签发低阻燃错代拦截单 | `POST /api/v1/cable/gate/evaluate` | `src/cable_gauge_query/sheath_block_gate/contracts.py` `src/cable_gauge_query/sheath_block_gate/jacket_guard.py` `src/cable_gauge_query/sheath_block_gate/service.py` | `tests/test_sheath_block_gate.py` |
| 载流量匹配排序器 (`ampacity_match_scorer`) | 校准载流量裕度、RRF 多路融合与在线 Softmax 排序 | `POST /api/v1/cable/ampacity/score` | `src/cable_gauge_query/ampacity_match_scorer/contracts.py` `src/cable_gauge_query/ampacity_match_scorer/ampacity_calibrator.py` `src/cable_gauge_query/ampacity_match_scorer/service.py` | `tests/test_ampacity_match_scorer.py` |
| 词典换版账本 (`cable_dict_deploy`) | 以 WAL 乐观锁与半开区间校验发布/回滚词典并传播失效 | `POST /api/v1/cable/dict/deploy` | `src/cable_gauge_query/cable_dict_deploy/contracts.py` `src/cable_gauge_query/cable_dict_deploy/edition_ledger.py` `src/cable_gauge_query/cable_dict_deploy/service.py` | `tests/test_cable_dict_deploy.py` |
| 追踪审计日志 (`cable_trace_journal`) | 写入防篡改哈希链记录并核验上下游缓存指纹一致性 | `POST /api/v1/cable/journal/verify` | `src/cable_gauge_query/cable_trace_journal/contracts.py` `src/cable_gauge_query/cable_trace_journal/journal_writer.py` `src/cable_gauge_query/cable_trace_journal/service.py` | `tests/test_cable_trace_journal.py` |
| 采购回执与候选识别分诊 (`procurement_receipt`, M8) | 受理采购询单、判定路由（高压铜芯阻燃走原改写入口）、候选识别/拦截二分分诊、低压/铝芯硬拦截、无卤/铠装证明撤回生效拦截、证据指纹幂等回执 | `POST /api/v1/procurement/inquiries`、`GET /api/v1/procurement/receipts/{id}`、`POST/GET /api/v1/procurement/cert-withdrawals`；CLI `procure`/`receipt`/`cert-withdrawal`/`procurement-demo` | `src/cable_gauge_query/procurement_receipt/contracts.py` `src/cable_gauge_query/procurement_receipt/triage.py` `src/cable_gauge_query/procurement_receipt/store.py` `src/cable_gauge_query/procurement_receipt/service.py` | `tests/test_procurement_receipt.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 同义图与依赖环路检测 | 同义替换词典引入环路规则（如 `WDZA -> LSZH-A -> ZA-LSZH -> WDZA`）；直觉处理易导致：递归展开改写树死循环或栈溢出 | 展开前先做三色 DFS 环检测，返回 `CycleDetectedError` 与完整 `cycle_path` | `src/cable_gauge_query/cable_syngraph/synonym_dag.py:37` | `tests/test_cable_syngraph.py::TestCableSyngraph::test_cycle_detection_returns_explicit_cycle_path` |
| 版本生效时间窗重叠控制 | 新旧阻燃词典生效时间窗口发生重叠；直觉处理易导致：两版同时生效，检索结果取决于查询顺序 | 按半开区间 `[effective_from, effective_to)` 判交并拒绝重叠提交，相邻边界放行 | `src/cable_gauge_query/cable_dict_deploy/edition_ledger.py:38` | `tests/test_cable_dict_deploy.py::TestCableDictDeploy::test_half_open_window_overlap_rejected_while_adjacent_allowed` |
| 并发更新乐观锁冲突拦截 | 并发管理端提交词典换版覆盖较新版本；直觉处理易导致：后提交无条件覆盖已发布的词典规则 | WAL `BEGIN IMMEDIATE` 校验 `expected_version`，陈旧提交抛出 `StaleVersionError` | `src/cable_gauge_query/cable_dict_deploy/edition_ledger.py:148` | `tests/test_cable_dict_deploy.py::TestCableDictDeploy::test_optimistic_lock_rejects_stale_expected_version` |
| 极端得分数值溢出稳定性 | 候选打分 Logits 达到 ±500 极端量级；直觉处理易导致：直接 `math.exp(x)` 触发 `OverflowError` 或 `0/0` NaN | 单趟在线 max-shifted LogSumExp/Softmax，相对 50 位 Decimal 基线误差 `<1e-6` | `src/cable_gauge_query/ampacity_match_scorer/ampacity_calibrator.py:17` | `tests/test_ampacity_match_scorer.py::TestAmpacityMatchScorer::test_extreme_logits_online_softmax_matches_decimal_oracle` |
| 置信度校准与分布外拒识 | 未校准原始高 Logit 候选误放行分布外噪声查询；直觉处理易导致：直接把原始 Sigmoid/Softmax 当置信度，OOD 仍得 0.99 | 温度缩放校准降低 ECE，结合自由能与特征距离显式标记 `OOD_REJECTED` | `src/cable_gauge_query/sheath_block_gate/jacket_guard.py:161` | `tests/test_sheath_block_gate.py::TestSheathBlockGate::test_ood_query_triggers_explicit_rejection` |
| 多字节混排与偏移映射保真 | 全角数字、上标 `mm²`、组合音标与 Emoji 混排导致偏移错位；直觉处理易导致：先做 NFKC 归一再正则匹配，切片回到原文偏移漂移 | 逐簇建立 NFKC 到原始字符串的 `[start, end)` 映射表，确保逐字回切吻合 | `src/cable_gauge_query/awg_gauge_lexer/gauge_scanner.py:49` | `tests/test_awg_gauge_lexer.py::TestAwgGaugeLexer::test_nfkc_fullwidth_combining_emoji_offsets` |
| 束搜索预算与合法序列约束 | 重复修饰词与对抗发射得分诱导非法 BIO 标签跳转；直觉处理易导致：贪心逐词取 argmax 产生 `O -> I-FLAME` 或跨实体 `I-` 跳转 | Viterbi 解码器施加合法 BIO 转移掩码，并对邻接重复词缀降权抑制 | `src/cable_gauge_query/flame_grade_norm/flame_mapper.py:182` | `tests/test_flame_grade_norm.py::TestFlameGradeNorm::test_viterbi_blocks_illegal_bio_transitions` |
| 版本与参数变更缓存自动失效 | 词典换版或改写超参变更后下游仍复用陈旧缓存特征；直觉处理易导致：仅按查询串做缓存键，换版后返回旧改写树与旧拦截结果 | 换版同步清理 M3/M4/M5 缓存并生成四元组指纹，发现漂移抛出 `CacheStaleError` | `src/cable_gauge_query/cable_trace_journal/journal_writer.py:23` | `tests/test_cable_trace_journal.py::TestCableTraceJournal::test_cache_fingerprint_invalidates_on_config_or_edition_change` |

## 4. 核心不变式与一致性约束

- 数值精度不变量：`stable_logsumexp_and_probs` 在 `[-500, +500]` 极端 Logits 下相对 50 位十进制 `decimal.Decimal` 参考基线的概率与 LogSumExp 最大绝对误差均 `< 1e-6`。
- 尺度与安全不变量：BM25 原始分放大常数倍（如 ×500）不改变 RRF 融合排序；任何阻燃等级、耐火时长、低烟无卤或铠装属性下降均触发 `DowngradeBlockSlip` 硬拦截。
- 审计与缓存不变量：SQLite WAL 账本换版后 `(edition_id, config_hash)` 原子传播至下游三模块，且 `cable_trace_journal` 哈希链全链核验零断裂、零陈旧指纹混用。

## 5. 运行边界与非目标范围

- 当前版本聚焦纯 CPU Python 3.11 标准库离线运行与结构化 CLI/HTTP API 交付，不包含前端页面渲染或外部向量数据库分布式检索。

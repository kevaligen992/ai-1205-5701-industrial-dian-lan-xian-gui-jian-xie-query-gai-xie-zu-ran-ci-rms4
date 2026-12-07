# SPEC · 工业电缆线规简写查询改写与阻燃词典换版规格契约

## 1. 模块输入输出数据结构契约

| 模块 | 输入契约 | 输出契约 | 核心约束 |
|---|---|---|---|
| M1 `awg_gauge_lexer` | `raw_query: str`（含全半角、上标 `mm²`、组合音标、Emoji） | `LexedCableQuery`（`normalized_query`, `tokens: tuple[GaugeToken]`, `cores: tuple[CoreSpec]`, `total_copper_area_mm2: float`, `conductor_material: str`） | 每个 `GaugeToken.span` 为原文半开区间 `[start, end)`，满足 `raw_query[start:end] == token.surface` |
| M2 `flame_grade_norm` | `LexedCableQuery` | `FlameGradeSpec`（`canonical_prefix`, `canonical_family`, `canonical_model`, `flame_tier in 0..4`, `fire_survival_min in {0,90,180}`, `halogen_free: bool`, `armored: bool`, `bio_sequence`） | 序列标注严格遵循 BIO 合法转移掩码，`illegal_transitions_blocked` 记录被拦截的贪心非法跳转数 |
| M3 `cable_syngraph` | `LexedCableQuery`, `FlameGradeSpec`, `rules: Sequence[SynonymRule]` | `RewriteTree`（`root_signature`, `edition_id`, `config_hash`, `cache_key`, `branches: tuple[RewriteBranch]`, `topological_order`） | 展开前执行三色 DFS 环检测；若存在环则抛出 `CycleDetectedError` 并返回完整环路径 |
| M4 `sheath_block_gate` | `FlameGradeSpec`, `candidates: Sequence[CandidateSafetyProfile]`, `total_area_mm2`, `has_known_gauge` | `GateEvaluationResult`（`gate_status`, `ood_rejected`, `ood_energy`, `feature_distance`, `approved_candidates`, `calibrated_scores`, `block_slips: tuple[DowngradeBlockSlip]`） | 任何阻燃/耐火/无卤/铠装降级必产出 `DowngradeBlockSlip`；OOD 样本或校准置信度低于阈值显式拒识 |
| M5 `ampacity_match_scorer` | `query_cores`, `required_ampacity_a`, `RewriteTree`, `GateEvaluationResult`, `candidates: Sequence[SkuCandidate]` | `AmpacityScoreResult`（`logsumexp`, `ranked_matches: tuple[ScoredSkuMatch]`） | `stable_logsumexp_and_probs` 对任意有限 Logits（含 `[-500, +500]`）无 `NaN/Inf` |
| M6 `cable_dict_deploy` | `edition_id`, `expected_version: int`, `effective_from`, `effective_to`, `rules` | `DeployTransitionReceipt`（`action`, `edition`, `propagated_modules`, `journal_trace_id`） | WAL `BEGIN IMMEDIATE` 校验 `expected_version`，并检查半开区间 `[effective_from, effective_to)` 冲突 |
| M7 `cable_trace_journal` | `trace_id`, `event_type`, `edition_id`, `config_hash`, `upstream_digest`, `summary` | `TraceRecord` / `LineageVerificationReport` | `entry_hash = SHA256(seq_no \| trace_id \| event_type \| cache_fingerprint \| prev_entry_hash \| summary_json)` |
| M8 `procurement_receipt` | `ProcurementInquiry`（`inquiry_id`, `raw_query`, `required_ampacity_a`, `as_of`, `voltage_class?`, `conductor?`, `candidates`, `withdrawals`） | `ProcurementReceipt`（`receipt_id`, `evidence_digest`, `idempotency_key`, `route`, `status`, `selected_sku_id`, `classification`, `routing`, `triage`, `selection_result`, `interceptions`, `rewrite_result`, `reused`） | 高压铜芯阻燃路由 `HV_CU_FLAME_REWRITE` 且必须调用 `pipeline.rewrite_and_rank(pool=recognition_skus)`；低压（`Umax ≤ high_voltage_min_kv=1.0kV`）/铝芯候选 `role=interception_only` 并产出原因码；识别池总数 ≤ `recognition_quota=8`、近错代 ≤ `max_near_wrong_recognition=3`；撤回按 `[effective_from,effective_to)` 在 `as_of` 生效；幂等键命中返回原回执且 `receipt_issuances` 不新增 |

## 2. 核心数学公式与数值容限

1. **ASTM B258 AWG 截面积换算**：
   $$A_{\text{mm}^2}(n) = 0.012668 \times 92^{\frac{36 - n}{19.5}}$$
   其中 $1/0 \dots 4/0$ 对应 $n = 0, -1, -2, -3$。相对 IEC 60228 标准截面偏差 $\le 12\%$ 时吸附至最近标准截面。
2. **长度归一化束搜索得分（M3）**：
   $$\text{Score}_{\text{norm}}(\text{path}) = \frac{\sum_{e \in \text{path}} \log w_e}{L^\alpha}, \quad \alpha = 0.65$$
   并施加 2-gram 重复阻断。
3. **温度缩放概率校准与自由能 OOD 判定（M4）**：
   $$p_{\text{cal}}(z) = \sigma(z / T), \quad E(x) = -T \cdot \text{LogSumExp}\!\left(\frac{z_1}{T}, \dots, \frac{z_k}{T}\right)$$
   其中温度 $T > 0$ 通过最小化验证集 NLL 拟合，要求校准后 Expected Calibration Error（10 等宽分箱 ECE）低于未校准基线。
4. **在线 Max-Shifted Softmax 与参考基线容限（M5）**：
   $$\text{LSE}(z) = m + \ln \sum_i e^{z_i - m}, \quad p_i = e^{z_i - \text{LSE}(z)}$$
   相对 50 位十进制精度 `decimal.Decimal` Oracle，在 `[-500, +500]` 极端区间要求：
   - 绝对概率误差 $\max_i |p_i - p_i^{\text{oracle}}| < 10^{-6}$
   - LogSumExp 误差 $|\text{LSE} - \text{LSE}^{\text{oracle}}| < 10^{-6}$
5. **多路尺度不变融合（M5）**：
   $$\text{RRF}(d) = \frac{1}{k + r_{\text{BM25}}(d)} + \frac{1}{k + r_{\text{cal}}(d)}, \quad k = 60$$

## 3. 退化样本原因码与错误码表

| 错误码 / 原因码 | HTTP 状态 | 触发模块 | 含义 |
|---|---|---|---|
| `LEXER_INVALID_INPUT` | 422 | M1 | 空查询或超出有效范围的 AWG/截面积 |
| `SYNGRAPH_CYCLE_DETECTED` | 422 | M3 / M6 | 同义替换规则图存在有向环，附带 `cycle_path` |
| `OOD_REJECTED` | 200 (门控拒识) | M4 | 自由能或特征空间距离越界，或缺少有效线规语法 |
| `LOW_FLAME_DOWNGRADE_BLOCKED` | 200 (签发拦截单) | M4 | 候选阻燃等级、耐火时长、无卤或铠装属性低于请求 |
| `CALIBRATION_INPUT_INVALID` | 422 | M4 / M5 | 非有限 Logits 或空/不等长校准样本 |
| `EDITION_WINDOW_OVERLAP` | 409 | M6 | 半开区间 `[effective_from, effective_to)` 与现行有效版本重叠 |
| `OPTIMISTIC_LOCK_CONFLICT` | 409 | M6 | 提交的 `expected_version` 与 WAL 账本当前版本不一致 |
| `CACHE_SIGNATURE_STALE` | 412 | M3 / M7 | 下游缓存指纹 `(code_version, edition_id, config_hash, upstream_digest)` 与当前生效配置不符 |
| `LOW_VOLTAGE_CABLE_EXCLUDED` | 200 (回执拦截记录) | M8 | 候选额定电压 `Umax ≤ 1kV`（如 `0.6/1kV`、`450/750V`），低压线不得进入高压铜芯询单选型 |
| `ALUMINUM_CONDUCTOR_EXCLUDED` | 200 (回执拦截记录) | M8 | 候选导体 `conductor=Al`（如 `YJLV`），铝芯线不得入选 |
| `CERT_WITHDRAWN_HALOGEN_FREE` / `CERT_WITHDRAWN_ARMOR` | 200 (回执拦截记录) | M8 | 无卤/铠装证明撤回记录在 `as_of` 已生效，原型号不得凭旧证明入选，记录回指 `withdrawal_id` |
| `NEAR_WRONG_SUBSTITUTE_INTERCEPTION_ONLY` | 200 (回执拦截记录) | M8 | 近似错代超出识别名额或为合规但未获席位候选，仅留作拦截依据、不进入 M4/M5 识别 |
| `LOW_VOLTAGE_INQUIRY_NOT_HIGH_VOLTAGE_ENTRY` / `ALUMINUM_INQUIRY_OUT_OF_HIGH_VOLTAGE_COPPER_ENTRY` | 200 (回执 `INTERCEPTED`) | M8 | 询单本身分类为低压/铝芯，不进入高压铜芯改写选型入口 |
| `PROCUREMENT_RECEIPT_NOT_FOUND` | 404 | M8 | 按 `receipt_id` / `inquiry_id` 查无回执 |
| `PROCUREMENT_INQUIRY_INVALID` | 422 | M8 | 询单为空或候选/撤回载荷结构非法 |

### 3.1 M8 回执幂等与分诊不变式

1. **原入口不变式**：`route ∈ {HV_CU_FLAME_REWRITE, HV_CU_REWRITE}` 的回执必含 `routing.original_entry_invoked=true`、`selection_result.recognized_entry` 指向 `CableQueryPipeline.rewrite_and_rank`，且 `selection_result.rewrite_trace_id` 存在于 M7 哈希链；传给原入口的 `pool` 恰为 `triage.recognition_candidate_ids` 对应的 `SkuCandidate` 有序列表。
2. **硬排除不变式**：任何 `voltage_class=LV` 或 `conductor_class=Al` 的候选其 `TriageDecision.role` 必为 `interception_only`、`participate_in_recognition=false`，且不出现在 `selection_result.ranked_matches` 中；回执 `interceptions` 必含对应原因码与中文说明。
3. **分诊配额不变式**：`len(recognition_candidate_ids) ≤ recognition_quota`；其中 `near_wrong_substitute=true` 的识别候选数 `≤ max_near_wrong_recognition`；全量候选均有一条 `TriageDecision`；未入识别池的候选必在 `interceptions` 或决策中留有依据。
4. **证明撤回不变式**：`as_of` 落在撤回窗口 `[effective_from, effective_to)` 内且询单要求该属性时，目标 SKU 必为 `interception_only` 且不得出现在 `ranked_matches`；窗口未生效时不拦截。
5. **幂等签发不变式**：同一 `idempotency_key`（默认 `inquiry_id:evidence_digest`，无 `inquiry_id` 时为 `AUTO:evidence_digest`）重复提交返回同一 `receipt_id`，第二次响应 `reused=true`；`receipt_issuances` 中该询单仅一行，M7 中 `RECEIPT_ISSUED` 与 `QUERY_REWRITE` 事件均不重复追加；证据（询单文本/安规电流/候选全量属性/撤回台账/词典版本/分诊配置）任一变化即产生新 `receipt_id` 与新签发记录，原回执仍可按 id 回查。

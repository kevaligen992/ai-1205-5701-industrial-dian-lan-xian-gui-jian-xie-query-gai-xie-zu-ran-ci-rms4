> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# cable_gauge_query

工业电缆线规简写查询改写与阻燃词典换版引擎（纯 Python 3.11 标准库，CLI + HTTP API）。

## 核心能力

- **AWG / 截面积混写词法与字符偏移对齐 (`awg_gauge_lexer`)**：将 `3xAWG2/0+2xAWG2`、`３×１６＋１×１０mm²` 等全半角混写、上标、组合音标与 Emoji 查询按 ASTM B258 公式换算并贴靠至 IEC 60228 标准截面，同时保留每个 Token 回指原字符串的精确 `[start, end)` 字符区间。
- **阻燃/耐火/低烟无卤/铠装维特比序列规整 (`flame_grade_norm`)**：将 `WDZA`、`NH`、`ZA/ZB/ZC/ZD`、`LSZH`、`BTTZ` 等词缀映射至四维安全格（阻燃等级、耐火时长、无卤属性、铠装编码），通过带合法转移掩码的 Viterbi BIO 解码阻止非法标签跳转。
- **无环同义替换 DAG 与长度归一化束搜索 (`cable_syngraph`)**：先执行三色 DFS 环检测与拓扑排序，再以长度归一化得分 $\log P / L^\alpha$ 与 n-gram 重复阻断展开规范化导体截面绝缘改写树。
- **低阻燃错代拦截与校准 OOD 拒识门 (`sheath_block_gate`)**：基于温度缩放校准降低 ECE、结合自由能与特征距离拒识分布外查询，并对阻燃等级/耐火时长/低烟无卤/铠装降级代用签发 `DowngradeBlockSlip` 拦截单。
- **载流量匹配校准与在线 Softmax 排序 (`ampacity_match_scorer`)**：对批准候选执行热载流量比值校准、尺度不变 RRF 多路融合与在线 max-shifted LogSumExp/Softmax 排序（相对 50 位 Decimal 参考基线误差 $<10^{-6}$）。
- **WAL 乐观锁词典换版与跨模块缓存传播 (`cable_dict_deploy` & `cable_trace_journal`)**：以 SQLite WAL `BEGIN IMMEDIATE` 与半开区间 `[effective_from, effective_to)` 校验发布/回滚词典版本，自动清理下游改写/校准/评分缓存并写入哈希链式审计日志。
- **采购询单回执与候选识别分诊 (`procurement_receipt`，M8)**：高压铜芯阻燃询单统一走**原采购改写入口** `CableQueryPipeline.rewrite_and_rank`（CLI `rewrite` / `POST /api/v1/cable/query/rewrite`），回执持久化并可按 `receipt_id` / `inquiry_id` 回查选型结果；低压额定电压线缆与铝芯候选硬拦截并在回执给出中文原因码；系统对全量候选做识别分诊——合规大截面品优先保留识别席位，近似错代按上限（默认 3）进入 M4/M5 识别、超额错代只留作拦截依据；晚到的无卤/铠装证明撤回记录按半开窗口生效后，原型号不得凭旧证明入选；同一询单证据指纹不变的超时重试沿用原回执，不新增签发记录（`receipt_issuances` 仅一行）。

## 目录结构

- `src/cable_gauge_query/core/cable_store.py`：SQLite WAL 存储原语、原子 JSON 快照、配置哈希与领域异常体系
- `src/cable_gauge_query/awg_gauge_lexer/`：M1 线规词法器与字符偏移对齐
- `src/cable_gauge_query/flame_grade_norm/`：M2 阻燃耐火规整与 Viterbi BIO 解码
- `src/cable_gauge_query/cable_syngraph/`：M3 电缆同义替换 DAG 与改写树
- `src/cable_gauge_query/sheath_block_gate/`：M4 低阻燃错代拦截单与校准 OOD 门控
- `src/cable_gauge_query/ampacity_match_scorer/`：M5 载流量校准与稳定 Softmax 排序
- `src/cable_gauge_query/cable_dict_deploy/`：M6 词典换版账本、半开窗口与乐观锁
- `src/cable_gauge_query/cable_trace_journal/`：M7 哈希链审计日志与缓存指纹核验
- `src/cable_gauge_query/procurement_receipt/`：M8 采购询单回执、候选识别分诊、证明撤回与幂等签发（`procurement/`、`procurement_intake/` 为别名包）
- `src/cable_gauge_query/pipeline.py`、`cli.py`、`server.py`：端到端编排、CLI 子命令与标准库 HTTP API

## 快速运行

```bash
# 运行全部单元测试（支持只读工作目录，默认写入临时运行目录）
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 运行采购查询示例与脏数据退化演示
PYTHONPATH=src python3 -m cable_gauge_query.cli demo
PYTHONPATH=src python3 -m cable_gauge_query.cli degraded

# 改写单条查询
PYTHONPATH=src python3 -m cable_gauge_query.cli rewrite --query "3xAWG2/0+2xAWG2 NH YJV22 铠装" --ampacity 210

# 启动 HTTP API（默认监听 8000，Docker Compose 映射 18601:8000）
PYTHONPATH=src python3 -m cable_gauge_query.server --host 0.0.0.0 --port 8000
```

## 采购询单回执（M8）

五条采购治理规则的落地入口：

| 业务规则 | 系统行为 | 回执/存储证据 |
|---|---|---|
| 高压铜芯阻燃询单走原采购改写入口，回执可查选型结果 | 分诊后的识别池作为 `pool=` 传入 `pipeline.rewrite_and_rank`（M1..M7 全链路） | `receipt.selection_result`（`selected_sku_id`、`ranked_matches`、`rewrite_trace_id`、完整 `rewrite_result`） |
| 低压线、铝芯线不能入选，回执说清拦截原因 | 候选额定电压 `Umax ≤ 1kV` 判低压；`conductor=Al` 判铝芯；硬拦截且不进识别池 | `interceptions[].reason_code`：`LOW_VOLTAGE_CABLE_EXCLUDED` / `ALUMINUM_CONDUCTOR_EXCLUDED`，附中文 `reason` |
| 近似错代挤满名额时大截面合规品不能丢；错代过多会掩盖异常询单 | 全量候选按几何贴合+安全兼容分诊：合规品优先占识别席位（含大截面保底），近错代最多 `max_near_wrong_recognition=3` 进识别，其余 `role=interception_only` | `triage.decisions[]`（`role`/`participate_in_recognition`/`decision`）、`triage.recognition_candidate_ids`、超额错代的 `NEAR_WRONG_SUBSTITUTE_INTERCEPTION_ONLY` 拦截记录 |
| 晚到的无卤/铠装证明撤回生效后不能凭旧证明入选 | `cert_withdrawals` 按半开窗口 `[effective_from, effective_to)` 在 `as_of` 判定；命中即把原型号判为证明撤回拦截 | `CERT_WITHDRAWN_HALOGEN_FREE` / `CERT_WITHDRAWN_ARMOR`，`details.withdrawal_ids` 回指撤回记录 |
| 同一询单超时重试、证据不变则沿用原回执、不新增签发记录 | 幂等键 `inquiry_id + SHA256(询单+候选+撤回+词典版本+分诊配置)`；命中即返回原回执（`reused=true`，仅 `reuse_count+1`），不调用改写、不写 `RECEIPT_ISSUED` | `procurement_receipts` 唯一键、`receipt_issuances` 每回执一行；`issuance_count(inquiry_id)` |

```bash
# 场景演示（高压合规品入选 / 低压铝芯拦截 / 错代洪水分诊 / 证明撤回 / 重试幂等）
PYTHONPATH=src python3 -m cable_gauge_query.cli procurement-demo

# 提交一条高压铜芯阻燃询单（候选与撤回记录可用文件传入）
PYTHONPATH=src python3 -m cable_gauge_query.cli procure \
  --query "高压铜芯阻燃A级 低烟无卤 WDZA-YJV 8.7/15kV 3x240+1x120" \
  --inquiry-id PINQ-HV-001 --ampacity 420 --as-of 2026-12-07T08:00:00Z \
  --candidates-file sample_data/procurement_hv_catalog.json \
  --withdrawals-file sample_data/cert_withdrawals.json

# 按询单/回执号回查回执
PYTHONPATH=src python3 -m cable_gauge_query.cli receipt --inquiry-id PINQ-HV-001
```

HTTP 接口：`POST /api/v1/procurement/inquiries`（body 同 CLI 参数，`candidates`/`withdrawals` 为 JSON 数组）、`GET /api/v1/procurement/receipts/{receipt_id}`、`GET /api/v1/procurement/inquiries/{inquiry_id}/receipt`、`POST|GET /api/v1/procurement/cert-withdrawals`。Python 入口：

```python
from cable_gauge_query.pipeline import CableQueryPipeline
pipe = CableQueryPipeline(state_dir="/tmp/state")
receipt = pipe.procurement.submit({
    "inquiry_id": "PINQ-001",
    "raw_query": "高压铜芯阻燃 WDZA-YJV 8.7/15kV 3x240+1x120",
    "required_ampacity_a": 420.0,
    "as_of": "2026-12-07T08:00:00Z",
    "candidates": [...],          # SkuCandidate 或同构 dict
    "withdrawals": [...],        # CertWithdrawal 或同构 dict
})
print(receipt.selected_sku_id, [i.reason_code for i in receipt.interceptions])
```

分诊阈值可在 `configs/cable_gauge_defaults.json` 的 `procurement` 段调整（识别名额、错代上限、近邻容差、高压门槛等）。

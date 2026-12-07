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

## 目录结构

- `src/cable_gauge_query/core/cable_store.py`：SQLite WAL 存储原语、原子 JSON 快照、配置哈希与领域异常体系
- `src/cable_gauge_query/awg_gauge_lexer/`：M1 线规词法器与字符偏移对齐
- `src/cable_gauge_query/flame_grade_norm/`：M2 阻燃耐火规整与 Viterbi BIO 解码
- `src/cable_gauge_query/cable_syngraph/`：M3 电缆同义替换 DAG 与改写树
- `src/cable_gauge_query/sheath_block_gate/`：M4 低阻燃错代拦截单与校准 OOD 门控
- `src/cable_gauge_query/ampacity_match_scorer/`：M5 载流量校准与稳定 Softmax 排序
- `src/cable_gauge_query/cable_dict_deploy/`：M6 词典换版账本、半开窗口与乐观锁
- `src/cable_gauge_query/cable_trace_journal/`：M7 哈希链审计日志与缓存指纹核验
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

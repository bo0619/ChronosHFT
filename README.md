# ChronosHFT

加密货币永续合约做市框架（Python）。系统以事件驱动运行时为核心，支持基于真实公开行情的本地纸面撮合验证，以及受离线签名治理门禁与独立风控子进程约束的实盘执行架构。

---

## 系统架构

```mermaid
flowchart LR
    GW["gateway/ 交易所接入（实盘网关 & 纸面撮合）"] --> DATA["data/ 本地订单簿、合约参考数据与行情录制"]
    DATA --> EV["event/ 多通道事件总线（market / execution / cold）"]
    EV --> ALPHA["alpha/ 公允价、微观结构因子与 markout 评估"]
    ALPHA --> STRAT["strategy/ 做市模型与自适应报价引擎"]
    STRAT --> OMS["oms/ 订单管理、下单闸门、对账与审计日志"]
    OMS --> GW
    OMS <--> RISK["risk/ 进程内风控 & Kill Switch"]
    RISK <--> SIDECAR["risk/ 独立风控子进程 Sidecar & 交易所 DMS"]
    INFRA["infrastructure/ 编排、配置校验、单调时钟与生命周期管理"] -.-> EV
    INFRA -.-> OMS
    INFRA -.-> RISK
    GOV["governance/ 发布清单、依赖图约束与校准门禁"] -.-> INFRA
    OMS --> UI["ui/ & web/ 本地观测看板（交易视图 / 工程视图）"]
    RISK --> UI
```

---

## 模块划分与职责边界

| 目录 | 核心职责 |
| --- | --- |
| `gateway/` | 交易所接入抽象与实现（`binance/` 实盘网关及纸面撮合） |
| `data/` | 合约静态参考数据、本地增量订单簿维护、行情与实盘证据录制 |
| `event/` | 统一事件类型定义与分车道异步事件引擎（`market` / `execution` / `cold`） |
| `alpha/` | 公允价估计、微价格与队列失衡因子、强度标定、成交后走势（markout）统计 |
| `strategy/` | 连续做市模型（GLFT 及其多资产/自适应扩展）、模型就绪检查与单主策略运行时 |
| `oms/` | 订单状态机、幂等提交事务、下单闸门、交易所对账、权威审计日志与纸面账本投影 |
| `risk/` | 账户/市场/资金费率风控、Kill Switch、交易所死人开关（DMS）以及带独立凭证的 Sidecar 风控子进程 |
| `governance/` | AST 依赖图边界校验、确定性发布清单摘要、策略与部署指纹、离线签名批准与校准产物验证 |
| `infrastructure/` | 应用启动编排、片段化配置加载与 Schema 校验、软件单调时钟同步、单写者锁与优雅停机协调 |
| `ui/`、`web/` | 本地只读观测后端快照服务与单页前端看板（拆分交易诊断与工程诊断视图） |
| `config/`、`deploy/` | 分模块配置片段、系统服务模板与隔离的实盘部署模板 |
| `scripts/` | 环境引导、系统服务安装、标的研究、离线回放、标定与实盘就绪度检查工具 |

---

## 核心架构设计原则

1. **纸面与实盘严格隔离**
   - 纸面配置、状态存储、撮合网关与实盘部署清单彻底隔离；纸面模式只消费公开行情并在本地模拟撮合，不触碰任何私有交易接口。
   - 实盘启动强制经过离线配置门禁、零持仓/零挂单真值校验与实盘身份绑定检查，防止测试状态或旧状态跨环境复用。

2. **数学模型与执行层解耦**
   - `strategy/quote_math.py` 只保留连续空间中的纯报价数学推导，不耦合盘口 tick 规整、OMS 状态或网关细节。
   - 采用单主策略注册策略（`single_primary`），同一时刻只有一个做市模型拥有下单与库存归属权，避免并发挂单冲突与风控口径撕裂。

3. **Fail-Closed 纵深风控**
   - **时间域统一**：以单一高精度单调时钟对齐交易所时间戳，在时钟未就绪、漂移或不确定度超限时阻断新开仓风险，仅保留撤单与减仓通道。
   - **全链路有界**：事件总线、订单簿深度、日志队列、后台录制与看板连接均采用有界容量与背压保护，异常时优先冻结新风险。
   - **双层独立监管**：主进程内风控与独立 Sidecar 子进程互相校验；Sidecar 持有独立密钥并在主进程失联或越界时自主撤单、触发交易所 DMS 并核验空仓证明。

4. **确定性持久化与离线治理**
   - OMS 审计日志作为状态重建与合规验证的权威事实源；纸面分析数据库与看板指标均由其派生投影。
   - 实盘策略晋级受发布清单哈希、配置摘要、离线签名许可与结构依赖约束共同保护；生产代码保持单向无环依赖，禁止反向跨层调用。

5. **目标部署画像（AWS `c7i.large`，2 vCPU / 4 GiB）**
   - 主交易进程绑定 `Core 0`，隔离的 `DataRecorder`（`nice 10`，`flush_threshold=2000`）与独立风控 Sidecar 共享 `Core 1`；`main.py` / `launcher.py` / 子进程均强制单线程 BLAS/OpenMP 与 `MALLOC_ARENA_MAX=2`，避免非 `systemd` 启动时抢核。
   - 看板默认禁用浏览器自动拉起并将快照发布节流至 1 Hz，`OMSBackgroundTaskExecutor` 采用条件变量等待（零空闲轮询，默认 4 worker），管理心跳写盘降频至 1.25s。

---

## 文档索引

具体配置规范、参数推导、运维资源边界与操作手册均维护在独立文档中：

- 配置清单、资金缩放与运行时组件边界：[docs/configuration.md](docs/configuration.md)、[config/README.md](config/README.md)
- 软件时钟系统与做市模型数学推导：[docs/strategy-models.md](docs/strategy-models.md)
- 纸面交易边界与数据库结构：[docs/paper-trading.md](docs/paper-trading.md)
- 系统服务部署、资源约束与开发工具链：[docs/operations.md](docs/operations.md)
- 实盘门禁与校准操作手册：[docs/live-deployment.md](docs/live-deployment.md)、[docs/live-rpi-framework-validation-runbook.md](docs/live-rpi-framework-validation-runbook.md)
- 独立风控子进程通信协议：[docs/sidecar-ipc-protocol.md](docs/sidecar-ipc-protocol.md)
- 治理规范与发布清单说明：[governance/README.md](governance/README.md)

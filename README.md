# 海洋科考航次管理系统

首席科学家、调查队员和船长共同规划航次站位，记录海洋观测数据，签认样品移交后按标准流程归档。

这是一个前后端分离的管理平台：前端 Vue 3 + Vite + TypeScript，后端 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 航次计划 | `cruise_plan` | 航次计划书 | 航次编号、调查海域、起止日期 |
| 站位布设 | `station_deploy` | 站位记录 | 站位编号、经纬度坐标、水深数据 |
| 设备清单 | `equipment_manifest` | 设备记录 | 设备名称、设备类型、出厂编号 |
| 采样记录 | `sampling_record` | 采样单 | 采样站位、采样深度、样品类型 |
| 水文测量 | `hydro_measure` | 水文剖面 | 测量站位、温度剖面、盐度剖面 |
| 生物拖网 | `bio_trawl` | 拖网记录 | 拖网站位、网具型号、拖网深度 |
| 沉积物采样 | `sediment_sample` | 沉积物样品 | 采样站位、采样深度、柱状长度 |
| 数据质控 | `data_qc` | 质控记录 | 数据来源、质控标准、异常值个数 |
| 队员排班 | `crew_schedule` | 排班表 | 队员姓名、岗位职责、作业时段 |
| 气象观测 | `weather_obs` | 气象记录 | 观测时间、风速风向、浪高数据 |
| 样品登记 | `sample_registry` | 样品登记簿 | 样品编号、样品类型、采集站位 |
| 分析申请 | `analysis_request` | 分析申请单 | 申请样品、分析项目、分析方法 |
| 航次日志 | `cruise_log` | 航海日志 | 记录日期、船舶位置、作业内容 |
| 仪器校准 | `instrument_calib` | 校准记录 | 仪器名称、校准项目、标准参数 |
| 潜水作业 | `diving_ops` | 潜水记录 | 潜水地点、潜水深度、潜水时长 |
| 数据传输 | `data_transfer` | 传输记录 | 数据内容、数据量、传输方式 |
| 航迹记录 | `track_record` | 航迹点 | 记录时间、经纬度、航速 |
| 成果汇编 | `results_compile` | 汇编报告 | 航次编号、成果类别、主要发现 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 每个模块仍保留独立`backend/app/services/<模块>.py`；纯前端保留
  `frontend/src/domain/<模块>.ts`，用于承载真实业务差异并维持36题位容量。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

## 站位靠近服务（`station_approach`）

船长回查航迹点时，按「站位 × 航次 × 作业时段」检索候选靠近片段，供站位
布设复核凭以确认到站。专有路由前缀 `/api/station-approach`，领域逻辑在
`backend/app/services/station_approach.py`。

| 接口 | 说明 |
| --- | --- |
| `GET /operations/{operation_id}/segments` | 从一次站位作业查候选靠近片段，返回片段、凭据标记和排除计数 |
| `POST /reviews` | 复核请求登记到待复核清单 |
| `POST /reviews/{id}/verify` | 凭靠近记录核验到站，结果回写清单；无有效片段回写「未找到有效航段」 |
| `GET /reviews` | 待复核清单（可按作业过滤） |
| `POST /corrections` | 船长补报同作业时段的校正点批次，回显凭据是否切换 |
| `GET /receipts/{id}/replay` | 按回执回放确认当时冻结的样点清单及原航迹当前状态 |

判定规则：

- 两班经过同一坐标按航次和作业时段区分；前一航次的点（如种子数据中的
  `T100`）一律排除，交接站位取不到前航次的点。
- 废弃航迹点不参与靠近判定；确认前尚未验证的点仍会出现在片段里，但
  `eligible_as_evidence=false`，不能计入已到站。
- 校正点单独成批：未验证前原片段继续作为凭据；批次验证后下一次查询优先
  使用校正片段（`current_credential_segment_id` 随之切换）。
- 到站回执深拷贝确认当时的样点清单，之后的校正/废弃不覆盖其原始时间；
  一份回执只能关联一组「经验证且属于该次作业」的证据，成功确认不可重复。
- 种子数据内置 S12 白班（`OPS-S12-DAY`）/夜班（`OPS-S12-NIGHT`）场景：
  夜班首段 `T120` 可废弃、第二段 `T123/T124` 后补传校正批次，配套测试见
  `backend/tests/test_station_approach.py`。

领域：应用开发
子方向：服务端开发

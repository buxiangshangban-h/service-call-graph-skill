---
name: service-call-graph
description: 生成/更新微服务调用关系图（通用版）。从可配置的入口路由清单（Traefik/Kubernetes Ingress/Gateway API/APISIX）、本地服务仓库（Java Feign/Maven 依赖/各语言显式 URL/配置）以及可选的 Nacos 只读配置中提取证据，产出交互式 HTML 关系图与结构化 call_graph.json；只负责作图，不负责排障。当用户要求“画/更新微服务调用关系图、服务依赖图、服务拓扑图”时使用。
---

# Service Call Graph（通用版）

## When to use

- 用户想画出/更新微服务之间的调用关系图，或从网关入口/服务依赖生成可交互架构图。
- 适用于使用 Traefik / Kubernetes Ingress / Gateway API / APISIX 作为入口，以及 Java/Spring（Feign、Maven API jar）或其他语言显式 HTTP 调用的微服务体系。
- **不做排障、告警分析或因果推断**；只生成并校验图，供人确认和其他 AI 消费。

## Prerequisites

1. Python 3.9+ 与 PyYAML（`pip install pyyaml`）。
2. 一个 `config.yaml`（从 `config.example.yaml` 复制修改）：
   - `routes.include` 指向入口路由 manifest（YAML/JSON）；
   - `repos.root` 或 `repos.list` 指向服务仓库本地目录；
   - 可选：`registry`（Nacos v1 只读配置 API）、`runtime.file`（运行时拓扑 JSON）、别名与环境过滤规则。
3. 只读本地文件 / 可选只读 Nacos API；不访问集群，不修改任何仓库。

## Workflow

1. 若无配置：复制本 skill 目录下的 `config.example.yaml` 到目标项目（或询问用户路径/路由目录/服务仓库目录），按需填写 `title`、`routes.include`、`repos.root`、`filters.ignore_host_regex` 等。
2. 构建并渲染：
   ```bash
   python3 <skill_dir>/scripts/service_graph.py build --config <config.yaml>
   ```
   默认在配置 `output` 目录写出 `call_graph.json` 和 `index.html`。
3. 汇报摘要：服务数 / 调用边数 / 入口路由数 / 分组数、via 分布（服务发现 vs 经网关）、warnings，并给出 `index.html` 路径。
4. 与用户确认图是否正确；**未确认前不要把结果当作其他系统的权威数据**。确认后可将 `call_graph.json` 归档为快照（如 `confirmed/call_graph-YYYYMMDD.json`）供下游 AI 消费。
5. 支持增量/重跑：修改配置或仓库后重复第 2 步即可。

## 判定规则（摘要）

- 入口路由：`IngressRoute` / `Ingress` / `HTTPRoute` / `ApisixRoute` 的 host + path → backend service。
- 服务发现（`via: discovery`）：
  - `@FeignClient(name=...)` 无 `url`，或 `url="${key:}"` 默认空且配置中无有效地址；
  - `pom.xml` 依赖其他服务 `*-api` jar（artifact → service 自动映射，中置信）。
- 经网关（`via: gateway`）：源码/配置/注册中心里的显式 `http(s)` URL，按 `host + 最长路径前缀` 匹配入口路由表得到目标服务。
- 每条边 `evidence[]` 带 `detail` 与 `where`（源码 `文件:行号`、配置 key、artifact），页面「调用证据与位置」可见。

## 输出契约

- `call_graph.json`：`meta` / `nodes` / `edges` / `group_edges`（详见 README.md）
- `index.html`：单文件交互页面（调用链探索 / 分组总览 / 全部服务 / 入口路由）

## 限制（汇报时要说明）

- 静态分析，非运行时流量；动态拼接 URL、MQ、DB/缓存、gRPC/Dubbo、Gradle/package.json 依赖未覆盖；
- Nacos 仅支持 v1 config API，其他注册中心需通过 `runtime.file` 导入或扩展 `scripts/service_graph.py`；
- 网关反查依赖 URL host 与入口路由完全匹配，直连 IP/未匹配 host 不计入边。

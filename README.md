# Service Call Graph

A configurable, read-only skill + CLI that builds a **microservice call relationship graph** from your existing routing/config/repositories and renders an interactive architecture explorer.

No hardcoded company paths or names — point it at your configuration and repositories.

## Features

- **Entry routes → services** from real config formats:
  - Traefik `IngressRoute` (`Host(...)` / `PathPrefix(...)`, supports `(Host(a) || Host(b)) && PathPrefix(p)`)
  - Kubernetes `Ingress` (`networking.k8s.io/v1`, including hostless rules / `defaultBackend`)
  - Gateway API `HTTPRoute`
  - APISIX `ApisixRoute`
  - Template variables (`${VAR}` / `{{ VAR }}`) via config `routes.variables`
- **Service → service call edges** from static evidence:
  - Java/Spring `@FeignClient(name=..., url=...)` (including shorthand `@FeignClient("svc")` and `SERVICE_ID`-style constant resolution)
  - Dubbo `@DubboService` / `@DubboReference` (interface → provider service mapping)
  - Maven `pom.xml` dependencies on another service's `*-api` jar (artifact → service mapping auto-built)
  - Explicit HTTP URLs in Java/TS/JS/Go/Python/Ruby/PHP/C# source and YAML/properties/JSON/env config files; hosts that are service names (e.g. `http://order-service:8080`) resolve as service URL edges
  - Hostless Kubernetes Ingress / `defaultBackend` supported (mapped to `*`)
  - Local Spring-style config placeholder resolution (`${service.xxx}`)
  - Optional **Nacos v1 config API** reader (read-only; anonymous or username/password; resolves `url="${key}"` variables and picks up URLs in prod config)
  - Optional runtime topology import (`runtime.file` JSON edges)
- **Call mechanism classification**: service discovery vs gateway HTTP (longest-prefix match of URL host+path against entry routes), with per-evidence provenance:
  - source `file:line`
  - config key / env
  - Maven artifact
- **Interactive single-file HTML**: chain explorer (upstream → service → downstream + evidence & locations), group overview, all services table, entry routes table, search, light/dark theme. No CDN / no external JS.
- **JSON data contract** (`call_graph.json`) for other tools/AI to consume.

## Quick start

Requirements: Python 3.9+, PyYAML (`pip install pyyaml`).

```bash
cd service-call-graph-skill
python3 skills/service-call-graph/scripts/service_graph.py build --config skills/service-call-graph/examples/demo/config.yaml
# open skills/service-call-graph/examples/demo/out/index.html
```

### Install as a Claude Code plugin

```text
/plugin marketplace add buxiangshangban-h/service-call-graph-skill
/plugin install service-call-graph@service-call-graph-marketplace
```

Or submit/list it via https://claude.ai/directory/manage .

Use your own setup:

1. Copy `config.example.yaml` to `config.yaml` in your project and edit paths / filters / optional registry.
2. Run:
   ```bash
   python3 ~/.claude/skills/service-call-graph/scripts/service_graph.py build -c config.yaml
   ```
   Outputs `out/call_graph.json` and `out/index.html` (relative to config file dir unless `output` is absolute).

## Configuration reference

See [`config.example.yaml`](config.example.yaml) for all keys. Main sections:

| Key | Purpose |
|---|---|
| `title`, `subtitle`, `scope_label`, `group_label`, `discovery_label` | Display labels in HTML |
| `output` | Output directory for `call_graph.json` / `index.html` |
| `routes.include` | Globs of YAML/JSON files containing entry route resources |
| `routes.strip_service_suffixes` | Suffixes stripped from backend service names (e.g. `-svc`) |
| `routes.variables` | Values substituted for `${VAR}` / `{{ VAR }}` in route manifests |
| `repos.root` / `repos.list` | Local service repositories to scan (one subdirectory per service, or explicit list) |
| `services.aliases` | Raw service name → canonical service name |
| `filters.ignore_host_regex` | Regexes of URL hostnames to ignore (e.g. `^(dev|test|pre)[.-]`, `^localhost$`) |
| `filters.ignore_path_regex` | Regexes of relative file paths to ignore when scanning |
| `registry` | Optional read-only Nacos v1 config source (`server`, `group`, `namespaces`, `data_id_patterns`, `auth`) |
| `runtime.file` | Optional JSON file of runtime edges (APM/service mesh) to merge |
| `notes`, `limitations` | Text shown in the rendered page |

## Output contract (`call_graph.json`)

- `nodes[]`: `id`, `name`, `group`, `repo`, `scanned`, `metadata`, `entries[{host,path,env}]`, `in[]`, `out[]`, `in_degree`, `out_degree`, `domains[]`
- `edges[]`: `source`, `target`, `via` (`discovery` | `gateway` | `mixed`), `kinds[]` (`feign` | `dependency` | `gateway-url` | `runtime`), `confidence` (`high` | `medium`), `evidence[{kind,detail,where,origin?,env?}]`
- `group_edges[]`: `source`, `target`, `count`
- `meta`: title, subtitle, counts, groups, via counts, notes, limitations, warnings

## What is analyzed & known limits

- Static analysis + optional config parsing — **not runtime traffic**. Dynamic URL construction, MQ, DB/cache dependencies, gRPC/Dubbo, Gradle/package.json dependency graphs are not covered yet.
- Java is the only language with annotation-level Feign extraction; other languages use HTTP URL literals + config files.
- Nacos adapter only supports v1 OpenAPI config read; other registries can be added in `scripts/service_graph.py` or supplied via `runtime.file`.
- Gateway classification depends on the URL host + path prefix matching an entry route; direct IPs/unmatched hosts are ignored.
- Read-only: never writes to scanned repositories or registry/k8s APIs.

## Extending

Everything lives in `scripts/service_graph.py`:
- `parse_routes()` for new route resource kinds
- `scan_code()` for new language/annotation extractors
- `fetch_registry_configs()` for other registries

## License

MIT

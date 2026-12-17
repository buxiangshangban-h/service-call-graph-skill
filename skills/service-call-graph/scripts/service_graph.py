#!/usr/bin/env python3
"""Generic microservice call graph builder.

Reads configurable route sources (Kubernetes Traefik IngressRoute, Ingress, Gateway API HTTPRoute,
APISIX ApisixRoute), scans local repositories for dependency evidence (Java/Spring @FeignClient,
Maven API jars, explicit HTTP URLs in code/config), optionally reads registry configs (Nacos v1
OpenAPI) to resolve url placeholders / configured URLs, then emits graph JSON and an interactive HTML.

Only stdlib + PyYAML. Read-only: never modifies scanned repositories.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import fnmatch
import glob
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover
    sys.exit("PyYAML is required: pip install pyyaml")

DEFAULTS = {
    "title": "Service Call Graph",
    "subtitle": "",
    "scope_label": "",
    "group_label": "业务域",
    "discovery_label": "服务发现",
    "output": "./out",
    "notes": [],
    "limitations": [],
    "routes": {
        "include": [],
        "variables": {},
        "strip_service_suffixes": ["-svc"],
        "default_path": "/",
        "env_from_path": True,
    },
    "repos": {"root": "", "list": [], "groups": {}, "exclude": ["node_modules", ".git", "vendor", "dist", "build", "target", ".venv", "__pycache__"]},
    "services": {"aliases": {}},
    "filters": {"ignore_host_regex": [], "ignore_path_regex": []},
    "registry": None,
    "runtime": {"file": ""},
}

URL_RE = re.compile(r"https?://[A-Za-z0-9._\-]+(?::\d+)?(?:/[A-Za-z0-9_./{}%$~-]*)?")
ENV_NAMES = ("prod", "production", "pre", "staging", "uat", "test", "dev", "local")


def deep_merge(base, override):
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_yaml_file(path: Path):
    text = path.read_text(encoding="utf-8", errors="ignore")
    try:
        return list(yaml.safe_load_all(text))
    except Exception:
        return []


def flatten(d, prefix=""):
    out = {}
    if isinstance(d, dict):
        for k, v in d.items():
            out.update(flatten(v, f"{prefix}.{k}" if prefix else str(k)))
    elif isinstance(d, list):
        for i, v in enumerate(d):
            out.update(flatten(v, f"{prefix}[{i}]"))
    elif d is not None:
        out[prefix] = str(d)
    return out


def strip_comments_keep_strings(s: str) -> str:
    out = []
    i = 0
    n = len(s)
    state = "code"
    while i < n:
        c = s[i]
        nxt = s[i + 1] if i + 1 < n else ""
        if state == "code":
            if c == '"':
                state = "str"; out.append(c); i += 1
            elif c == "'":
                state = "char"; out.append(c); i += 1
            elif c == "/" and nxt == "/":
                state = "line"; i += 2
            elif c == "/" and nxt == "*":
                state = "block"; i += 2
            else:
                out.append(c); i += 1
        elif state == "str":
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(s[i + 1]); i += 2; continue
            if c == '"':
                state = "code"
            i += 1
        elif state == "char":
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(s[i + 1]); i += 2; continue
            if c == "'":
                state = "code"
            i += 1
        elif state == "line":
            if c == "\n":
                state = "code"; out.append("\n")
            i += 1
        elif state == "block":
            if c == "*" and nxt == "/":
                state = "code"; i += 2
            else:
                if c == "\n":
                    out.append("\n")
                i += 1
    return "".join(out)


def split_top_or(expr: str):
    parts, depth, start, i = [], 0, 0, 0
    n = len(expr)
    while i < n:
        c = expr[i]
        if c == "(":
            depth += 1
        elif c == ")":
            depth = max(0, depth - 1)
        elif c == "|" and i + 1 < n and expr[i + 1] == "|" and depth == 0:
            parts.append(expr[start:i]); start = i + 2; i += 2; continue
        i += 1
    parts.append(expr[start:])
    return parts


def substitute_vars(s: str, variables: dict) -> str:
    if not isinstance(s, str):
        return s
    def repl(m):
        key = m.group(1) or m.group(2)
        val = variables.get(key, m.group(0))
        return str(val)
    s = re.sub(r"\$\{([A-Za-z0-9_.-]+)\}", repl, s)
    s = re.sub(r"\{\{\s*([A-Za-z0-9_.-]+)\s*\}\}", repl, s)
    return s


class ServiceGraphBuilder:
    def __init__(self, config_path: Path):
        self.config_path = config_path.resolve()
        self.base_dir = self.config_path.parent
        raw = yaml.safe_load(self.config_path.read_text(encoding="utf-8")) or {}
        self.cfg = deep_merge(DEFAULTS, raw)
        self.title = self.cfg.get("title") or "Service Call Graph"
        self.group_label = self.cfg.get("group_label") or "业务域"
        self.discovery_label = self.cfg.get("discovery_label") or "服务发现"
        self.scope_label = self.cfg.get("scope_label") or ""
        self.output_dir = self._path(self.cfg.get("output") or "./out")
        self.ignore_host_res = [re.compile(p, re.I) for p in (self.cfg["filters"].get("ignore_host_regex") or [])]
        self.ignore_path_res = [re.compile(p) for p in (self.cfg["filters"].get("ignore_path_regex") or [])]
        self.strip_suffixes = self.cfg["routes"].get("strip_service_suffixes") or []
        self.aliases = self.cfg["services"].get("aliases") or {}
        self.variables = self.cfg["routes"].get("variables") or {}
        self.entries = []          # route entries: host,path,env,service,origin,file
        self.routes = []           # (host, path, service)
        self.services = {}         # canonical name -> node dict
        self.repos = []            # list of repo descriptors: name, path, service, group
        self.repo_by_service = {}
        self.artifact_to_service = {}
        self.edges = {}            # (src, tgt) -> {source, target, evidence:[]}
        self.local_configs = {}    # service -> flattened dict
        self.registry_configs = {} # service -> {env: {key: value}}
        self.warnings = []

    # ---------- helpers ----------
    def _path(self, p) -> Path:
        p = Path(os.path.expanduser(str(p)))
        return p if p.is_absolute() else (self.base_dir / p).resolve()

    def rel(self, path: Path) -> str:
        try:
            return str(path.resolve().relative_to(self.base_dir))
        except Exception:
            return str(path)

    def path_ignored(self, rel_path: str) -> bool:
        return any(r.search(rel_path) for r in self.ignore_path_res)

    def host_ignored(self, url: str) -> bool:
        m = re.match(r"https?://([^/:]+)", url or "")
        host = (m.group(1) if m else url or "").lower()
        if host in ("localhost", "127.0.0.1", "0.0.0.0", "::1"):
            return True
        return any(r.search(host) for r in self.ignore_host_res)

    def norm_service(self, name: str):
        if not name:
            return None
        name = str(name).strip()
        if name.startswith("${") and name.endswith("}"):
            m = re.match(r"^\$\{[^:}]+:([^}]*)\}$", name)
            name = (m.group(1).strip() if m else "")
            if not name:
                return None
        for suf in self.strip_suffixes:
            if suf and name.endswith(suf) and len(name) > len(suf):
                name = name[: -len(suf)]
        if name in self.aliases:
            name = self.aliases[name]
        return name or None

    def ensure_service(self, name: str, group=None):
        name = self.norm_service(name)
        if not name:
            return None
        if name in self.services:
            if group and not self.services[name].get("group_set"):
                self.services[name]["group"] = group
                self.services[name]["group_set"] = True
            return self.services[name]
        svc = {
            "id": "svc:" + name,
            "name": name,
            "label": name,
            "type": "service",
            "group": group or self.cfg["repos"].get("groups", {}).get(name) or self.cfg.get("groups", {}).get(name) or self._default_group(),
            "group_set": bool(group),
            "repo": "",
            "repo_name": "",
            "scanned": False,
            "metadata": {},
            "entries": [],
            "in": [],
            "out": [],
            "domains": [],
        }
        self.services[name] = svc
        return svc

    def _default_group(self):
        return self.cfg.get("default_group") or "default"

    # ---------- routes ----------
    def parse_routes(self):
        patterns = self.cfg["routes"].get("include") or []
        files = []
        for pat in patterns:
            files.extend(sorted(glob.glob(str(self.base_dir / pat), recursive=True)))
        if not files:
            self.warnings.append(f"routes.include matched no files: {patterns}")
        seen = set()
        for fp in files:
            p = Path(fp)
            if not p.is_file() or p.suffix.lower() not in (".yml", ".yaml", ".json"):
                continue
            rel = self.rel(p)
            if rel in seen or self.path_ignored(rel):
                continue
            seen.add(rel)
            env = self._env_from_relpath(rel)
            docs = load_yaml_file(p) if p.suffix.lower() != ".json" else [json.loads(p.read_text(encoding="utf-8", errors="ignore") or "{}")]
            for doc in docs:
                if not isinstance(doc, dict):
                    continue
                kind = doc.get("kind")
                if kind == "IngressRoute":
                    self._parse_traefik_ingressroute(doc, rel, env)
                elif kind == "Ingress":
                    self._parse_k8s_ingress(doc, rel, env)
                elif kind == "HTTPRoute":
                    self._parse_httproute(doc, rel, env)
                elif kind == "ApisixRoute":
                    self._parse_apisixroute(doc, rel, env)

    def _env_from_relpath(self, rel: str) -> str:
        if not self.cfg["routes"].get("env_from_path", True):
            return "default"
        low = rel.lower()
        for env in ("prod", "production", "pre", "staging", "uat", "test", "dev", "local"):
            if f"/{env}/" in f"/{low}/" or f"-{env}" in low or f"_{env}" in low:
                return env
        return "default"

    def _match_pairs(self, match: str):
        pairs = []
        for alt in split_top_or(str(match or "")):
            hosts = re.findall(r"Host\(`([^`]+)`\)", alt)
            paths = re.findall(r"PathPrefix\(`([^`]+)`\)", alt) or re.findall(r"Path\(`([^`]+)`\)", alt)
            if not paths:
                paths = [self.cfg["routes"].get("default_path", "/")]
            for h in hosts:
                for p in paths:
                    pairs.append((h, p))
        return pairs

    def _add_entry(self, host, path, service, env, origin, rel):
        if not host or not service:
            return
        host = substitute_vars(host, self.variables).strip()
        path = substitute_vars(path, self.variables).strip() or "/"
        svc = self.ensure_service(service)
        if not svc:
            return
        key = (host, path, env, svc["name"])
        if any((e["host"], e["path"], e["env"], e["service"]) == key for e in self.entries):
            return
        self.entries.append({"host": host, "path": path, "env": env, "service": svc["name"], "origin": origin, "file": rel})
        self.routes.append((host, path, svc["name"]))

    def _parse_traefik_ingressroute(self, doc, rel, env):
        spec = doc.get("spec") or {}
        for r in spec.get("routes") or []:
            if not isinstance(r, dict):
                continue
            names = [s.get("name") for s in (r.get("services") or []) if isinstance(s, dict) and s.get("name")]
            for host, path in self._match_pairs(r.get("match") or ""):
                for nm in names:
                    self._add_entry(host, path, nm, env, "IngressRoute", rel)

    def _parse_k8s_ingress(self, doc, rel, env):
        spec = doc.get("spec") or {}
        default_backend = spec.get("defaultBackend") or spec.get("backend") or {}
        db_svc = default_backend.get("service") or {}
        db_name = db_svc.get("name") or db_svc.get("serviceName") or default_backend.get("serviceName")
        if db_name:
            self._add_entry("*", "/", db_name, env, "Ingress defaultBackend", rel)
        for rule in spec.get("rules") or []:
            if not isinstance(rule, dict):
                continue
            host = rule.get("host") or "*"
            for p in ((rule.get("http") or {}).get("paths") or []):
                if not isinstance(p, dict):
                    continue
                svc = ((p.get("backend") or {}).get("service") or {})
                name = svc.get("name") or svc.get("serviceName")
                if name:
                    path = p.get("path") or "/"
                    if path == "/*":
                        path = "/"
                    self._add_entry(host, path, name, env, "Ingress", rel)

    def _parse_httproute(self, doc, rel, env):
        spec = doc.get("spec") or {}
        hosts = spec.get("hostnames") or []
        for rule in spec.get("rules") or []:
            if not isinstance(rule, dict):
                continue
            paths = []
            for m in rule.get("matches") or []:
                if isinstance(m, dict) and isinstance(m.get("path"), dict):
                    paths.append(m["path"].get("value") or "/")
            if not paths:
                paths = ["/"]
            for b in rule.get("backendRefs") or []:
                if not isinstance(b, dict) or not b.get("name"):
                    continue
                for h in (hosts or [""]):
                    for p in paths:
                        self._add_entry(h, p, b["name"], env, "HTTPRoute", rel)

    def _parse_apisixroute(self, doc, rel, env):
        spec = doc.get("spec") or {}
        for h in spec.get("http") or []:
            if not isinstance(h, dict):
                continue
            match = h.get("match") or {}
            hosts = match.get("hosts") or [""]
            paths = match.get("paths") or ["/*"]
            names = [b.get("serviceName") for b in (h.get("backends") or []) if isinstance(b, dict) and b.get("serviceName")]
            for host in hosts:
                for p in paths:
                    pp = p[:-2] if p.endswith("/*") else p
                    pp = pp or "/"
                    for nm in names:
                        self._add_entry(host, pp, nm, env, "ApisixRoute", rel)

    def resolve_url(self, url: str):
        m = re.match(r"https?://([^/:]+)(?::\d+)?(/[^?#]*)?", url or "")
        if not m:
            return None
        host = m.group(1)
        path = m.group(2) or "/"
        cands = []
        for h, p, svc in self.routes:
            if h.lower() != host.lower():
                continue
            p = p.rstrip("/") or "/"
            if p == "/":
                if path == "/":
                    cands.append((1, svc))
            elif path == p or path.startswith(p + "/"):
                cands.append((len(p), svc))
        if not cands:
            return None
        maxlen = max(c[0] for c in cands)
        targets = sorted({s for l, s in cands if l == maxlen})
        return targets[0] if len(targets) == 1 else None

    def resolve_service_host(self, url: str):
        """Resolve a URL whose host is a known service name (k8s DNS / registry-style name), e.g. http://ts-order-service:8081/..."""
        m = re.match(r"https?://([^/:]+)", url or "")
        if not m:
            return None
        host = m.group(1).lower().rstrip(".")
        if host in ("localhost", "127.0.0.1", "0.0.0.0", "::1"):
            return None
        known = {}
        for name in self.services:
            known[name.lower()] = name
            for suf in self.strip_suffixes:
                if suf and name.lower().endswith(suf.lower()):
                    known[name[: -len(suf)].lower()] = name
        candidates = [host, host.split(".")[0]]
        for h in candidates:
            if h in known:
                return known[h]
        # tolerate underscores vs hyphens
        for h in candidates:
            alt = h.replace("_", "-")
            if alt in known:
                return known[alt]
        return None

    def resolve_any(self, url: str):
        """Return (target, kind) where kind is gateway-url or service-url."""
        tgt = self.resolve_url(url)
        if tgt:
            return tgt, "gateway-url"
        tgt = self.resolve_service_host(url)
        if tgt:
            return tgt, "service-url"
        return None, None

    # ---------- repos ----------
    def prepare_repos(self):
        rcfg = self.cfg["repos"]
        items = []
        if rcfg.get("list"):
            for item in rcfg["list"]:
                if isinstance(item, str):
                    item = {"path": item}
                if not isinstance(item, dict) or not item.get("path"):
                    continue
                p = self._path(item["path"])
                name = item.get("name") or p.name
                items.append((name, p, item.get("group"), item.get("service")))
        elif rcfg.get("root"):
            root = self._path(rcfg["root"])
            if root.is_dir():
                for p in sorted(root.iterdir()):
                    if p.is_dir() and not p.name.startswith("."):
                        items.append((p.name, p, None, None))
            else:
                self.warnings.append(f"repos.root not found: {root}")
        for name, p, group, service_override in items:
            if not p.is_dir():
                continue
            canonical = self.norm_service(service_override or name) or name
            svc = self.ensure_service(canonical, group=group or rcfg.get("groups", {}).get(name) or rcfg.get("groups", {}).get(canonical))
            svc["group_set"] = True
            svc["repo"] = self.rel(p)
            svc["repo_name"] = name
            svc["scanned"] = True
            self.repos.append({"name": name, "path": p, "service": canonical, "group": svc["group"]})
            self.repo_by_service[canonical] = p
        # artifactId -> service map
        for repo in self.repos:
            for pom in self._walk(repo["path"], [".xml"], only_names={"pom.xml"}):
                try:
                    txt = pom.read_text(encoding="utf-8", errors="ignore")
                except Exception:
                    continue
                nodep = re.sub(r"<dependency>.*?</dependency>", "", txt, flags=re.S)
                nodep = re.sub(r"<parent>.*?</parent>", "", nodep, flags=re.S)
                nodep = re.sub(r"<plugin>.*?</plugin>", "", nodep, flags=re.S)
                m = re.search(r"<artifactId>\s*([^<\s]+)\s*</artifactId>", nodep)
                if m:
                    self.artifact_to_service.setdefault(m.group(1), repo["service"])

    def _walk(self, root: Path, suffixes, only_names=None):
        skip = set(self.cfg["repos"].get("exclude") or [])
        for dp, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if d not in skip and not d.startswith(".")]
            for f in files:
                if only_names is not None:
                    if f in only_names:
                        yield Path(dp) / f
                elif any(f.endswith(s) for s in suffixes):
                    yield Path(dp) / f

    # ---------- local config / registry ----------
    def load_local_configs(self):
        for repo in self.repos:
            flat = {}
            for p in self._walk(repo["path"], [".yml", ".yaml", ".properties"]):
                sp = str(p).lower()
                if "/test/" in sp or "/tests/" in sp or "node_modules" in sp:
                    continue
                try:
                    text = p.read_text(encoding="utf-8", errors="ignore")
                except Exception:
                    continue
                if p.suffix == ".properties":
                    for line in text.splitlines():
                        line = line.strip()
                        if not line or line.startswith("#") or "=" not in line:
                            continue
                        k, v = line.split("=", 1)
                        flat.setdefault(k.strip(), v.strip())
                else:
                    for doc in load_yaml_file(p):
                        if isinstance(doc, dict):
                            for k, v in flatten(doc).items():
                                flat.setdefault(k, v)
            self.local_configs[repo["service"]] = flat

    def fetch_registry_configs(self):
        reg = self.cfg.get("registry")
        if not reg or (reg.get("type") or "").lower() != "nacos":
            return
        server = str(reg.get("server") or "").rstrip("/")
        if not server:
            return
        group = reg.get("group") or "DEFAULT_GROUP"
        patterns = reg.get("data_id_patterns") or ["{app}", "{app}.yml", "{app}.yaml"]
        ns_map = reg.get("namespaces") or {}
        if isinstance(reg.get("namespace"), str):
            ns_map = {reg.get("namespace_env") or "default": reg.get("namespace")}
        if not ns_map:
            ns_map = {"default": ""}
        auth = reg.get("auth") or {}
        token = auth.get("access_token") or ""
        if not token and auth.get("username"):
            try:
                data = urllib.parse.urlencode({"username": auth["username"], "password": auth.get("password", "")}).encode()
                req = urllib.request.Request(server + "/nacos/v1/auth/login", data=data, method="POST")
                with urllib.request.urlopen(req, timeout=8) as r:
                    token = json.loads(r.read().decode()).get("accessToken", "")
            except Exception as e:
                self.warnings.append(f"registry login failed: {e}")
        app_override = reg.get("app_name_map") or {}

        def fetch(data_id, ns):
            params = {"dataId": data_id, "group": group, "tenant": ns or ""}
            if token:
                if auth.get("access_token"):
                    params["accessToken"] = token
                else:
                    params["accessToken"] = token
            url = server + "/nacos/v1/cs/configs?" + urllib.parse.urlencode(params)
            try:
                with urllib.request.urlopen(url, timeout=float(reg.get("timeout", 8))) as r:
                    body = r.read().decode("utf-8", errors="ignore")
                    if body.strip().startswith("config data not exist"):
                        return None
                    return body
            except Exception:
                return None

        for svc_name, svc in self.services.items():
            app = app_override.get(svc_name, svc_name)
            per_env = {}
            for env, ns in ns_map.items():
                for pat in patterns:
                    did = pat.format(app=app, service=svc_name)
                    body = fetch(did, ns)
                    if body:
                        keys = {}
                        try:
                            parsed = yaml.safe_load(body)
                            if isinstance(parsed, dict):
                                keys = flatten(parsed)
                            elif isinstance(parsed, list):
                                keys = flatten(parsed)
                        except Exception:
                            for line in body.splitlines():
                                line = line.strip()
                                if line and not line.startswith("#") and "=" in line:
                                    k, v = line.split("=", 1)
                                    keys[k.strip()] = v.strip()
                        per_env[env] = keys
                        break
            if per_env:
                self.registry_configs[svc_name] = per_env

    def lookup_config_value(self, service: str, key: str):
        vals = []
        # local repo configs first
        local = self.local_configs.get(service) or {}
        for src, mapping in (("local", local),):
            for fk, fv in mapping.items():
                if fk == key or fk.endswith("." + key):
                    vals.append((src, "", fv))
        for env, keys in (self.registry_configs.get(service) or {}).items():
            for fk, fv in keys.items():
                if fk == key or fk.endswith("." + key):
                    vals.append(("registry", env, fv))
        return vals

    # ---------- evidence/edges ----------
    def add_edge(self, src_service, tgt_service, evidence: dict):
        src = self.norm_service(src_service)
        tgt = self.norm_service(tgt_service)
        if not src or not tgt or src == tgt:
            return
        if src not in self.services or tgt not in self.services:
            # targets outside known services are ignored for graph edges
            if tgt not in self.services:
                return
        e = self.edges.setdefault((src, tgt), {"source": "svc:" + src, "target": "svc:" + tgt, "evidence": []})
        if evidence not in e["evidence"]:
            e["evidence"].append(evidence)

    def scan_code(self):
        # Dubbo: map provider interfaces (classes annotated @DubboService) -> provider service
        dubbo_iface = {}
        for repo in self.repos:
            for p in self._walk(repo["path"], [".java"]):
                sp = str(p).lower()
                if "/test/" in sp or "/tests/" in sp:
                    continue
                try:
                    raw = p.read_text(encoding="utf-8", errors="ignore")
                except Exception:
                    continue
                if "@DubboService" not in raw:
                    continue
                code = strip_comments_keep_strings(raw)
                for m in re.finditer(r"@(?:[A-Za-z0-9_.]+\.)?DubboService\b", code):
                    tail = code[m.end(): m.end() + 1200]
                    cm = re.search(r"\bclass\s+\w+[^{]*?\bimplements\s+([^\{]+)\{", tail, re.S)
                    if not cm:
                        continue
                    for iface in cm.group(1).split(","):
                        iface = iface.strip().split("<")[0].strip().split(".")[-1]
                        if iface:
                            dubbo_iface.setdefault(iface, repo["service"])
        # maven dependencies
        for repo in self.repos:
            service = repo["service"]
            for pom in self._walk(repo["path"], [".xml"], only_names={"pom.xml"}):
                try:
                    txt = pom.read_text(encoding="utf-8", errors="ignore")
                except Exception:
                    continue
                rel = self.rel(pom)
                if self.path_ignored(rel):
                    continue
                for dm in re.finditer(r"<dependency>(.*?)</dependency>", txt, re.S):
                    block = dm.group(1)
                    am = re.search(r"<artifactId>\s*([^<\s]+)\s*</artifactId>", block)
                    if not am or re.search(r"<scope>\s*(test|provided)\s*</scope>", block):
                        continue
                    art = am.group(1)
                    tgt = self.artifact_to_service.get(art)
                    if tgt and tgt != service:
                        self.add_edge(service, tgt, {"kind": "dependency", "detail": f"Maven artifact: {art}", "where": rel})
        # code + config scan
        code_exts = (".java", ".kt", ".scala", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".go", ".py", ".rb", ".php", ".cs")
        cfg_exts = (".yml", ".yaml", ".properties", ".json", ".env", ".toml", ".conf", ".config")
        for repo in self.repos:
            service = repo["service"]
            # constants for Feign placeholders
            consts = {}
            java_files = [p for p in self._walk(repo["path"], [".java"]) if "/test/" not in str(p).lower() and "/tests/" not in str(p).lower()]
            for p in java_files:
                try:
                    t = p.read_text(encoding="utf-8", errors="ignore")
                except Exception:
                    continue
                for cm in re.finditer(r'(?:static\s+final\s+String|final\s+String|String)\s+([A-Z][A-Z0-9_]+)\s*=\s*"([^"]+)"\s*;', t):
                    consts.setdefault(cm.group(1), cm.group(2))
            for p in java_files:
                rel = self.rel(p)
                if self.path_ignored(rel):
                    continue
                try:
                    raw = p.read_text(encoding="utf-8", errors="ignore")
                except Exception:
                    continue
                code = strip_comments_keep_strings(raw)
                if "@FeignClient" in code:
                    for fm in re.finditer(r"@FeignClient\s*\((?:[^()]|\([^()]*\))*\)", code, re.S):
                        block = fm.group(0)
                        line = code[: fm.start()].count("\n") + 1
                        where = f"{rel}:{line}"
                        nm = re.search(r'\b(?:name|value)\s*=\s*"([^"]+)"', block)
                        target = nm.group(1) if nm else None
                        if not target:
                            idm = re.search(r"\b(?:name|value)\s*=\s*([A-Za-z_][A-Za-z0-9_.]*)", block)
                            if idm:
                                target = consts.get(idm.group(1).split(".")[-1])
                        if not target:
                            sm = re.search(r'@FeignClient\s*\(\s*"([^"]+)"', block)
                            if sm:
                                target = sm.group(1)
                        um = re.search(r'\burl\s*=\s*"([^"]*)"', block)
                        url = um.group(1) if um else None
                        target_norm = self.norm_service(target) if target else None
                        if not url:
                            if target_norm:
                                self.ensure_service(target_norm)
                                self.add_edge(service, target_norm, {"kind": "feign", "detail": f'@FeignClient(name="{target}")', "where": where})
                            continue
                        if url.startswith("${"):
                            km = re.match(r"\$\{([^:}]+)(?::([^}]*))?\}", url)
                            key = km.group(1) if km else url
                            default = km.group(2) if km and km.group(2) is not None else ""
                            values = self.lookup_config_value(service, key)
                            resolved_gateway = False
                            notes = []
                            for src, env, val in values[:8]:
                                val = (val or "").strip()
                                if not val:
                                    continue
                                if self.host_ignored(val):
                                    continue
                                tgt, ekind = self.resolve_any(val)
                                if tgt:
                                    self.ensure_service(tgt)
                                    where_note = f"{where} ({src}{'/' + env if env else ''} key={key})"
                                    self.add_edge(service, tgt, {"kind": ekind, "detail": f'@FeignClient(name="{target}") url=${{{key}}} -> {self._clean_url(val)}', "where": where_note})
                                    resolved_gateway = True
                                else:
                                    notes.append(f"{src}{'/' + env if env else ''}={self._clean_url(val)}")
                            if not resolved_gateway and target_norm:
                                self.ensure_service(target_norm)
                                note = "; ".join(notes[:2]) if notes else ("default empty" if default == "" else f"default={default}")
                                self.add_edge(service, target_norm, {"kind": "feign", "detail": f'@FeignClient(name="{target}") url=${{{key}}} ({note})', "where": where})
                            continue
                        if self.host_ignored(url):
                            continue
                        tgt, ekind = self.resolve_any(url)
                        if tgt:
                            self.ensure_service(tgt)
                            self.add_edge(service, tgt, {"kind": ekind, "detail": f'@FeignClient(name="{target}") url={self._clean_url(url)}', "where": where})
                        elif target_norm:
                            self.ensure_service(target_norm)
                            self.add_edge(service, target_norm, {"kind": "feign", "detail": f'@FeignClient(name="{target}") url={self._clean_url(url)} (unmatched route)', "where": where})
                # Dubbo consumer references (@DubboReference)
                if "@DubboReference" in code and dubbo_iface:
                    for dm in re.finditer(r"@(?:[A-Za-z0-9_.]+\.)?DubboReference\b", code):
                        line_no = code[: dm.start()].count("\n") + 1
                        tail = code[dm.end(): dm.end() + 400]
                        iface = None
                        ic = re.search(r"interfaceClass\s*=\s*([A-Za-z0-9_.]+)\.class", tail)
                        if ic:
                            iface = ic.group(1).split(".")[-1]
                        if not iface:
                            iname = re.search(r'interfaceName\s*=\s*"([^"]+)"', tail)
                            if iname:
                                iface = iname.group(1).split(".")[-1]
                        if not iface:
                            fm2 = re.search(r"(?:private|protected|public)\s+(?:final\s+)?([A-Za-z_][A-Za-z0-9_.]*)(?:<[^>]*>)?\s+[A-Za-z_][A-Za-z0-9_]*\s*;", tail)
                            if fm2:
                                iface = fm2.group(1).split(".")[-1]
                        if iface and iface in dubbo_iface:
                            tgt = dubbo_iface[iface]
                            if tgt != service:
                                self.ensure_service(tgt)
                                self.add_edge(service, tgt, {"kind": "dubbo", "detail": f"@DubboReference {iface}", "where": f"{rel}:{line_no}"})
                # URLs in java
                self._extract_urls(service, code, rel, "code")
            # other code files
            for p in self._walk(repo["path"], code_exts):
                if p.suffix == ".java":
                    continue
                rel = self.rel(p)
                if self.path_ignored(rel) or "/test/" in rel.lower() or "/tests/" in rel.lower() or "node_modules" in rel:
                    continue
                try:
                    raw = p.read_text(encoding="utf-8", errors="ignore")
                except Exception:
                    continue
                code = strip_comments_keep_strings(raw) if p.suffix in (".go", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".py", ".kt", ".cs") else raw
                self._extract_urls(service, code, rel, "code")
            # local config files
            for p in self._walk(repo["path"], cfg_exts):
                rel = self.rel(p)
                if self.path_ignored(rel) or "/test/" in rel.lower() or "/tests/" in rel.lower() or "node_modules" in rel:
                    continue
                if any(re.search(rf"(^|[/_.-]){e}([/_.-]|$)", rel.lower()) for e in ("dev", "test", "local", "pre", "staging", "uat")) and p.suffix in (".yml", ".yaml", ".properties"):
                    # still allow prod-ish? skip obvious non-prod profile files
                    if re.search(r"(application|config|bootstrap)[-_.](dev|test|local|pre|staging|uat)", rel.lower()):
                        continue
                try:
                    raw = p.read_text(encoding="utf-8", errors="ignore")
                except Exception:
                    continue
                self._extract_urls(service, raw, rel, "repo-config")
            # registry config URLs
            for env, keys in (self.registry_configs.get(service) or {}).items():
                for key, val in keys.items():
                    if "http" not in str(val):
                        continue
                    for um in URL_RE.finditer(str(val)):
                        url = self._clean_url(um.group(0).rstrip(".,;)'\""))
                        if self.host_ignored(url):
                            continue
                        tgt, ekind = self.resolve_any(url)
                        if tgt and tgt != service:
                            self.ensure_service(tgt)
                            self.add_edge(service, tgt, {"kind": ekind, "detail": f"{key} = {url} (env={env})", "where": f"registry:{env} · {key}", "origin": "registry-config", "env": env})

    def _extract_urls(self, service, text, rel, origin):
        for um in URL_RE.finditer(text):
            url = self._clean_url(um.group(0).rstrip(".,;)'\""))
            if len(url) < 10 or self.host_ignored(url):
                continue
            # line number approximate
            line = text[: um.start()].count("\n") + 1
            tgt, ekind = self.resolve_any(url)
            if not tgt or tgt == service:
                continue
            self.ensure_service(tgt)
            self.add_edge(service, tgt, {"kind": ekind, "detail": url, "where": f"{rel}:{line}", "origin": origin})

    def _clean_url(self, u: str) -> str:
        return re.sub(r"[?#].*$", "", u).replace("http://", "http://")

    def scan_runtime(self):
        rf = self.cfg.get("runtime", {}).get("file")
        if not rf:
            return
        p = self._path(rf)
        if not p.exists():
            self.warnings.append(f"runtime.file not found: {p}")
            return
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception as e:
            self.warnings.append(f"runtime.file parse error: {e}")
            return
        items = data.get("edges", data) if isinstance(data, dict) else data
        for it in items or []:
            if not isinstance(it, dict):
                continue
            src, tgt = it.get("source"), it.get("target")
            if not src or not tgt:
                continue
            via = it.get("via") or "runtime"
            self.ensure_service(src); self.ensure_service(tgt)
            ev = {"kind": it.get("kind") or "runtime", "detail": it.get("detail") or it.get("reason") or "runtime", "where": it.get("where") or ""}
            self.add_edge(src, tgt, ev)

    # ---------- finalize ----------
    def finalize(self):
        services = {k: v for k, v in self.services.items() if k}
        # entries per service
        for e in self.entries:
            svc = services.get(e["service"])
            if svc is not None:
                svc["entries"].append({k: e[k] for k in ("host", "path", "env")})
        for svc in services.values():
            svc.pop("group_set", None)
            svc["entries"].sort(key=lambda x: (x["host"], x["path"]))
            svc["domains"] = sorted({x["host"] for x in svc["entries"]})
            svc["metadata"] = {k: v for k, v in svc.get("metadata", {}).items() if v}
            # remove empty
        # edges: filter/dedupe/cap
        edges = []
        for (src, tgt), e in self.edges.items():
            evs = []
            seen = set()
            for x in sorted(e["evidence"], key=lambda x: (0 if x.get("origin") in ("code", "repo-config") or x.get("kind") == "feign" else 1 if x.get("origin") != "registry-config" else 2, x.get("where", ""), x.get("detail", ""))):
                k = (x.get("kind"), x.get("detail"), x.get("where"))
                if k in seen:
                    continue
                seen.add(k); evs.append(x)
            if not evs:
                continue
            kinds = sorted({x["kind"] for x in evs})
            has_gateway = "gateway-url" in kinds
            has_disc = any(k in ("feign", "dependency", "runtime", "service-url", "dubbo") for k in kinds)
            vias = []
            if has_disc: vias.append("discovery")
            if has_gateway: vias.append("gateway")
            via = "mixed" if len(vias) > 1 else (vias[0] if vias else "discovery")
            confidence = "high" if any(k in ("feign", "gateway-url", "runtime", "service-url", "dubbo") for k in kinds) else "medium"
            e = {"source": e["source"], "target": e["target"], "via": via, "vias": vias, "kinds": kinds, "confidence": confidence, "evidence": evs[:12]}
            edges.append(e)
            services[src]["out"].append(tgt)
            services[tgt]["in"].append(src)
        for svc in services.values():
            svc["in"] = sorted(set(svc["in"])); svc["out"] = sorted(set(svc["out"]))
            svc["in_degree"] = len(svc["in"]); svc["out_degree"] = len(svc["out"])
        edges.sort(key=lambda e: (e["source"], e["target"]))
        # group edges
        from collections import Counter
        groups = Counter(s["group"] for s in services.values())
        ge = Counter()
        for e in edges:
            a = services[e["source"][4:]]["group"]; b = services[e["target"][4:]]["group"]
            if a != b:
                ge[(a, b)] += 1
        via_counts = Counter(e["via"] for e in edges)
        meta = {
            "title": self.title,
            "subtitle": self.cfg.get("subtitle") or f"只读解析 {len(self.repos)} 个仓库与入口路由 · 未访问集群或生产环境",
            "scope_label": self.scope_label,
            "group_label": self.group_label,
            "discovery_label": self.discovery_label,
            "generated_at": _dt.datetime.now().isoformat(timespec="seconds"),
            "service_count": len(services),
            "scanned_count": sum(1 for s in services.values() if s["scanned"]),
            "edge_count": len(edges),
            "entry_count": len(self.entries),
            "via_counts": dict(via_counts),
            "groups": dict(groups.most_common()),
            "group_edge_count": len(ge),
            "notes": self.cfg.get("notes") or [
                f"调用方式：{self.discovery_label}（按服务名/注册中心或 API 依赖推断）与经网关 HTTP（显式 URL 按入口路由 域名+最长路径前缀 反查）。",
                "每条边下方列出证据与位置；仅统计配置指定的范围与过滤规则，详见 README / 配置文件。",
            ],
            "limitations": self.cfg.get("limitations") or [
                "静态解析结果，不代表运行时真实流量；动态拼接 URL、MQ、DB、缓存等依赖未覆盖。",
                "未匹配到仓库或路由的服务不包含调用边；可通过 runtime.file 导入 APM/寄存器拓扑补充。",
            ],
            "warnings": self.warnings,
        }
        graph = {
            "meta": meta,
            "nodes": sorted(services.values(), key=lambda s: s["name"]),
            "edges": edges,
            "group_edges": [{"source": a, "target": b, "count": c} for (a, b), c in sorted(ge.items(), key=lambda x: -x[1])],
        }
        return graph

    def build(self, render=True):
        self.parse_routes()
        self.prepare_repos()
        self.load_local_configs()
        self.fetch_registry_configs()
        self.scan_code()
        self.scan_runtime()
        graph = self.finalize()
        self.output_dir.mkdir(parents=True, exist_ok=True)
        out_json = self.output_dir / "call_graph.json"
        out_json.write_text(json.dumps(graph, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"services={graph['meta']['service_count']} edges={graph['meta']['edge_count']} entries={graph['meta']['entry_count']} -> {out_json}")
        if graph["meta"].get("warnings"):
            for w in graph["meta"]["warnings"]:
                print("WARN:", w, file=sys.stderr)
        html = None
        if render:
            html = self.render(graph)
        return graph, out_json, html

    def render(self, graph):
        from render import render_graph_html
        out_html = self.output_dir / "index.html"
        render_graph_html(graph, out_html, template_path=Path(__file__).resolve().parents[1] / "templates" / "graph.html")
        print(f"rendered -> {out_html}")
        return out_html


def main():
    ap = argparse.ArgumentParser(description="Build a microservice call graph from routes, repositories and optional registry configs.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="build graph JSON + HTML")
    b.add_argument("--config", "-c", required=True, help="path to config YAML")
    b.add_argument("--no-render", action="store_true")
    r = sub.add_parser("render", help="render HTML from existing call_graph.json")
    r.add_argument("--graph", required=True, help="call_graph.json")
    r.add_argument("--output", "-o", required=True, help="output index.html")
    args = ap.parse_args()
    if args.cmd == "build":
        builder = ServiceGraphBuilder(Path(args.config))
        builder.build(render=not args.no_render)
    elif args.cmd == "render":
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from render import render_graph_html
        g = json.loads(Path(args.graph).read_text(encoding="utf-8"))
        out = Path(args.output)
        render_graph_html(g, out, template_path=Path(__file__).resolve().parents[1] / "templates" / "graph.html")
        print(f"rendered -> {out}")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Inject graph JSON into graph.html template."""
import json, re
from pathlib import Path


def render_graph_html(graph: dict, out_path: Path, template_path: Path):
    data = json.dumps(graph, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    tpl = Path(template_path).read_text(encoding="utf-8")
    if "__GRAPH_DATA__" not in tpl:
        raise SystemExit("template missing __GRAPH_DATA__ placeholder")
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(tpl.replace("__GRAPH_DATA__", data), encoding="utf-8")
    return out_path

"""Gangtise（岗底斯）官方 MCP Streamable HTTP 客户端与归因钩子。
支持：
  1) 免费行情/资金流/估值数据调用（quote / fund_flow / valuation，0 积分免费）；
  2) 仅在触发恐慌报警时按需调用高质量机构归因（优先 kb 知识库语义检索 + hot_topic 官方盘中快报，过滤散户段子）。

凭证配置：cn_panic/gangtise.local.yaml 或环境变量 GANGTISE_ACCESS_KEY / GANGTISE_SECRET_KEY。
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
import yaml

ROOT = Path(__file__).resolve().parent
LOCAL_CFG = ROOT / "gangtise.local.yaml"
DEFAULT_MCP_URL = "https://openapi.gangtise.com/application/mcp/"
CN_TZ = ZoneInfo("Asia/Shanghai")

log = logging.getLogger(__name__)


def load_gangtise_config() -> dict:
    cfg = yaml.safe_load(LOCAL_CFG.read_text(encoding="utf-8")) or {} if LOCAL_CFG.exists() else {}
    return {
        "access_key": str(cfg.get("access_key") or cfg.get("ak") or os.environ.get("GANGTISE_ACCESS_KEY") or "").strip(),
        "secret_key": str(cfg.get("secret_key") or cfg.get("sk") or os.environ.get("GANGTISE_SECRET_KEY") or "").strip(),
        "mcp_url": str(cfg.get("mcp_url") or os.environ.get("GANGTISE_MCP_URL") or DEFAULT_MCP_URL).strip(),
        "tool_name": str(cfg.get("tool_name") or "").strip(),
    }


def _parse_mcp_response(resp: requests.Response) -> dict:
    ctype = resp.headers.get("Content-Type", "").lower()
    if "text/event-stream" in ctype:
        last_json = {}
        for line in resp.text.splitlines():
            line = line.strip()
            if line.startswith("data:"):
                payload = line[5:].strip()
                if payload and payload != "[DONE]":
                    try:
                        last_json = json.loads(payload)
                    except Exception:
                        continue
        return last_json
    return resp.json()


class GangtiseMCPClient:
    def __init__(self, access_key: str, secret_key: str, mcp_url: str = DEFAULT_MCP_URL, timeout: int = 25):
        self.mcp_url = mcp_url
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({
            "accessKey": access_key,
            "secretKey": secret_key,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        })
        self._req_id = 0
        self._session_id: str | None = None

    def _rpc(self, method: str, params: dict | None = None) -> dict:
        self._req_id += 1
        body = {"jsonrpc": "2.0", "id": self._req_id, "method": method}
        if params is not None:
            body["params"] = params
        headers = {}
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        r = self.session.post(self.mcp_url, json=body, headers=headers, timeout=self.timeout)
        r.raise_for_status()
        if "Mcp-Session-Id" in r.headers:
            self._session_id = r.headers["Mcp-Session-Id"]
        return _parse_mcp_response(r)

    def initialize(self) -> dict:
        res = self._rpc(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "cn-panic-monitor", "version": "1.0.0"},
            },
        )
        try:
            headers = {"Mcp-Session-Id": self._session_id} if self._session_id else {}
            self.session.post(
                self.mcp_url,
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                headers=headers,
                timeout=5,
            )
        except Exception:
            pass
        return res

    def list_tools(self) -> list[dict]:
        res = self._rpc("tools/list", {})
        return res.get("result", {}).get("tools", [])

    def call_tool(self, name: str, arguments: dict) -> str:
        res = self._rpc("tools/call", {"name": name, "arguments": arguments})
        content = res.get("result", {}).get("content", [])
        texts = [str(c.get("text", "")).strip() for c in content if isinstance(c, dict) and c.get("text")]
        return "\n".join(texts).strip()


def get_client(timeout: int = 25) -> GangtiseMCPClient | None:
    cfg = load_gangtise_config()
    if not (cfg["access_key"] and cfg["secret_key"]):
        return None
    client = GangtiseMCPClient(cfg["access_key"], cfg["secret_key"], cfg["mcp_url"], timeout=timeout)
    client.initialize()
    return client


def fetch_panic_attribution(
    query: str = "今日A股大盘下跌原因、市场情绪与头部券商首席策略观点",
    timeout: int = 25,
    max_chars: int = 180,
) -> str:
    """按需通过 Gangtise 官方 MCP 拉取高质量机构归因摘要：
    优先 kb（机构知识库向量检索，过滤杂音段子）与 hot_topic（官方盘中快报/午报/早报）。
    """
    cfg = load_gangtise_config()
    if not (cfg["access_key"] and cfg["secret_key"]):
        return ""

    today = datetime.now(CN_TZ).strftime("%Y-%m-%d")
    start = (datetime.now(CN_TZ) - timedelta(days=1)).strftime("%Y-%m-%d")

    try:
        client = get_client(timeout=timeout)
        if client is None:
            return ""

        raw_text = ""
        try:
            tools = client.list_tools()
            kb_tool = next((t for t in tools if t.get("name") == "kb"), None)
            if kb_tool:
                props = (kb_tool.get("inputSchema") or {}).get("properties") or {}
                q_key = next((k for k in ("query", "question", "text", "keyword") if k in props), "query")
                kb_args = {q_key: query}
                for lk in ("top", "top_k", "limit"):
                    if lk in props:
                        kb_args[lk] = 3
                        break
                raw_text = client.call_tool("kb", kb_args)
        except Exception as e:
            log.warning("Gangtise kb 调用失败，回退 hot_topic: %s", e)

        if not raw_text or len(raw_text.strip()) < 25:
            raw_text = client.call_tool(
                "hot_topic",
                {
                    "start_date": start,
                    "end_date": today,
                    "category_list": "afternoon,noon,morning",
                    "page_size": 3,
                },
            )
        if not raw_text:
            return ""
        text = " ".join(raw_text.split())
        if len(text) > max_chars:
            text = text[: max_chars - 1] + "…"
        return f"[Gangtise 归因] {text}"
    except Exception as e:
        log.warning("Gangtise MCP 归因调用失败（已忽略，不影响推送）: %s", e)
        return ""


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--list-tools", action="store_true", help="列出当前 Gangtise MCP 账号可用的全部工具")
    p.add_argument("--schema", default="", help="查看指定工具的参数 schema（逗号分隔）")
    p.add_argument("--query", default="今日A股大盘下跌原因、市场情绪与头部券商首席策略观点")
    p.add_argument("--max-chars", type=int, default=180)
    args = p.parse_args()

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    cfg = load_gangtise_config()
    if not (cfg["access_key"] and cfg["secret_key"]):
        print("未检测到 Gangtise 凭证，请先在 cn_panic/gangtise.local.yaml 填入 access_key 与 secret_key。")
        return 1

    if args.list_tools or args.schema:
        client = get_client()
        assert client is not None
        tools = client.list_tools()
        if args.schema:
            wanted = {x.strip() for x in args.schema.split(",") if x.strip()}
            for t in tools:
                if t.get("name") in wanted:
                    print(f"=== {t.get('name')} ===")
                    print(json.dumps(t.get("inputSchema", {}), ensure_ascii=False, indent=2))
            return 0
        print(f"已连接 Gangtise MCP，共发现 {len(tools)} 个工具：")
        for t in tools:
            print(f"  - {t.get('name')}: {str(t.get('description', ''))[:80]}")
        return 0

    out = fetch_panic_attribution(query=args.query, max_chars=args.max_chars)
    if out:
        print(out)
    else:
        print("未返回归因摘要。")
    return 0


if __name__ == "__main__":
    sys.exit(main())

from __future__ import annotations

import json
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Protocol

import requests
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel


ROOT = Path(__file__).parent
DB_PATH = ROOT / "warehouse.db"
MERCHANT_ID = "merchant_demo_001"


@dataclass(frozen=True)
class SourceRecord:
    source: str
    source_row_id: str
    entity_type: str
    occurred_at: str
    payload: dict[str, Any]


class Connector(Protocol):
    source: str

    def fetch_records(self, merchant_id: str) -> list[SourceRecord]:
        ...


class FixtureBackedConnector:
    source: str
    fixture_name: str

    def _fixture_records(self) -> list[dict[str, Any]]:
        return json.loads((ROOT / "fixtures" / self.fixture_name).read_text(encoding="utf-8"))

    def fetch_records(self, merchant_id: str) -> list[SourceRecord]:
        return [self.to_source_record(row) for row in self._fixture_records()]

    def to_source_record(self, row: dict[str, Any]) -> SourceRecord:
        raise NotImplementedError


class ShopifyConnector(FixtureBackedConnector):
    source = "shopify"
    fixture_name = "shopify_orders.json"

    def fetch_records(self, merchant_id: str) -> list[SourceRecord]:
        shop = os.getenv("SHOPIFY_SHOP")
        token = os.getenv("SHOPIFY_TOKEN")
        if not shop or not token:
            return super().fetch_records(merchant_id)

        url = f"https://{shop}/admin/api/2026-04/orders.json"
        response = requests.get(
            url,
            headers={"X-Shopify-Access-Token": token},
            params={"status": "any", "limit": 250},
            timeout=20,
        )
        response.raise_for_status()
        return [self.to_source_record(order) for order in response.json().get("orders", [])]

    def to_source_record(self, row: dict[str, Any]) -> SourceRecord:
        order_id = str(row.get("id") or row["order_id"])
        occurred_at = row.get("created_at") or row.get("date")
        return SourceRecord(self.source, order_id, "order", occurred_at, row)


class ShiprocketConnector(FixtureBackedConnector):
    source = "shiprocket"
    fixture_name = "shiprocket_shipments.json"

    def fetch_records(self, merchant_id: str) -> list[SourceRecord]:
        token = os.getenv("SHIPROCKET_TOKEN")
        if not token:
            return super().fetch_records(merchant_id)

        response = requests.get(
            "https://apiv2.shiprocket.in/v1/external/shipments",
            headers={"Authorization": f"Bearer {token}"},
            params={"per_page": 100},
            timeout=20,
        )
        response.raise_for_status()
        shipments = response.json().get("data", [])
        return [self.to_source_record(shipment) for shipment in shipments]

    def to_source_record(self, row: dict[str, Any]) -> SourceRecord:
        shipment_id = str(row.get("id") or row["shipment_id"])
        occurred_at = row.get("created_at") or row.get("date")
        return SourceRecord(self.source, shipment_id, "shipment", occurred_at, row)


class KlaviyoConnector(FixtureBackedConnector):
    source = "klaviyo"
    fixture_name = "klaviyo_campaigns.json"

    def fetch_records(self, merchant_id: str) -> list[SourceRecord]:
        api_key = os.getenv("KLAVIYO_API_KEY")
        if not api_key:
            return super().fetch_records(merchant_id)

        response = requests.get(
            "https://a.klaviyo.com/api/campaigns/",
            headers={"Authorization": f"Klaviyo-API-Key {api_key}", "revision": "2025-10-15"},
            params={"page[size]": 100},
            timeout=20,
        )
        response.raise_for_status()
        campaigns = response.json().get("data", [])
        return [self.to_source_record(campaign) for campaign in campaigns]

    def to_source_record(self, row: dict[str, Any]) -> SourceRecord:
        campaign_id = str(row.get("id") or row["campaign_id"])
        occurred_at = row.get("sent_at") or row.get("date")
        return SourceRecord(self.source, campaign_id, "campaign", occurred_at, row)


CONNECTORS: list[Connector] = [ShopifyConnector(), ShiprocketConnector(), KlaviyoConnector()]


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with connect() as conn:
        conn.executescript(
            """
            create table if not exists facts (
                id integer primary key autoincrement,
                merchant_id text not null,
                source text not null,
                source_row_id text not null,
                entity_type text not null,
                metric_name text not null,
                metric_value real not null,
                dimensions text not null,
                occurred_at text not null,
                source_payload text not null,
                unique (merchant_id, source, source_row_id, metric_name)
            );

            create table if not exists notes (
                id integer primary key autoincrement,
                merchant_id text not null,
                body text not null,
                created_at text not null
            );

            create table if not exists agent_runs (
                id integer primary key autoincrement,
                merchant_id text not null,
                agent_name text not null,
                status text not null,
                proposed_action text not null,
                reasoning text not null,
                citations text not null,
                created_at text not null
            );
            """
        )


def normalize(record: SourceRecord, merchant_id: str) -> Iterable[dict[str, Any]]:
    p = record.payload
    dims = {"source_row_id": record.source_row_id}

    if record.source == "shopify":
        dims |= {"order_id": str(p.get("order_id") or p.get("id")), "customer": p.get("customer_name")}
        yield fact(merchant_id, record, "gross_revenue", p.get("gross_revenue") or p.get("total_price"), dims)
        yield fact(merchant_id, record, "discounts", p.get("discounts", 0), dims)
        yield fact(merchant_id, record, "cogs", p.get("cogs", 0), dims)
    elif record.source == "shiprocket":
        dims |= {
            "order_id": str(p.get("order_id")),
            "courier": p.get("courier"),
            "zone": p.get("zone"),
            "status": p.get("status"),
        }
        yield fact(merchant_id, record, "shipping_cost", p.get("shipping_cost"), dims)
        yield fact(merchant_id, record, "delivery_days", p.get("delivery_days"), dims)
        yield fact(merchant_id, record, "rto_flag", 1 if p.get("status") == "RTO" else 0, dims)
    elif record.source == "klaviyo":
        dims |= {"campaign_id": record.source_row_id, "campaign": p.get("campaign_name")}
        yield fact(merchant_id, record, "ad_spend", p.get("spend"), dims)
        yield fact(merchant_id, record, "attributed_revenue", p.get("attributed_revenue"), dims)


def fact(
    merchant_id: str,
    record: SourceRecord,
    metric_name: str,
    metric_value: Any,
    dimensions: dict[str, Any],
) -> dict[str, Any]:
    return {
        "merchant_id": merchant_id,
        "source": record.source,
        "source_row_id": record.source_row_id,
        "entity_type": record.entity_type,
        "metric_name": metric_name,
        "metric_value": float(metric_value or 0),
        "dimensions": json.dumps(dimensions, sort_keys=True),
        "occurred_at": record.occurred_at,
        "source_payload": json.dumps(record.payload, sort_keys=True),
    }


def sync_all(merchant_id: str = MERCHANT_ID) -> dict[str, Any]:
    init_db()
    inserted = 0
    with connect() as conn:
        for connector in CONNECTORS:
            for record in connector.fetch_records(merchant_id):
                for row in normalize(record, merchant_id):
                    conn.execute(
                        """
                        insert into facts (
                            merchant_id, source, source_row_id, entity_type, metric_name,
                            metric_value, dimensions, occurred_at, source_payload
                        ) values (
                            :merchant_id, :source, :source_row_id, :entity_type, :metric_name,
                            :metric_value, :dimensions, :occurred_at, :source_payload
                        )
                        on conflict (merchant_id, source, source_row_id, metric_name) do update set
                            metric_value = excluded.metric_value,
                            dimensions = excluded.dimensions,
                            occurred_at = excluded.occurred_at,
                            source_payload = excluded.source_payload
                        """,
                        row,
                    )
                    inserted += 1
    return {"merchant_id": merchant_id, "facts_upserted": inserted}


def rows_for_metric(metric_name: str, merchant_id: str = MERCHANT_ID) -> list[sqlite3.Row]:
    with connect() as conn:
        return conn.execute(
            "select * from facts where merchant_id = ? and metric_name = ? order by occurred_at",
            (merchant_id, metric_name),
        ).fetchall()


def query_facts(metric_name: str, merchant_id: str = MERCHANT_ID) -> dict[str, Any]:
    rows = rows_for_metric(metric_name, merchant_id)
    total = sum(row["metric_value"] for row in rows)
    return {
        "metric": metric_name,
        "total": total,
        "citations": [citation(row) for row in rows],
        "rows": [serialize_row(row) for row in rows],
    }


def citation(row: sqlite3.Row) -> str:
    return f"{row['source']}:{row['source_row_id']}#{row['metric_name']}"


def serialize_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "source": row["source"],
        "source_row_id": row["source_row_id"],
        "metric_name": row["metric_name"],
        "metric_value": row["metric_value"],
        "dimensions": json.loads(row["dimensions"]),
        "occurred_at": row["occurred_at"],
        "citation": citation(row),
    }


def save_note(body: str, merchant_id: str = MERCHANT_ID) -> dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    with connect() as conn:
        cur = conn.execute(
            "insert into notes (merchant_id, body, created_at) values (?, ?, ?)",
            (merchant_id, body, now),
        )
    return {"note_id": cur.lastrowid, "created_at": now}


def cited_money(value: float, citations: list[str]) -> str:
    return f"Rs {value:,.0f} [{', '.join(citations)}]"


def cited_number(value: float, citations: list[str]) -> str:
    return f"{value:,.1f} [{', '.join(citations)}]"


def assert_no_uncited_numbers(answer: str) -> None:
    for match in re.finditer(r"(?<![\w#])(?:Rs\s*)?\d+(?:,\d{3})*(?:\.\d+)?", answer):
        tail = answer[match.end() : match.end() + 80]
        if not tail.lstrip().startswith("["):
            raise ValueError(f"Uncited number blocked: {match.group(0)}")


def answer_question(question: str, merchant_id: str = MERCHANT_ID) -> dict[str, Any]:
    sync_all(merchant_id)
    q = question.lower()
    tool_log: list[dict[str, Any]] = []

    if q.startswith("save note") or q.startswith("write note"):
        body = question.split(" ", 2)[-1].strip()
        result = save_note(body, merchant_id)
        tool_log.append({"tool": "save_note", "args": {"body": body}, "result": result})
        answer = f"Saved note {result['note_id']} [{result['created_at']}]."
        return {"answer": answer, "tool_log": tool_log, "citations": []}

    revenue = query_facts("gross_revenue", merchant_id)
    shipping = query_facts("shipping_cost", merchant_id)
    cogs = query_facts("cogs", merchant_id)
    ad_spend = query_facts("ad_spend", merchant_id)
    rto = query_facts("rto_flag", merchant_id)
    tool_log.extend(
        [
            {"tool": "query_facts", "args": {"metric_name": "gross_revenue"}, "result_total": revenue["total"]},
            {"tool": "query_facts", "args": {"metric_name": "shipping_cost"}, "result_total": shipping["total"]},
            {"tool": "query_facts", "args": {"metric_name": "cogs"}, "result_total": cogs["total"]},
            {"tool": "query_facts", "args": {"metric_name": "ad_spend"}, "result_total": ad_spend["total"]},
        ]
    )

    if any(word in q for word in ["margin", "profit", "shipping", "cost", "summary", "sales"]):
        contribution = revenue["total"] - cogs["total"] - shipping["total"] - ad_spend["total"]
        contribution_citations = revenue["citations"] + cogs["citations"] + shipping["citations"] + ad_spend["citations"]
        answer = (
            f"Gross revenue is {cited_money(revenue['total'], revenue['citations'])}. "
            f"Shipping cost is {cited_money(shipping['total'], shipping['citations'])}, COGS is "
            f"{cited_money(cogs['total'], cogs['citations'])}, and ad spend is "
            f"{cited_money(ad_spend['total'], ad_spend['citations'])}. "
            f"Contribution after those costs is {cited_money(contribution, contribution_citations)}."
        )
    elif any(word in q for word in ["rto", "return", "ops", "delivery"]):
        delivery = query_facts("delivery_days", merchant_id)
        avg_days = delivery["total"] / max(len(delivery["rows"]), 1)
        answer = (
            f"RTO count is {cited_number(rto['total'], rto['citations'])}. "
            f"Average delivery time is {cited_number(avg_days, delivery['citations'])} days."
        )
    else:
        answer = (
            "I can answer grounded questions about revenue, margin, shipping cost, RTO, delivery, "
            "or write a note with 'save note ...'."
        )

    assert_no_uncited_numbers(answer)
    citations = sorted(set(re.findall(r"\[([^\]]+)\]", answer)))
    return {"answer": answer, "tool_log": tool_log, "citations": citations}


def run_margin_agent(merchant_id: str = MERCHANT_ID) -> dict[str, Any]:
    sync_all(merchant_id)
    shipping = query_facts("shipping_cost", merchant_id)
    revenue = query_facts("gross_revenue", merchant_id)
    rto = query_facts("rto_flag", merchant_id)

    shipping_ratio = shipping["total"] / revenue["total"] if revenue["total"] else 0
    proposed_saving = min(shipping["total"] * 0.12, 2200)
    citations = sorted(set(shipping["citations"] + revenue["citations"] + rto["citations"]))
    action = (
        "Move prepaid NCR shipments from the highest-cost courier to a cheaper service for one week, "
        "and hold COD RTO-prone orders for address confirmation."
    )
    reasoning = (
        f"Shipping is {cited_money(shipping['total'], shipping['citations'])} against revenue of "
        f"{cited_money(revenue['total'], revenue['citations'])}. The watched ratio is "
        f"{cited_number(shipping_ratio * 100, shipping['citations'] + revenue['citations'])} percent. "
        f"RTO count is {cited_number(rto['total'], rto['citations'])}. Estimated weekly saving is "
        f"{cited_money(proposed_saving, shipping['citations'])}."
    )
    assert_no_uncited_numbers(reasoning)

    now = datetime.now(timezone.utc).isoformat()
    with connect() as conn:
        cur = conn.execute(
            """
            insert into agent_runs (
                merchant_id, agent_name, status, proposed_action, reasoning, citations, created_at
            ) values (?, ?, ?, ?, ?, ?, ?)
            """,
            (merchant_id, "MarginOpsAgent", "proposed", action, reasoning, json.dumps(citations), now),
        )
    return {
        "run_id": cur.lastrowid,
        "agent_name": "MarginOpsAgent",
        "status": "proposed",
        "proposed_action": action,
        "reasoning": reasoning,
        "citations": citations,
        "created_at": now,
    }


class ChatRequest(BaseModel):
    question: str
    merchant_id: str = MERCHANT_ID


app = FastAPI(title="D2C AI Employee v0")


@app.on_event("startup")
def startup() -> None:
    sync_all(MERCHANT_ID)


@app.get("/", response_class=HTMLResponse)
def home() -> str:
    return (ROOT / "static" / "index.html").read_text(encoding="utf-8")


@app.post("/sync")
def sync_endpoint(merchant_id: str = MERCHANT_ID) -> dict[str, Any]:
    return sync_all(merchant_id)


@app.get("/facts")
def facts(metric_name: str | None = None, merchant_id: str = MERCHANT_ID) -> dict[str, Any]:
    init_db()
    with connect() as conn:
        if metric_name:
            rows = conn.execute(
                "select * from facts where merchant_id = ? and metric_name = ? order by occurred_at",
                (merchant_id, metric_name),
            ).fetchall()
        else:
            rows = conn.execute(
                "select * from facts where merchant_id = ? order by source, source_row_id, metric_name",
                (merchant_id,),
            ).fetchall()
    return {"rows": [serialize_row(row) for row in rows]}


@app.post("/chat")
def chat(request: ChatRequest) -> dict[str, Any]:
    try:
        return answer_question(request.question, request.merchant_id)
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/agent/run")
def agent_run(merchant_id: str = MERCHANT_ID) -> dict[str, Any]:
    return run_margin_agent(merchant_id)


@app.get("/agent/runs")
def agent_runs(merchant_id: str = MERCHANT_ID) -> dict[str, Any]:
    init_db()
    with connect() as conn:
        rows = conn.execute(
            "select * from agent_runs where merchant_id = ? order by id desc",
            (merchant_id,),
        ).fetchall()
    return {"rows": [dict(row) | {"citations": json.loads(row["citations"])} for row in rows]}

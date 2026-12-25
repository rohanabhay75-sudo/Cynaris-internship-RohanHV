"""CIA SQL Analyst: natural language to SQL on a CRM database, served as POST /cia/sql-analyst.

Pieces
  SimpleVectorStore  stores the training data (DDL, documentation, question+SQL pairs) and finds the
                     most similar items for a new question. Plain word-overlap, so no embedding
                     download is needed. In production you could swap it for Vanna's ChromaDB store.
  GeminiChat         sends Vanna's prompt to Google Gemini over HTTPS.
  CrmVanna           Vanna = vector store + chat model.
  check_sql_is_safe  only one read-only SELECT statement is allowed.
  run_readonly       runs it on a read-only database connection, with a row cap and a time limit.
  create_app         the FastAPI app with the endpoint.

Run the server:   python cia_sql_analyst.py      (needs GEMINI_API_KEY and the files made by the notebook)
"""
import hashlib
import json
import math
import os
import re
import sqlite3
import time
from collections import Counter
from pathlib import Path
from typing import Any, List, Optional

import pandas as pd
import requests
import sqlparse
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from vanna.legacy.base import VannaBase

DEFAULT_DB = Path("data/crm.db")
DEFAULT_STORE = Path("data/vanna_store.json")
DEFAULT_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.8-flash")
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
MAX_ROWS = 200            # the API never returns more rows than this
QUERY_SECONDS = 5         # a query running longer than this is stopped


# --------------------------------------------------------------------------- training store
STOPWORDS = {"the", "a", "an", "of", "in", "on", "for", "to", "is", "are", "was", "were", "by", "with",
             "and", "or", "what", "which", "who", "how", "many", "much", "show", "me", "all", "each",
             "do", "does", "we", "our", "have", "has", "at", "from", "per"}


def _tokens(text: str) -> Counter:
    words = re.findall(r"[a-z0-9_]+", text.lower())
    return Counter(w for w in words if w not in STOPWORDS)


def _similarity(a: Counter, b: Counter) -> float:
    shared = sum(a[w] * b[w] for w in a if w in b)
    norm = math.sqrt(sum(v * v for v in a.values())) * math.sqrt(sum(v * v for v in b.values()))
    return shared / norm if norm else 0.0


class SimpleVectorStore(VannaBase):
    """Vanna storage methods, kept in a JSON file."""

    def __init__(self, config=None):
        VannaBase.__init__(self, config=config)
        config = config or {}
        self.store_path = Path(config.get("store_path", DEFAULT_STORE))
        self.n_results = config.get("n_results", 3)
        self.items: List[dict] = []
        if self.store_path.exists():
            self.items = json.loads(self.store_path.read_text(encoding="utf-8"))

    def _save(self):
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        self.store_path.write_text(json.dumps(self.items, indent=1), encoding="utf-8")

    def _add(self, kind: str, question: Optional[str], content: str) -> str:
        item_id = hashlib.md5(f"{kind}|{question}|{content}".encode()).hexdigest() + "-" + kind
        if not any(i["id"] == item_id for i in self.items):    # same item twice is stored once
            self.items.append({"id": item_id, "type": kind, "question": question, "content": content})
            self._save()
        return item_id

    def add_ddl(self, ddl: str, **kwargs) -> str:
        return self._add("ddl", None, ddl)

    def add_documentation(self, documentation: str, **kwargs) -> str:
        return self._add("documentation", None, documentation)

    def add_question_sql(self, question: str, sql: str, **kwargs) -> str:
        return self._add("sql", question, sql)

    def get_related_ddl(self, question: str, **kwargs) -> list:
        return [i["content"] for i in self.items if i["type"] == "ddl"]          # the schema is small, send all

    def get_related_documentation(self, question: str, **kwargs) -> list:
        return [i["content"] for i in self.items if i["type"] == "documentation"]

    def get_similar_question_sql(self, question: str, **kwargs) -> list:
        wanted = _tokens(question)
        pairs = [i for i in self.items if i["type"] == "sql"]
        pairs.sort(key=lambda i: _similarity(wanted, _tokens(i["question"])), reverse=True)
        return [{"question": i["question"], "sql": i["content"]} for i in pairs[: self.n_results]]

    def get_training_data(self, **kwargs) -> pd.DataFrame:
        return pd.DataFrame(
            [{"id": i["id"], "training_data_type": i["type"], "question": i["question"], "content": i["content"]}
             for i in self.items],
            columns=["id", "training_data_type", "question", "content"])

    def remove_training_data(self, id: str, **kwargs) -> bool:
        before = len(self.items)
        self.items = [i for i in self.items if i["id"] != id]
        self._save()
        return len(self.items) < before

    def generate_embedding(self, data: str, **kwargs) -> List[float]:
        return []                                                                 # not used by this store


# --------------------------------------------------------------------------- chat model
class GeminiChat(VannaBase):
    """Sends Vanna's prompt to Gemini. Messages are plain dicts: {"role": ..., "content": ...}."""

    def __init__(self, config=None):
        VannaBase.__init__(self, config=config)
        config = config or {}
        self.api_key = config.get("api_key") or os.getenv("GEMINI_API_KEY")
        self.model = config.get("model", DEFAULT_MODEL)
        self.temperature = config.get("temperature", 0)           # 0 = as repeatable as possible

    def system_message(self, message: str) -> Any:
        return {"role": "system", "content": message}

    def user_message(self, message: str) -> Any:
        return {"role": "user", "content": message}

    def assistant_message(self, message: str) -> Any:
        return {"role": "assistant", "content": message}

    def submit_prompt(self, prompt, **kwargs) -> str:
        if not self.api_key:
            raise RuntimeError("GEMINI_API_KEY is not set")
        system = "\n\n".join(m["content"] for m in prompt if m["role"] == "system")
        contents = [{"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": m["content"]}]}
                    for m in prompt if m["role"] != "system"]
        payload = {"contents": contents, "generationConfig": {"temperature": self.temperature}}
        if system:
            payload["system_instruction"] = {"parts": [{"text": system}]}

        response = requests.post(GEMINI_URL.format(model=self.model), json=payload, timeout=60,
                                 headers={"x-goog-api-key": self.api_key})
        if response.status_code != 200:
            raise RuntimeError(f"Gemini returned HTTP {response.status_code}: {response.text[:300]}".replace(self.api_key, "***"))
        parts = (response.json().get("candidates") or [{}])[0].get("content", {}).get("parts", [])
        text = "".join(p.get("text", "") for p in parts)
        if not text:
            raise RuntimeError("Gemini returned no text (the answer may have been blocked)")
        return text


class CrmVanna(SimpleVectorStore, GeminiChat):
    def __init__(self, config=None):
        SimpleVectorStore.__init__(self, config=config)
        GeminiChat.__init__(self, config=config)

    def log(self, message, title="Info"):
        pass   # Vanna prints whole prompts by default; keep the notebook and server logs quiet


def build_analyst(db_path=DEFAULT_DB, store_path=DEFAULT_STORE, api_key=None, model=DEFAULT_MODEL) -> CrmVanna:
    """Create the Vanna object and connect it to the SQLite database."""
    analyst = CrmVanna(config={"store_path": str(store_path), "api_key": api_key, "model": model})
    analyst.connect_to_sqlite(str(db_path))
    return analyst


# --------------------------------------------------------------------------- safety
BLOCKED_WORDS = re.compile(
    r"\b(insert|update|delete|drop|alter|create|attach|detach|pragma|vacuum|truncate|reindex)\b", re.I)


class UnsafeSQL(ValueError):
    """The model produced something other than a single read-only SELECT."""


def check_sql_is_safe(sql: str) -> str:
    """Return the cleaned SQL, or raise UnsafeSQL."""
    if not sql or not sql.strip():
        raise UnsafeSQL("No SQL was produced")
    statements = [s for s in sqlparse.split(sql) if s.strip().strip(";").strip()]
    if len(statements) != 1:
        raise UnsafeSQL("Only one SQL statement is allowed")
    statement = statements[0].strip().rstrip(";").strip()
    if sqlparse.parse(statement)[0].get_type() != "SELECT":
        raise UnsafeSQL("Only SELECT queries are allowed")
    without_text = re.sub(r"'(?:[^']|'')*'", "''", statement)        # ignore words inside quoted text
    found = BLOCKED_WORDS.search(without_text)
    if found:
        raise UnsafeSQL(f"The query contains a blocked word: {found.group(0).upper()}")
    return statement


def run_readonly(db_path, sql: str, max_rows: int = MAX_ROWS, seconds: float = QUERY_SECONDS):
    """Run a SELECT on a read-only connection. Returns (columns, rows, truncated)."""
    conn = sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True)
    try:
        conn.execute("PRAGMA query_only = ON")
        started = time.time()
        conn.set_progress_handler(lambda: 1 if time.time() - started > seconds else 0, 10_000)
        cursor = conn.execute(sql)
        columns = [c[0] for c in cursor.description or []]
        rows = cursor.fetchmany(max_rows + 1)
        return columns, [list(r) for r in rows[:max_rows]], len(rows) > max_rows
    finally:
        conn.close()


# --------------------------------------------------------------------------- the API
class AskRequest(BaseModel):
    question: str = Field(min_length=3, max_length=500, examples=["How many customers are there in each state?"])


class AskResponse(BaseModel):
    question: str
    sql: Optional[str] = None
    columns: List[str] = []
    rows: List[List[Any]] = []
    row_count: int = 0
    truncated: bool = False
    error: Optional[str] = None


def create_app(analyst, db_path=DEFAULT_DB) -> FastAPI:
    app = FastAPI(title="CIA SQL Analyst")

    def reply(status: int, **fields) -> JSONResponse:
        return JSONResponse(status_code=status, content=AskResponse(**fields).model_dump())

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.post("/cia/sql-analyst", response_model=AskResponse)
    def sql_analyst(request: AskRequest):
        question = request.question.strip()
        try:
            raw_sql = analyst.generate_sql(question)
        except Exception as exc:                                    # model or network problem
            return reply(502, question=question, error=f"Could not generate SQL: {type(exc).__name__}: {exc}")
        try:
            sql = check_sql_is_safe(raw_sql)
        except UnsafeSQL as exc:
            return reply(400, question=question, sql=raw_sql, error=f"Blocked: {exc}")
        try:
            columns, rows, truncated = run_readonly(db_path, sql)
        except Exception as exc:                                    # wrong column name, timeout, ...
            return reply(400, question=question, sql=sql, error=f"SQL failed: {type(exc).__name__}: {exc}")
        return reply(200, question=question, sql=sql, columns=columns, rows=rows,
                     row_count=len(rows), truncated=truncated)

    return app


if __name__ == "__main__":
    import uvicorn

    if not DEFAULT_DB.exists() or not DEFAULT_STORE.exists():
        raise SystemExit("Run the notebook first: it creates data/crm.db and trains data/vanna_store.json")
    uvicorn.run(create_app(build_analyst()), host="127.0.0.1", port=8000)

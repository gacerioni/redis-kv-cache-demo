"""Local HTTP API for the Redis KV cache demo."""

from asyncio import to_thread
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from multiprocessing import get_context
from multiprocessing.connection import Connection
from multiprocessing.process import BaseProcess
from pathlib import Path
from threading import Lock
from typing import Literal
from uuid import uuid4

import json
import os

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, model_validator
from redis import RedisError

from inference import (
    CONTEXT_SECTIONS,
    HANDOFF_QUESTION,
    MODEL,
    MODEL_REVISION,
    NEW_EVIDENCE,
    TRIAGE_QUESTION,
    cache_key,
    redis_client,
    redis_target,
    worker_main,
)


PUBLIC = Path(__file__).resolve().parent / "public"
STARTUP_TIMEOUT_SECONDS = 600


@dataclass
class Worker:
    process: BaseProcess
    connection: Connection
    lock: Lock = field(default_factory=Lock)
    details: dict = field(default_factory=dict)

    def close(self):
        if self.process.is_alive():
            try:
                self.connection.send(None)
            except (EOFError, OSError):
                pass
            self.process.join(2)
        if self.process.is_alive():
            self.process.terminate()
            self.process.join(3)
        self.connection.close()


def start_workers(redis_url, workers):
    context = get_context("spawn")
    for name in ("A", "B"):
        parent, child = context.Pipe()
        process = context.Process(name=f"kv-worker-{name}", target=worker_main, args=(child, name, redis_url))
        process.start()
        child.close()
        workers[name] = Worker(process, parent)

    for name, worker in workers.items():
        if not worker.connection.poll(STARTUP_TIMEOUT_SECONDS):
            raise RuntimeError(f"O worker {name} não ficou pronto no tempo esperado.")
        details = worker.connection.recv()
        if details["type"] != "ready":
            raise RuntimeError(details["message"])
        worker.details = details


@asynccontextmanager
async def lifespan(app):
    url = os.environ.get("REDIS_URL", "redis://127.0.0.1:6379/0")
    app.state.redis_url = url
    app.state.redis = redis_client(url)
    app.state.namespace = uuid4().hex[:12]
    app.state.workers = {}
    try:
        await to_thread(start_workers, url, app.state.workers)
        yield
    finally:
        for worker in app.state.workers.values():
            worker.close()
        app.state.redis.close()


app = FastAPI(title="Redis KV Cache Lab", lifespan=lifespan)


class Generation(BaseModel):
    step: Literal["triage", "handoff"]
    mode: Literal["off", "redis"] = "redis"
    previous_answer: str | None = Field(default=None, max_length=1200)
    max_tokens: int = Field(default=64, ge=8, le=100)

    @model_validator(mode="after")
    def validate_handoff(self):
        if self.step == "handoff":
            if self.previous_answer is None or not self.previous_answer.strip():
                raise ValueError("A passagem requer a resposta da triagem.")
            if "<|im_start|>" in self.previous_answer or "<|im_end|>" in self.previous_answer:
                raise ValueError("A resposta da triagem contém delimitadores de conversa.")
        return self


@app.get("/api/status")
def status():
    try:
        connected = bool(app.state.redis.ping())
    except RedisError:
        connected = False
    workers = app.state.workers
    return {
        "model": MODEL,
        "model_revision": MODEL_REVISION,
        "redis_connected": connected,
        "redis_target": redis_target(app.state.redis_url),
        "prefix_tokens": workers["A"].details["prefix_tokens"],
        "context_sections": [{"label": label, "excerpt": excerpt} for label, excerpt in CONTEXT_SECTIONS],
        "scenario": {
            "triage_question": TRIAGE_QUESTION,
            "handoff_question": HANDOFF_QUESTION,
            "new_evidence": NEW_EVIDENCE,
        },
        "worker_type": "Processos PyTorch CPU independentes",
        "workers": {name: worker.details["pid"] for name, worker in workers.items()},
    }


def line(event):
    return json.dumps(event, ensure_ascii=False) + "\n"


def exchange(worker, request):
    with worker.lock:
        try:
            worker.connection.send({**request, "namespace": app.state.namespace})
        except (EOFError, OSError):
            yield line({"type": "error", "message": "O processo de inferência se encerrou."})
            return
        finished = False
        try:
            while not finished:
                if not worker.connection.poll(60):
                    yield line({"type": "error", "message": "O worker demorou para responder."})
                    return
                event = worker.connection.recv()
                finished = event["type"] in ("done", "error")
                yield line(event)
        except (EOFError, OSError):
            yield line({"type": "error", "message": "O processo de inferência se encerrou."})
        finally:
            # Drain an interrupted HTTP stream before another request uses this pipe.
            while not finished and worker.connection.poll(12):
                try:
                    finished = worker.connection.recv()["type"] in ("done", "error")
                except (EOFError, OSError):
                    break


@app.post("/api/generate")
def generate(request: Generation):
    worker = app.state.workers["A" if request.step == "triage" else "B"]
    return StreamingResponse(
        exchange(worker, request.model_dump()),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@app.post("/api/reset")
def reset():
    workers = tuple(app.state.workers.values())
    with workers[0].lock:
        with workers[1].lock:
            old_namespace = app.state.namespace
            app.state.namespace = uuid4().hex[:12]
            key = cache_key(old_namespace, workers[0].details["fingerprint"])
            try:
                app.state.redis.unlink(key)
            except RedisError:
                pass  # The previous namespace is unreachable and its keys expire.
    return {"ok": True}


@app.get("/")
def home():
    index = PUBLIC / "index.html"
    if not index.exists():
        raise HTTPException(status_code=404, detail="Interface ainda indisponível.")
    return FileResponse(index)


app.mount("/static", StaticFiles(directory=PUBLIC, check_dir=False), name="static")

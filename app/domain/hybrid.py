"""One process-wide public knowledge index. Never store vectors on local disk."""

import os, hashlib, json, logging, threading, time, re
from pathlib import Path
from urllib.parse import urlsplit
from collections import defaultdict
from dotenv import dotenv_values
import httpx
from qdrant_client import QdrantClient, models
from app.domain.ranking import read_docs, Lexical, scrub, doc_text, rank

MODEL = "qwen3-embedding:0.6b"
ENDPOINT = "http://127.0.0.1:11434/api/embed"
log = logging.getLogger("uvicorn.error")


def options(test=False):
    if test:
        return "", ""
    cfg = dotenv_values(Path(__file__).resolve().parents[2] / ".env", interpolate=False)
    return tuple(
        (os.environ.get(k) or cfg.get(k) or "").strip()
        for k in ("QDRANT_URL", "QDRANT_API_KEY")
    )


def client_for(url, key):
    if not url and not key:
        return QdrantClient(":memory:")
    parsed = urlsplit(url)
    if not (
        key
        and parsed.scheme == "https"
        and not parsed.username
        and not parsed.password
        and re.fullmatch(r"[a-z0-9.-]+\.cloud\.qdrant\.io", parsed.hostname or "")
        and parsed.port in (None, 443, 6333)
        and parsed.path in ("", "/")
        and not parsed.query
        and not parsed.fragment
    ):
        raise ValueError("Invalid Qdrant Cloud configuration")
    return QdrantClient(
        url=url.rstrip("/"),
        api_key=key,
        port=parsed.port or 6333,
        timeout=4,
        check_compatibility=False,
    )


def embed(texts, query=False):
    if query:
        texts = [
            "Instruct: Given a customer question, retrieve relevant retail products or after-sales policies.\nQuery: "
            + x
            for x in texts
        ]
    res = httpx.post(
        ENDPOINT,
        json={
            "model": MODEL,
            "input": texts,
            "keep_alive": "20m",
            "options": {"num_ctx": 2048},
        },
        timeout=4 if query else 90,
        trust_env=False,
    )
    res.raise_for_status()
    vectors = res.json()["embeddings"]
    if (
        len(vectors) != len(texts)
        or not vectors[0]
        or any(len(v) != len(vectors[0]) for v in vectors)
    ):
        raise ValueError("Invalid embedding response")
    return vectors


class Knowledge:
    def __init__(self, docs, config=("", ""), encoder=embed):
        self.docs = sorted(docs, key=lambda r: (r["scope"], r["id"]))
        self.groups = defaultdict(list)
        for r in self.docs:
            self.groups[r["scope"]].append(r)
        self.lexical = {k: Lexical(v) for k, v in self.groups.items()}
        self.config = config
        self.mode = "cloud" if any(config) else "memory"
        self.encoder = encoder
        self.ready = None
        self.error = None
        self.failed_at = 0.0
        self.lock = threading.Lock()
        self.started = 0.0
        self.progress = 0
        self.dim = 0
        self.worker = None
        self.stopped = threading.Event()
        self.indexing = False
        self.query_error = None
        self.elapsed = 0
        self.texts = [doc_text(r) for r in self.docs]
        material = [(r["scope"], r["id"], s) for r, s in zip(self.docs, self.texts)]
        digest = hashlib.sha256(
            json.dumps([MODEL, material], ensure_ascii=False).encode()
        ).hexdigest()
        self.name = "commerce_v1_" + digest[:16]

    def start(self):
        with self.lock:
            if self.ready or self.indexing or self.stopped.is_set():
                return
            self.progress = 0
            self.indexing = True
            self.error = None
            self.started = time.monotonic()
            self.worker = threading.Thread(
                target=self.build, daemon=True, name="commerce-index"
            )
            self.worker.start()

    def build(self):
        client = None
        phase = "config"
        try:
            client = client_for(*self.config)
            phase = "embedding"
            first = self.encoder(self.texts[:1])
            self.dim = len(first[0])
            phase = "vector"
            if not client.collection_exists(self.name):
                client.create_collection(
                    self.name,
                    vectors_config=models.VectorParams(
                        size=self.dim, distance=models.Distance.COSINE
                    ),
                )
            if self.mode == "cloud":
                client.create_payload_index(
                    self.name,
                    field_name="scope",
                    field_schema=models.PayloadSchemaType.KEYWORD,
                    wait=True,
                )
            if client.count(self.name, exact=True).count != len(self.docs):
                for i in range(0, len(self.docs), 24):
                    if self.stopped.is_set():
                        return
                    phase = "embedding"
                    vectors = self.encoder(self.texts[i : i + 24])
                    phase = "vector"
                    # Only numerical IDs, partition tags and embeddings go to Qdrant.
                    points = [
                        models.PointStruct(
                            id=j, vector=v, payload={"scope": self.docs[j]["scope"]}
                        )
                        for j, v in enumerate(vectors, i)
                    ]
                    client.upsert(self.name, points=points, wait=True)
                    self.progress = i + len(points)
            for scope, group in self.groups.items():
                if client.count(
                    self.name, count_filter=self.filter(scope), exact=True
                ).count != len(group):
                    raise ValueError("Invalid partition size")
            self.progress = len(self.docs)
            self.elapsed = round(time.monotonic() - self.started, 2)
            with self.lock:
                if not self.stopped.is_set():
                    self.ready = client
                    client = None
            log.info(
                "Qdrant %s ready, %s documents, %ss",
                self.mode,
                self.progress,
                self.elapsed,
            )
        except Exception as exc:
            self.error = phase
            self.failed_at = time.monotonic()
            log.warning(
                "Vector indexing failed during %s (%s), BM25 remains active",
                phase,
                type(exc).__name__,
            )
        finally:
            self.indexing = False
            if client is not None:
                client.close()

    def close(self):
        self.stopped.set()
        with self.lock:
            if self.ready:
                self.ready.close()
            self.ready = None

    @staticmethod
    def filter(scope):
        return models.Filter(
            must=[
                models.FieldCondition(key="scope", match=models.MatchValue(value=scope))
            ]
        )

    def status(self):
        return dict(
            storage=self.mode,
            engine="Qdrant",
            model=MODEL,
            ready=self.ready is not None,
            indexing=self.indexing,
            progress=self.progress,
            dimensions=self.dim,
            total=len(self.docs),
            groups={k: len(v) for k, v in self.groups.items()},
            seconds=self.elapsed,
            error=self.error or self.query_error,
        )

    def search(self, text, scope, limit=5):
        if scope not in self.lexical:
            raise ValueError("Unknown partition")
        if self.error and time.monotonic() - self.failed_at > 60:
            self.start()
        rows = self.groups[scope]
        query = scrub(text)
        if not text.strip():
            return rows[:limit], {"mode": "browse", "scope": scope}
        if not query:
            return [], {"mode": "empty", "scope": scope}
        t = time.monotonic()
        sparse = self.lexical[scope].search(query)
        dense = []
        reason = self.error or "indexing"
        client = self.ready
        if client is not None:
            try:
                reason = "embedding"
                vector = self.encoder([query], query=True)[0]
                reason = "vector"
                hits = client.query_points(
                    self.name,
                    query=vector,
                    query_filter=self.filter(scope),
                    limit=min(32, len(rows)),
                    with_payload=False,
                    with_vectors=False,
                ).points
                for hit in hits:
                    r = self.docs[hit.id]
                    if r["scope"] != scope:
                        raise ValueError("Partition mismatch")
                    if hit.score >= 0.3:
                        dense.append(r["id"])
                self.query_error = None
                reason = None
            except Exception as exc:
                dense = []
                self.query_error = reason
                log.warning("Dense search unavailable (%s)", type(exc).__name__)
        ranked = rank(rows, query, sparse, dense, limit)
        meta = dict(
            mode="hybrid" if reason is None else "bm25",
            scope=scope,
            storage=self.mode,
            reason=reason,
            lexical=len(sparse),
            dense=len(dense),
            ms=round((time.monotonic() - t) * 1000),
        )
        return ranked, meta


def create_index(db, test):
    kb = Knowledge(read_docs(db), options(test))
    kb.start()
    return kb

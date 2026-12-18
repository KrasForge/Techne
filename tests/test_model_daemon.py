"""MODEL-02: unified local embedding and classifier daemon."""

import asyncio
import struct

import httpx
import pytest

from techne.contract import ContractError
from techne.weights.clients import DaemonClient, ModuloSemanticSearch, NoesisIngest, extractor_diff
from techne.weights.daemon import Daemon, ModelPool, serve
from techne.weights.registry import Registry

from asgi_server import serving
from model_fixtures import write_head

STANCE = {"support": ["supports", "confirms", "backs"], "oppose": ["refutes", "contradicts", "rejects"],
          "neutral": ["mentions", "notes"]}
DOCS = {"d1": "inflation rose sharply in the euro area", "d2": "the vaccine trial enrolled ten thousand people",
        "d3": "central banks raised interest rates again", "d4": "a new species of frog was described"}
TEXT = ("The report confirms that the new tariff raised prices. Analysts expect growth to slow. "
        "Officials say the study contradicts earlier health findings. Weather was mild on Tuesday.")


def registry(tmp_path):
    root = tmp_path / "models"
    write_head(root, "embed-v1", "embedding", seed=1)
    write_head(root, "embed-modulo-alias", "embedding", seed=1, weight_name="embed-v1-copy.f32")  # same weights
    write_head(root, "claims-v1", "classifier", labels=("claim", "not_claim"), floor=0.6,
               keywords={"claim": ["confirms", "contradicts", "raised", "says", "expect"], "not_claim": ["weather"]})
    write_head(root, "stance-v1", "classifier", labels=("support", "oppose", "neutral"), keywords=STANCE, seed=2)
    write_head(root, "frame-v1", "classifier", labels=("economic", "health", "security"), seed=3,
               keywords={"economic": ["tariff", "prices", "growth"], "health": ["health", "study"]})
    return root


def run_with_daemon(tmp_path, root, scenario):
    pool = ModelPool(Registry.open(root))
    socket = str(tmp_path / "daemon.sock")

    async def go():
        async with serving(Daemon(pool), uds=socket):
            client = DaemonClient(uds=socket)
            try:
                return await scenario(client)
            finally:
                await client.aclose()
    return pool, asyncio.run(go())


def test_modulo_search_and_noesis_ingest_share_one_daemon_and_one_copy_of_each_model(tmp_path):
    root = registry(tmp_path)

    async def scenario(client):
        modulo = ModuloSemanticSearch(client, "embed-modulo-alias")
        await modulo.index(DOCS)
        hits = await modulo.search("interest rates and inflation", k=2)
        noesis = NoesisIngest(client, "claims-v1", "stance-v1", "frame-v1")
        noesis_embed = await client.embed("embed-v1", [DOCS["d1"]])       # Noesis's own embedding alias
        return hits, await noesis.ingest("doc-1", TEXT), noesis_embed, modulo
    pool, (hits, records, noesis_embed, modulo) = run_with_daemon(tmp_path, root, scenario)
    assert {doc for doc, _ in hits} <= set(DOCS) and len(hits) == 2
    assert noesis_embed["results"][0]["vector"] == modulo.entries["d1"][0]          # identical bytes, one matrix
    # One resident copy per distinct weight digest: the two embedding ids share one load.
    assert pool.loads == 4 and len(pool.heads) == 4
    assert pool.resident_bytes == sum(h.resident_bytes for h in pool.heads.values())
    claims = [r for r in records if r["extractors"]["claim"]["label"] == "claim"]
    assert [r["sentence"][:14] for r in claims] == ["The report con", "Analysts expec", "Officials say "]
    first = claims[0]["extractors"]
    assert first["stance"]["label"] == "support" and first["frame"]["label"] == "economic"
    assert claims[2]["extractors"]["stance"]["label"] == "oppose"
    for meta in first.values():
        assert set(meta) >= {"model_id", "weight_sha256", "prediction_mode", "calibrated_confidence", "abstained"}
    weather = next(r for r in records if r["sentence"].startswith("Weather"))
    assert weather["extractors"]["claim"]["label"] == "not_claim" and "stance" not in weather["extractors"]
    neutral = claims[1]["extractors"]["stance"]          # no stance keyword: below the floor -> abstain
    assert neutral["abstained"] is True and neutral["label"] is None and neutral["calibrated_confidence"] < 0.5


def test_missing_specialist_weights_degrade_explicitly(tmp_path):
    root = registry(tmp_path)
    (root / "frame-v1.f32").unlink()

    async def scenario(client):
        models = (await client.http.get("/v1/models")).json()["models"]
        return models, await NoesisIngest(client, "claims-v1", "stance-v1", "frame-v1").ingest("doc-1", TEXT)
    _, (models, records) = run_with_daemon(tmp_path, root, scenario)
    assert {m["model_id"]: m["status"] for m in models}["frame-v1"] == "degraded"
    frame = next(r for r in records if "frame" in r["extractors"])["extractors"]["frame"]
    assert frame == {**frame, "degraded": True, "degraded_reason": "classifier_unavailable", "label": None,
                     "abstained": True}


def test_a_classifier_upgrade_produces_a_deterministic_extractor_diff(tmp_path):
    root = registry(tmp_path)
    write_head(root, "stance-v2", "classifier", labels=("support", "oppose", "neutral"), seed=9,
               keywords={**STANCE, "neutral": ["mentions", "notes", "expect"]})

    def ingest(stance):
        async def scenario(client):
            return await NoesisIngest(client, "claims-v1", stance, "frame-v1").ingest("doc-1", TEXT)
        return run_with_daemon(tmp_path, root, scenario)[1]
    before, after = ingest("stance-v1"), ingest("stance-v2")
    diff = extractor_diff(before, after)
    assert diff == extractor_diff(ingest("stance-v1"), ingest("stance-v2"))        # deterministic
    assert {c["extractor"] for c in diff["changes"]} == {"stance"}
    assert diff["rebuild"] == ["doc-1#s0", "doc-1#s1", "doc-1#s2"]
    analysts = next(c for c in diff["changes"] if c["record_id"] == "doc-1#s1")
    assert analysts["before"]["label"] is None and analysts["after"]["label"] == "neutral"
    assert {"model_id", "weight_sha256"} <= set(analysts["fields"])


def test_vectors_and_logits_are_bit_identical_across_runs_and_fresh_pools(tmp_path):
    root = registry(tmp_path)
    texts = list(DOCS.values()) + [TEXT]

    def snapshot():
        daemon = Daemon(ModelPool(Registry.open(root)))
        vectors = daemon.handle("embed", {"model": "embed-v1", "inputs": texts})["results"]
        labels = daemon.handle("classify", {"model": "stance-v1", "inputs": texts})["results"]
        packed = b"".join(struct.pack(f"<{len(r['vector'])}d", *r["vector"]) for r in vectors)
        return packed, [r["logits"] for r in labels], [r["calibrated_confidence"] for r in labels]
    first = snapshot()
    for _ in range(3):
        assert snapshot() == first


def test_the_http_listener_requires_a_bearer_token(tmp_path):
    root = registry(tmp_path)
    app = Daemon(ModelPool(Registry.open(root)), bearer="s3cret")

    async def go():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://d") as anonymous:
            denied = await anonymous.post("/v1/embed", json={"model": "embed-v1", "inputs": ["x"]})
        client = DaemonClient(bearer="s3cret", transport=httpx.ASGITransport(app=app))
        allowed = await client.embed("embed-v1", ["x"])
        await client.aclose()
        return denied.status_code, allowed["status"]
    assert asyncio.run(go()) == (401, "ok")
    with pytest.raises(ContractError) as caught:
        asyncio.run(serve(Registry.open(root), port=0))
    assert caught.value.code == "unauthenticated_listener"

"""CAPTURE-03: local transcription, diarization and layout-aware extraction."""

import json
from pathlib import Path


from techne.capture import extract
from techne.capture.archive import Archive
from techne.capture.extract import AudioPipeline, SpectralDiarizer, extract_keyframes, extract_pdf
from techne.capture.locator import parse
from techne.weights.daemon import Daemon, ModelPool
from techne.weights.registry import Registry

from capture_fixtures import DIALOGUE, NoisyTranscriber, ToneTranscriber, dialogue_wav, paper_pdf
from model_fixtures import write_head

GOLD = json.loads((Path(__file__).parent / "fixtures" / "paper_gold.json").read_text())
AT = "2026-12-18T09:30:00Z"


def test_a_two_column_paper_with_a_table_and_an_equation_matches_the_gold_layout(tmp_path):
    archive = Archive(tmp_path)
    capture = archive.ingest(paper_pdf(), "application/pdf", AT, "file:///papers/tariffs.pdf", "privacy-v3")
    items = extract_pdf(archive, capture)
    got = [{"kind": i["kind"], "page": i["page"], "text": i["payload"].get("text")} for i in items]
    assert got == [{"kind": g["kind"], "page": g["page"], "text": g["text"]} for g in GOLD]
    for item, gold in zip(items, GOLD):
        assert all(abs(a - b) <= 2.0 for a, b in zip(item["locator"]["bbox"], gold["bbox"])), (item, gold)
        assert item["locator"]["kind"] == "pdf_bbox" and item["locator"]["capture_sha256"] == capture.sha256
    cells = [i["payload"] for i in items if i["kind"] == "table_cell"]
    assert [(c["row"], c["column"], c["text"]) for c in cells[:3]] == [(0, 0, "Port"), (0, 1, "Tariff"), (0, 2, "Price")]
    scanned = items[-1]
    assert scanned["kind"] == "page" and scanned["page"] == 3
    assert scanned["payload"] == {"text": None, "degraded_extraction": "no_text_layer"}     # flagged, not dropped
    assert archive.verify() == []                                    # every locator resolves inside the PDF
    assert {d["extractor_version"] for d in archive.derived(capture.capture_id)} == {"pdf-layout-v2"}


class LowConfidenceOCR:
    def recognize(self, pdf, page):
        return "Figure 3: s?mpl3 t3xt", 0.42


def test_low_confidence_ocr_and_paragraph_annotations_are_explicit(tmp_path):
    write_head(tmp_path / "models", "claims-v1", "classifier", labels=("claim", "not_claim"), floor=0.55,
               keywords={"claim": ["averages", "estimate", "show"], "not_claim": ["ports", "use"]})
    daemon = Daemon(ModelPool(Registry.open(tmp_path / "models")))

    def annotate(texts):        # MODEL-02 claim detection on every extracted paragraph
        return daemon.handle("classify", {"model": "claims-v1", "inputs": texts})["results"]
    archive = Archive(tmp_path / "archive")
    capture = archive.ingest(paper_pdf(), "application/pdf", AT, "file:///papers/tariffs.pdf", "privacy-v3")
    items = extract_pdf(archive, capture, ocr=LowConfidenceOCR(), annotate=annotate)
    assert items[-1]["payload"] == {"text": "Figure 3: s?mpl3 t3xt", "ocr_confidence": 0.42,
                                    "degraded_extraction": "ocr_low_confidence"}
    results = next(i for i in items if i["payload"].get("text", "").startswith("Estimated"))["payload"]["annotation"]
    assert results["label"] == "claim" and results["model_id"] == "claims-v1" and len(results["weight_sha256"]) == 64


def test_two_speakers_get_millisecond_spans_whose_clips_decode_to_the_spoken_phrase(tmp_path):
    archive = Archive(tmp_path)
    capture = archive.ingest(dialogue_wav(), "audio/wav", AT, "device:meeting-room", "privacy-v3")
    transcriber = ToneTranscriber()
    segments = AudioPipeline(SpectralDiarizer(), transcriber).run(archive, capture)
    assert [s["payload"]["text"] for s in segments] == [text for _, text, _ in DIALOGUE]
    assert [s["payload"]["speaker"] for s in segments] == ["S1", "S2", "S2", "S1"]
    assert [(s["locator"]["start_ms"], s["locator"]["end_ms"]) for s in segments] == \
        [(start, start + 50 * len(text)) for _, text, start in DIALOGUE]
    for segment, (_, phrase, _) in zip(segments, DIALOGUE):
        clip = archive.resolve(parse(segment["locator"]))                       # clip the raw audio by locator.v1
        import struct
        samples = list(struct.unpack(f"<{len(clip['bytes']) // 2}h", clip["bytes"]))
        assert transcriber.transcribe(samples, clip["rate"])[0] == phrase
    assert archive.verify() == []


def test_missing_models_flag_every_segment_instead_of_dropping_or_inventing_text(tmp_path, monkeypatch):
    archive = Archive(tmp_path)
    capture = archive.ingest(dialogue_wav(), "audio/wav", AT, "device:meeting-room", "privacy-v3")
    bare = AudioPipeline().run(archive, capture)
    assert len(bare) == len(DIALOGUE)
    assert all(s["payload"] == {"speaker": None, "text": None,
                                "degraded_extraction": "diarization_model_missing,asr_unavailable"} for s in bare)
    unsure = AudioPipeline(SpectralDiarizer(), NoisyTranscriber()).run(archive, capture)
    assert all(s["payload"]["degraded_extraction"] == "asr_low_confidence" for s in unsure)
    whisper = extract.WhisperCppTranscriber(tmp_path / "missing-model.bin", binary="whisper-cli-absent")
    flagged = AudioPipeline(SpectralDiarizer(), whisper).run(archive, capture)
    assert all(s["payload"]["degraded_extraction"] == "asr_unavailable" for s in flagged)

    monkeypatch.setattr(extract.shutil, "which", lambda name: None)
    video = archive.ingest(b"\x00\x00\x00\x18ftypmp42fake", "video/mp4", AT, "device:screen", "privacy-v3")
    [item] = extract_keyframes(archive, video)
    assert item["payload"] == {"degraded_extraction": "keyframe_extractor_unavailable"}

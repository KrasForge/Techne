"""Raw media fixtures for the capture plane."""

import io
import math
import struct
import wave

from techne.pdf import PDFWriter


def wav(seconds=1.0, rate=16000, tones=((0.0, 1.0, 440.0),)):
    """Mono 16-bit PCM; each tone is (start_s, end_s, hz). Silence elsewhere."""
    frames = int(seconds * rate)
    samples = [0] * frames
    for start, end, hz in tones:
        for i in range(int(start * rate), min(int(end * rate), frames)):
            samples[i] = int(12000 * math.sin(2 * math.pi * hz * i / rate))
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(rate)
        writer.writeframes(struct.pack(f"<{frames}h", *samples))
    return buffer.getvalue()


def simple_pdf(pages=2):
    writer = PDFWriter()
    for number in range(pages):
        page = writer.page()
        page.text(72, 720, f"Page {number + 1} heading", "F2", 14)
        page.text(72, 690, "A paragraph of body text on this page.")
    return writer.to_bytes()


# --- CAPTURE-03: a two-column academic paper (spec -> PDF) ------------------------------------------
PAPER = [
    [("F2", 16, 72, 740, "Tariffs and Prices: Evidence from Twelve Ports"),
     ("F1", 10, 72, 716, "Abstract. We estimate pass-through of port tariffs into retail prices across twelve ports."),
     ("F1", 10, 72, 704, "Pass-through is incomplete and heterogeneous, with larger effects for perishable goods."),
     ("F2", 11, 72, 670, "1 Introduction"),
     ("F1", 10, 72, 655, "Ports differ in tariff schedules and in"),
     ("F1", 10, 72, 643, "the composition of goods they handle."),
     ("F1", 10, 72, 631, "We use twelve ports over ten years."),
     ("F1", 10, 72, 605, "Port"), ("F1", 10, 130, 605, "Tariff"), ("F1", 10, 190, 605, "Price"),
     ("F1", 10, 72, 593, "Kiel"), ("F1", 10, 130, 593, "4.0"), ("F1", 10, 190, 593, "2.1"),
     ("F1", 10, 72, 581, "Riga"), ("F1", 10, 130, 581, "6.5"), ("F1", 10, 190, 581, "3.3"),
     ("F2", 11, 320, 670, "2 Model"),
     ("F1", 10, 320, 655, "Retail prices follow a linear rule in"),
     ("F1", 10, 320, 643, "the tariff with a port fixed effect:"),
     ("F3", 10, 320, 623, "p = a + b * t + u"),
     ("F1", 10, 320, 603, "where b measures pass-through and u"),
     ("F1", 10, 320, 591, "is an idiosyncratic shock.")],
    [("F2", 11, 72, 740, "3 Results"),
     ("F1", 10, 72, 725, "Estimated pass-through averages 0.42"),
     ("F1", 10, 72, 713, "with a standard error of 0.05."),
     ("F2", 11, 320, 740, "4 Discussion"),
     ("F1", 10, 320, 725, "Perishables show the largest effects,"),
     ("F1", 10, 320, 713, "consistent with storage costs.")],
    [],   # a scanned page: no text layer at all
]


def paper_pdf():
    writer = PDFWriter()
    for runs in PAPER:
        page = writer.page()
        for font, size, x, y, text in runs:
            page.text(x, y, text, font, size)
    return writer.to_bytes()


# --- CAPTURE-03: tone-coded two-speaker "speech" -----------------------------------------------------
ALPHABET = " abcdefghijklmnopqrstuvwxyz"
CHAR_MS, STEP_HZ, BANDS = 50, 30, {"low": 300, "high": 1500}
DIALOGUE = [("low", "the tariff raised prices", 500), ("high", "we disagree", 2300),
            ("high", "costs did not move", 3200), ("low", "the data say otherwise", 4600)]


def dialogue_wav(rate=16000):
    end = max(start + len(text) * CHAR_MS for _, text, start in DIALOGUE) + 500
    samples = [0] * (end * rate // 1000)
    for band, text, start in DIALOGUE:
        for index, char in enumerate(text):
            hz = BANDS[band] + STEP_HZ * ALPHABET.index(char)
            first = (start + index * CHAR_MS) * rate // 1000
            for i in range(first, first + CHAR_MS * rate // 1000):
                samples[i] = int(12000 * math.sin(2 * math.pi * hz * (i - first) / rate))
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(rate)
        writer.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return buffer.getvalue()


def _goertzel(samples, rate, hz):
    k = 2 * math.cos(2 * math.pi * hz / rate)
    s1 = s2 = 0.0
    for x in samples:
        s1, s2 = x + k * s1 - s2, s1
    return s1 * s1 + s2 * s2 - k * s1 * s2


class ToneTranscriber:
    """Test double for ASR: decodes the fixture's tone code, 50 ms per character."""

    name = "tone-code-fixture"

    def transcribe(self, samples, rate):
        window = CHAR_MS * rate // 1000
        text, ratios = [], []
        for start in range(0, len(samples) - window + 1, window):
            frame = samples[start:start + window]
            powers = {(band, c): _goertzel(frame, rate, base + STEP_HZ * i)
                      for band, base in BANDS.items() for i, c in enumerate(ALPHABET)}
            (band, char), best = max(powers.items(), key=lambda kv: kv[1])
            text.append(char)
            ratios.append(best / (sum(powers.values()) or 1))
        return "".join(text).strip(), sum(ratios) / max(len(ratios), 1)


class NoisyTranscriber:
    name = "unsure"

    def transcribe(self, samples, rate):
        return "maybe words", 0.31

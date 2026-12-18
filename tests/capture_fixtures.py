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

"""CAPTURE-02: resident local collectors and the privacy boundary filter."""

import json
import socket

import pytest

from techne.capture.archive import Archive
from techne.capture.collectors import (ArchiveSink, AudioSegmenter, AuditLog, CaptureEvent, Collector,
                                       DirectoryWatcher, PrivacyFilter, RingBuffer, SinkUnavailable, browser_event,
                                       silence)
from techne.contract import ContractError

from capture_fixtures import simple_pdf

AT = "2026-12-18T09:30:00Z"
POLICY = '''version = "privacy-v3"
paused = false
egress = false
[deny]
apps = ["1Password", "Signal"]
domains = ["mybank.example", "*.patient-portal.example"]
window_title_patterns = ["(?i)password", "(?i)incognito"]
[scrub]
builtin = ["email", "github_token", "credit_card"]
'''


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("collectors must not open network connections")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


def collector(tmp_path, channel="browser", policy=POLICY, sink=None, ram=1 << 20, disk=4 << 20):
    (tmp_path / "policy.toml").write_text(policy)
    audit = AuditLog(tmp_path / "audit.json")
    privacy = PrivacyFilter.from_file(tmp_path / "policy.toml", audit)
    archive = Archive(tmp_path / "archive")
    buffer = RingBuffer(tmp_path / "staging", ram, disk)
    return Collector(channel, privacy, buffer, sink or ArchiveSink(archive)), archive, audit


def files_under(path):
    return sorted(p for p in path.rglob("*") if p.is_file())


def test_a_denylisted_url_title_or_app_is_dropped_before_touching_disk(tmp_path):
    browser, archive, audit = collector(tmp_path)
    before = files_under(tmp_path / "archive") + files_under(tmp_path / "staging")
    drops = [
        browser.submit(browser_event("https://login.mybank.example/acct/991", "Statement", "<p>balance 4,200</p>", AT)),
        browser.submit(browser_event("https://chart.patient-portal.example/x", "Results", "<p>a1c 6.1</p>", AT)),
        browser.submit(browser_event("https://news.example/a", "Reset your Password - News", "<p>x</p>", AT)),
        browser.submit(CaptureEvent("clipboard", AT, "clipboard", "text/plain", b"hunter2", app="1Password")),
    ]
    assert drops == ["denied_domain", "denied_domain", "denied_window_title", "denied_app"]
    assert files_under(tmp_path / "archive") + files_under(tmp_path / "staging") == before   # nothing written
    assert archive.captures() == []
    counters = json.loads((tmp_path / "audit.json").read_text())
    assert counters == {"dropped:denied_app:browser": 1, "dropped:denied_domain:browser": 2,
                        "dropped:denied_window_title:browser": 1}
    raw = (tmp_path / "audit.json").read_text()
    for secret in ("mybank", "991", "Statement", "Password", "hunter2", "patient-portal", "balance"):
        assert secret not in raw                                          # redacted: reasons and counts only


def test_allowed_captures_are_scrubbed_then_committed_to_the_archive(tmp_path):
    browser, archive, audit = collector(tmp_path)
    page = "<p>Contact jane.doe@example.org, token ghp_abcdefghijklmnopqrstuvwxyz0123 card 4111 1111 1111 1111</p>"
    assert browser.submit(browser_event("https://news.example/story", "Story", page, AT)) is None
    [capture] = archive.captures()
    stored = archive.read(capture).decode()
    assert "jane.doe" not in stored and "ghp_" not in stored and "4111" not in stored
    assert "[REDACTED:email]" in stored and "[REDACTED:github_token]" in stored and "[REDACTED:credit_card]" in stored
    assert capture.redaction_policy_version == "privacy-v3"
    assert audit.counts["scrubbed:email:browser"] == 1

    documents = Collector("document", browser.privacy, browser.buffer, browser.sink)
    watched = tmp_path / "papers"
    watched.mkdir()
    (watched / "paper.pdf").write_bytes(simple_pdf())
    (watched / "notes.txt").write_text("ignored")
    watcher = DirectoryWatcher(documents, watched)
    assert watcher.poll(AT) == ["paper.pdf"] and watcher.poll(AT) == []
    assert [c.mime_type for c in archive.captures()] == ["text/html", "application/pdf"]


@pytest.mark.parametrize("policy", [
    None,                                                     # missing file
    POLICY.replace('"(?i)password"', '"(unclosed"'),          # invalid regex
    POLICY.replace("egress = false", "egress = true"),         # egress asked for
    POLICY + "\nupload_to = \"https://x\"\n",                  # unknown setting
    POLICY.replace('apps = ["1Password", "Signal"]', 'apps = "Signal"'),
])
def test_a_missing_or_malformed_policy_refuses_every_commit(tmp_path, policy):
    audit = AuditLog(tmp_path / "audit.json")
    if policy is not None:
        (tmp_path / "policy.toml").write_text(policy)
    privacy = PrivacyFilter.from_file(tmp_path / "policy.toml", audit)
    archive = Archive(tmp_path / "archive")
    browser = Collector("browser", privacy, RingBuffer(tmp_path / "staging", 1 << 20, 1 << 20), ArchiveSink(archive))
    with pytest.raises(ContractError) as caught:
        browser.submit(browser_event("https://news.example/a", "News", "<p>fine</p>", AT))
    assert caught.value.code == "privacy_policy_unavailable"
    assert archive.captures() == [] and files_under(tmp_path / "staging") == []
    assert audit.counts == {"refused:privacy_policy_unavailable:all": 1}


def test_pause_toggle_drops_everything(tmp_path):
    browser, archive, audit = collector(tmp_path, policy=POLICY.replace("paused = false", "paused = true"))
    assert browser.submit(browser_event("https://news.example/a", "News", "<p>x</p>", AT)) == "paused"
    browser.privacy.paused = False
    assert browser.submit(browser_event("https://news.example/a", "News", "<p>x</p>", AT)) is None
    assert len(archive.captures()) == 1


class FlakySink:
    """Counts committed audio; unavailable for a stretch, like a busy or locked archive."""

    def __init__(self):
        self.committed = 0
        self.down = False

    def commit(self, event, version):
        if self.down:
            raise SinkUnavailable()
        self.committed += len(event.payload)
        return f"cap_{self.committed}"


def test_one_hour_of_audio_stays_within_the_ring_buffer_caps(tmp_path):
    ram_cap, disk_cap = 1_200_000, 4_000_000          # one 30 s segment is ~960 KB at 16 kHz mono
    sink = FlakySink()
    audio, _, audit = collector(tmp_path, "audio", sink=sink, ram=ram_cap, disk=disk_cap)
    segmenter = AudioSegmenter(audio, rate=16000, segment_seconds=30)
    chunk = silence(16000)                             # one second
    peak_ram = peak_disk = 0
    for second in range(3600):
        sink.down = 600 <= second < 1200               # the archive is unavailable for ten minutes
        segmenter.feed(chunk, f"2026-12-18T{9 + second // 3600:02d}:{second // 60 % 60:02d}:{second % 60:02d}Z")
        if not sink.down:
            audio.flush()
        assert len(segmenter.pending) <= audio.buffer.reserved
        ram = audio.buffer.ram_in_use                   # reserved segment buffer + staged items in RAM
        disk = sum(p.stat().st_size for p in (tmp_path / "staging").iterdir())
        peak_ram, peak_disk = max(peak_ram, ram), max(peak_disk, disk)
        assert ram <= ram_cap and disk <= disk_cap
    segmenter.close()
    audio.flush()
    assert peak_ram <= ram_cap and peak_disk <= disk_cap and peak_disk > 0          # the disk ring was used
    with pytest.raises(ContractError):
        AudioSegmenter(Collector("audio", audio.privacy, RingBuffer(tmp_path / "s2", 500_000, disk_cap), sink))
    evicted = audit.counts["evicted:ring_buffer_full:audio"]
    assert evicted > 0                                                              # oldest segments dropped, counted
    segment = 30 * 16000 * 2 + 44
    assert sink.committed + evicted * segment == 120 * segment                      # every segment accounted for

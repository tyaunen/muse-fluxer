"""Phase 3 tests: inbound attachments, generation gate, multipart
outbox attachments. No network: fetch/REST are mocked, DNS is an
injected resolver."""
import importlib.util
import json
import os
import shutil
import stat
import tempfile
import unittest
import urllib.request
import zipfile

PKG = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location(
    "monitor", os.path.join(PKG, "monitor.py"))
monitor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(monitor)

BOT = "111"
OWNER = "222"
OTHER = "333"
TOKEN = "test-token-SECRET"
NOW = 1_800_000_000.0
PATH_NAMES = ("QUEUE_PATH", "OUTBOX_PATH", "NONCES_PATH", "STATE_PATH",
              "LOCK_PATH", "WATCHES_PATH", "WATCH_DUE_PATH",
              "WATCH_RESULTS_PATH", "LOG_PATH",
              "OWNER_ITEMS_PATH", "PROACTIVE_PATH",
              "MAIN_RELAY_PATH", "MEDIA_DIR",
              "GENERATED_DIR", "PKG_DIR")


def public_resolver(host):
    return [(2, 1, 6, "", ("93.184.216.34", 0))]


def private_resolver(host):
    return [(2, 1, 6, "", ("192.168.1.10", 0))]


class SanitizeAndSSRFTest(unittest.TestCase):
    def test_sanitize_filename(self):
        s = monitor.sanitize_filename
        self.assertEqual(s("../../etc/passwd"), "passwd")
        self.assertEqual(s("..\\..\\evil.png"), "evil.png")
        self.assertEqual(s(".hidden"), "hidden")
        self.assertEqual(s(""), "attachment")
        self.assertEqual(s("..."), "attachment")
        self.assertEqual(s("my photo (1).png"), "my_photo__1_.png")
        long = s("a" * 200 + ".png")
        self.assertLessEqual(len(long), 100)
        self.assertTrue(long.endswith(".png"))
        self.assertNotIn("/", s("a/b/c.txt"))
        self.assertNotIn("\x00", s("a\x00b.txt"))

    def test_validate_url_rejects_non_public(self):
        v = monitor.validate_download_url
        for url in ("ftp://example.com/x.png",
                    "file:///etc/passwd",
                    "https://localhost/x.png",
                    "https://foo.local/x.png",
                    "http://127.0.0.1/x.png",
                    "http://10.0.0.5/x.png",
                    "http://192.168.1.1/x.png",
                    "http://169.254.169.254/latest/meta-data",
                    "http://[::1]/x.png",
                    "https://user:pass@example.com/x.png",
                    "", None, "not a url"):
            with self.assertRaises(monitor.AttachmentError, msg=url):
                v(url, resolver=public_resolver)
        with self.assertRaises(monitor.AttachmentError):
            v("https://example.com/x.png", resolver=private_resolver)
        # Mixed public+private answers are refused too.
        mixed = lambda h: [(2, 1, 6, "", ("93.184.216.34", 0)),
                           (2, 1, 6, "", ("10.0.0.1", 0))]
        with self.assertRaises(monitor.AttachmentError):
            v("https://example.com/x.png", resolver=mixed)
        def boom(host):
            raise OSError("nxdomain")
        with self.assertRaises(monitor.AttachmentError):
            v("https://example.com/x.png", resolver=boom)

    def test_validate_url_accepts_public(self):
        self.assertEqual(
            monitor.validate_download_url(
                "https://media.example.com/a.png?ex=1&hm=abc",
                resolver=public_resolver),
            "https://media.example.com/a.png?ex=1&hm=abc")
        self.assertEqual(
            monitor.validate_download_url("https://93.184.216.34/a"),
            "https://93.184.216.34/a")

    def test_redirect_guard(self):
        handler = monitor._GuardedRedirectHandler(
            resolver=public_resolver)
        req = urllib.request.Request("https://example.com/a.png")
        with self.assertRaises(monitor.AttachmentError):
            handler.redirect_request(
                req, None, 302, "Found", {},
                "http://127.0.0.1/admin")
        new = handler.redirect_request(
            req, None, 302, "Found", {},
            "https://cdn.example.com/a.png")
        self.assertEqual(new.full_url, "https://cdn.example.com/a.png")


class FakeResponse:
    def __init__(self, data, headers=None):
        self._data = data
        self.headers = headers or {}
        self.status = 200

    def read(self, n=-1):
        if n is None or n < 0:
            chunk, self._data = self._data, b""
            return chunk
        chunk, self._data = self._data[:n], self._data[n:]
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    def __init__(self, resp):
        self.resp = resp
        self.opened = []

    def open(self, req, timeout=None):
        self.opened.append(req.full_url)
        return self.resp


class FetchTest(unittest.TestCase):
    def test_fetch_ok_and_caps(self):
        opener = FakeOpener(FakeResponse(b"hello"))
        data = monitor.fetch_attachment_bytes(
            "https://example.com/a.txt", max_bytes=100,
            resolver=public_resolver, opener=opener)
        self.assertEqual(data, b"hello")
        # Declared length over the cap: refused before reading.
        opener = FakeOpener(FakeResponse(
            b"x" * 10, {"Content-Length": "1000"}))
        with self.assertRaises(monitor.AttachmentError):
            monitor.fetch_attachment_bytes(
                "https://example.com/a.txt", max_bytes=100,
                resolver=public_resolver, opener=opener)
        # Streaming past the cap (lying/absent length): refused.
        opener = FakeOpener(FakeResponse(b"x" * 5000))
        with self.assertRaises(monitor.AttachmentError):
            monitor.fetch_attachment_bytes(
                "https://example.com/a.txt", max_bytes=100,
                resolver=public_resolver, opener=opener)
        # SSRF guard runs before any open.
        opener = FakeOpener(FakeResponse(b"hello"))
        with self.assertRaises(monitor.AttachmentError):
            monitor.fetch_attachment_bytes(
                "http://127.0.0.1/a", resolver=public_resolver,
                opener=opener)
        self.assertEqual(opener.opened, [])


def att(filename, content_type, size=10, url="https://x/f"):
    return {"filename": filename, "content_type": content_type,
            "size": size, "url": url}


class ProcessAttachmentsTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)

    def item(self, attachments, mid="1000"):
        return {"message_id": mid, "attachments": attachments}

    def test_image_text_and_metadata_kept(self):
        payloads = {"https://x/1": b"\x89PNG fake",
                    "https://x/2": ("hello " * 3000).encode()}
        item = self.item([
            att("pic.png", "image/png", url="https://x/1"),
            att("notes.md", "text/markdown", url="https://x/2")])
        monitor.process_attachments(
            item, media_root=self.dir,
            fetch=lambda url, cap: payloads[url])
        self.assertEqual(len(item["media"]), 1)
        self.assertTrue(os.path.isfile(item["media"][0]["path"]))
        self.assertEqual(item["media"][0]["content_type"],
                         "image/png")
        self.assertEqual(item["media"][0]["source"], "pic.png")
        self.assertEqual(len(item["documents"]), 1)
        self.assertEqual(len(item["documents"][0]["text"]),
                         monitor.MAX_DOCUMENT_TEXT)
        self.assertEqual(item["unviewable"], [])
        self.assertEqual(item["attachments"][0]["filename"], "pic.png")

    def test_caps_count_and_failures(self):
        fetched = []
        def fetch(url, cap):
            fetched.append(url)
            if url.endswith("boom"):
                raise monitor.AttachmentError("download failed (X)")
            return b"x" * (cap + 1) if url.endswith("big") else b"ok"
        atts = [att("big.png", "image/png",
                    size=monitor.MAX_DOWNLOAD_BYTES + 1,
                    url="https://x/declared-big"),
                att("boom.png", "image/png", url="https://x/boom"),
                att("stream.png", "image/png", url="https://x/big"),
                att("a.zip", "application/zip", url="https://x/zip"),
                att("b.txt", "text/plain", url="https://x/b")]
        atts += [att("extra%d.txt" % i, "text/plain",
                     url="https://x/e%d" % i) for i in range(3)]
        item = self.item(atts)
        monitor.process_attachments(item, media_root=self.dir,
                                    fetch=fetch)
        reasons = [u["reason"] for u in item["unviewable"]]
        self.assertEqual(len(item["documents"]), 1)  # b.txt
        self.assertTrue(any("larger" in r for r in reasons))
        self.assertTrue(any("download failed" in r for r in reasons))
        self.assertTrue(any("unsupported" in r for r in reasons))
        self.assertEqual(
            sum("too many" in r for r in reasons), 3)
        # Declared-oversize and over-count files are never fetched.
        self.assertNotIn("https://x/declared-big", fetched)
        self.assertFalse(any("/e" in u for u in fetched))

    def test_filename_traversal_and_dedupe(self):
        item = self.item([
            att("../../evil.png", "image/png", url="https://x/1"),
            att("evil.png", "image/png", url="https://x/2")])
        monitor.process_attachments(
            item, media_root=self.dir, fetch=lambda u, c: b"png")
        paths = [m["path"] for m in item["media"]]
        self.assertEqual(len(set(paths)), 2)
        for path in paths:
            self.assertTrue(path.startswith(
                os.path.join(self.dir, "1000") + os.sep))

    def test_video_frames_and_unviewable(self):
        item = self.item([att("clip.mp4", "video/mp4")])
        orig = monitor.extract_video_frames
        try:
            monitor.extract_video_frames = lambda *a, **k: []
            monitor.process_attachments(
                item, media_root=self.dir, fetch=lambda u, c: b"vid")
            self.assertEqual(item["media"], [])
            self.assertIn("ffmpeg", item["unviewable"][0]["reason"])
            frame = os.path.join(self.dir, "frame.jpg")
            with open(frame, "wb") as f:
                f.write(b"jpg")
            monitor.extract_video_frames = lambda *a, **k: [frame]
            monitor.process_attachments(
                item, media_root=self.dir, fetch=lambda u, c: b"vid")
            self.assertEqual(item["media"][0]["source"],
                             "video-frame:clip.mp4")
            self.assertEqual(item["media"][0]["content_type"],
                             "image/jpeg")
        finally:
            monitor.extract_video_frames = orig

    def test_pdf_and_docx_fallbacks(self):
        # DOCX via the stdlib XML fallback (no python-docx needed).
        docx_path = os.path.join(self.dir, "doc.docx")
        xml = ('<?xml version="1.0"?>'
               '<w:document xmlns:w="http://schemas.openxmlformats'
               '.org/wordprocessingml/2006/main"><w:body>'
               '<w:p><w:r><w:t>Hello DOCX</w:t></w:r></w:p>'
               '<w:p><w:r><w:t>second line</w:t></w:r></w:p>'
               '</w:body></w:document>')
        with zipfile.ZipFile(docx_path, "w") as zf:
            zf.writestr("word/document.xml", xml)
        text = monitor.extract_docx_text(docx_path, prefer_docx=False)
        self.assertIn("Hello DOCX", text)
        self.assertIn("second line", text)
        # Auto path (python-docx if present, else fallback) also
        # yields the text for this minimal package.
        self.assertIn("Hello DOCX",
                      monitor.extract_docx_text(docx_path))
        # Broken DOCX -> AttachmentError, listed unviewable.
        item = self.item([att("bad.docx", monitor._DOCX_TYPE)])
        monitor.process_attachments(
            item, media_root=self.dir, fetch=lambda u, c: b"not zip")
        self.assertEqual(len(item["unviewable"]), 1)
        # PDF: extraction failure is unviewable, not a crash.
        orig = monitor.extract_pdf_text
        try:
            monitor.extract_pdf_text = lambda p: (_ for _ in ()).throw(
                monitor.AttachmentError(
                    "PDF text extraction is unavailable"))
            item = self.item([att("a.pdf", "application/pdf")])
            monitor.process_attachments(
                item, media_root=self.dir, fetch=lambda u, c: b"%PDF")
            self.assertIn("unavailable",
                          item["unviewable"][0]["reason"])
            monitor.extract_pdf_text = lambda p: "pdf words"
            monitor.process_attachments(
                item, media_root=self.dir, fetch=lambda u, c: b"%PDF")
            self.assertEqual(item["documents"][0]["text"], "pdf words")
        finally:
            monitor.extract_pdf_text = orig

    @unittest.skipUnless(shutil.which("pdftotext"),
                         "pdftotext not present")
    def test_pdf_real_pdftotext(self):
        # Minimal one-page PDF with a text stream.
        stream = b"BT /F1 24 Tf 72 720 Td (Hello PDF) Tj ET"
        objs = [b"<< /Type /Catalog /Pages 2 0 R >>",
                b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
                b"<< /Type /Page /Parent 2 0 R /MediaBox "
                b"[0 0 612 792] /Contents 4 0 R /Resources "
                b"<< /Font << /F1 5 0 R >> >> >>",
                b"<< /Length %d >>\nstream\n%s\nendstream"
                % (len(stream), stream),
                b"<< /Type /Font /Subtype /Type1 "
                b"/BaseFont /Helvetica >>"]
        out = bytearray(b"%PDF-1.4\n")
        offsets = []
        for i, body in enumerate(objs, 1):
            offsets.append(len(out))
            out += b"%d 0 obj\n%s\nendobj\n" % (i, body)
        xref = len(out)
        out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
        for off in offsets:
            out += b"%010d 00000 n \n" % off
        out += (b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n"
                b"%d\n%%%%EOF\n" % (len(objs) + 1, xref))
        path = os.path.join(self.dir, "a.pdf")
        with open(path, "wb") as f:
            f.write(bytes(out))
        self.assertIn("Hello PDF", monitor.extract_pdf_text(path))



    @unittest.skipUnless(shutil.which("ffmpeg"),
                         "ffmpeg not present")
    def test_video_real_ffmpeg_frames(self):
        import subprocess
        clip = os.path.join(self.dir, "clip.mp4")
        proc = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi",
             "-i", "testsrc=duration=2:size=128x96:rate=5",
             "-pix_fmt", "yuv420p", "-y", clip],
            capture_output=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with open(clip, "rb") as f:
            data = f.read()
        item = self.item([att("clip.mp4", "video/mp4",
                              size=len(data))])
        monitor.process_attachments(
            item, media_root=os.path.join(self.dir, "media"),
            fetch=lambda u, c: data)
        self.assertGreaterEqual(len(item["media"]), 1)
        for entry in item["media"]:
            self.assertTrue(entry["source"].startswith("video-frame:"))
            self.assertTrue(os.path.getsize(entry["path"]) > 0)

class CleanupTest(unittest.TestCase):
    def test_cleanup_old_only_and_symlink_not_followed(self):
        with tempfile.TemporaryDirectory() as tmp:
            media = os.path.join(tmp, "media")
            gen = os.path.join(tmp, "generated")
            outside = os.path.join(tmp, "outside")
            for d in (os.path.join(media, "old"),
                      os.path.join(media, "new"),
                      os.path.join(gen, "old"), outside):
                os.makedirs(d)
            with open(os.path.join(outside, "keep.txt"), "w") as f:
                f.write("keep")
            os.symlink(outside, os.path.join(media, "link"))
            now = NOW
            for name in ("old", "link"):
                os.utime(os.path.join(media, name),
                         (now - 7200, now - 7200), follow_symlinks=False)
            os.utime(os.path.join(gen, "old"), (now - 7200, now - 7200))
            os.utime(os.path.join(media, "new"), (now - 60, now - 60))
            removed = monitor.cleanup_media_dirs(
                now=now, roots=(media, gen))
            self.assertEqual(removed, 3)
            self.assertTrue(os.path.isdir(os.path.join(media, "new")))
            self.assertTrue(os.path.isfile(
                os.path.join(outside, "keep.txt")))
            self.assertFalse(os.path.lexists(
                os.path.join(media, "link")))


class GenerationGateTest(unittest.TestCase):
    def item(self, author_id=OWNER, kind="dm", mid="1000"):
        return {"message_id": mid, "channel_id": "2000",
                "author_id": author_id, "kind": kind}

    def test_owner_only_and_fires(self):
        may, reason = monitor.generation_decision(
            self.item(), OWNER, {}, now=NOW)
        self.assertTrue(may)
        self.assertIsNone(reason)
        may, reason = monitor.generation_decision(
            self.item(author_id=OTHER, kind="mention"), OWNER, {},
            now=NOW)
        self.assertFalse(may)
        self.assertIn("owner-only", reason)
        may, _ = monitor.generation_decision(
            self.item(kind="reminder"), OWNER, {}, now=NOW)
        self.assertFalse(may)

    def test_daily_cap_counted_and_issued(self):
        today = monitor._utc_date(NOW)
        state = {"generation_daily": {"date": today,
                                      "count": monitor
                                      .GENERATION_DAILY_CAP}}
        may, reason = monitor.generation_decision(
            self.item(), OWNER, state, now=NOW)
        self.assertFalse(may)
        self.assertIn("daily generation limit", reason)
        # Yesterday's count does not block today.
        state = {"generation_daily": {"date": "2020-01-01",
                                      "count": 999}}
        self.assertTrue(monitor.generation_decision(
            self.item(), OWNER, state, now=NOW)[0])
        # Live approvals issued today count against issuing more.
        approvals = {str(i): {"channel_id": "2000",
                              "created_at": NOW, "expires_at": NOW + 60}
                     for i in range(monitor.GENERATION_DAILY_CAP)}
        may, _ = monitor.generation_decision(
            self.item(mid="9999"), OWNER,
            {"generation_approvals": approvals}, now=NOW)
        self.assertFalse(may)

    def test_settings_plugin(self):
        may, _ = monitor.generation_decision(
            self.item(author_id=OTHER, kind="mention"), OWNER, {},
            now=NOW, settings={"who": "anyone"})
        self.assertTrue(may)
        may, _ = monitor.generation_decision(
            self.item(author_id=OTHER, kind="mention"), OWNER, {},
            now=NOW, settings=lambda item: {"who": [OTHER]})
        self.assertTrue(may)
        may, reason = monitor.generation_decision(
            self.item(), OWNER, {}, now=NOW,
            settings={"enabled": False})
        self.assertFalse(may)
        self.assertIn("disabled", reason)

    def test_approval_binding(self):
        state = {"generation_approvals": {"1000": {
            "channel_id": "2000", "created_at": NOW,
            "expires_at": NOW + 3600}}}
        self.assertTrue(monitor.check_generation_approval(
            state, "1000", "2000", now=NOW)[0])
        ok, reason = monitor.check_generation_approval(
            state, "1000", "9999", now=NOW)
        self.assertFalse(ok)
        self.assertIn("another channel", reason)
        ok, reason = monitor.check_generation_approval(
            state, "1000", "2000", now=NOW + 3601)
        self.assertFalse(ok)
        self.assertIn("expired", reason)
        ok, reason = monitor.check_generation_approval(
            state, "4242", "2000", now=NOW)
        self.assertFalse(ok)
        self.assertIn("no generation approval", reason)
        state["generation_approvals"]["1000"]["spent"] = True
        ok, reason = monitor.check_generation_approval(
            state, "1000", "2000", now=NOW)
        self.assertFalse(ok)
        self.assertIn("spent", reason)


class ResolveGeneratedTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.gen = os.path.join(self.dir, "generated")
        self.item_dir = os.path.join(self.gen, "1000")
        os.makedirs(self.item_dir)
        self.saved_pkg = monitor.PKG_DIR
        monitor.PKG_DIR = self.dir
        self.addCleanup(setattr, monitor, "PKG_DIR", self.saved_pkg)

    def write(self, path, data=b"x"):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
        return path

    def resolve(self, paths, **kw):
        return monitor.resolve_generated_files(
            "1000", paths, generated_root=self.gen, **kw)

    def test_inside_and_relative(self):
        p = self.write(os.path.join(self.item_dir, "cat.png"))
        files, dropped = self.resolve(
            [p, "generated/1000/cat.png"])  # second is a duplicate
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0]["filename"], "cat.png")
        self.assertEqual(files[0]["content_type"], "image/png")
        self.assertEqual(dropped, ["duplicate attachment"])

    def test_escapes_refused(self):
        secret = self.write(os.path.join(self.dir, "secret.txt"))
        other = self.write(os.path.join(self.gen, "2000", "x.png"))
        link = os.path.join(self.item_dir, "link.png")
        os.symlink(secret, link)
        files, dropped = self.resolve([
            secret, other, link,
            os.path.join(self.item_dir, "..", "..", "secret.txt"),
            os.path.join(self.item_dir, "missing.png"),
            42, ""])
        self.assertEqual(files, [])
        self.assertEqual(len(dropped), 7)
        self.assertTrue(any("outside" in r for r in dropped))

    def test_symlinked_item_dir_refused(self):
        elsewhere = os.path.join(self.dir, "elsewhere")
        os.makedirs(elsewhere)
        self.write(os.path.join(elsewhere, "x.png"))
        shutil.rmtree(self.item_dir)
        os.symlink(elsewhere, self.item_dir)
        files, dropped = self.resolve(
            [os.path.join(self.item_dir, "x.png")])
        self.assertEqual(files, [])
        self.assertTrue(dropped)

    def test_filename_secret_scan(self):
        p = self.write(os.path.join(self.item_dir,
                                    TOKEN + ".png"))
        files, dropped = self.resolve([p], token=TOKEN, nonce="n1")
        self.assertEqual(files, [])
        self.assertIn("secret", dropped[0])
        self.assertNotIn(TOKEN, dropped[0])
        p2 = self.write(os.path.join(self.item_dir, "nonce-n1.png"))
        files, dropped = self.resolve([p2], token=TOKEN, nonce="n1")
        self.assertEqual(files, [])


class MultipartTest(unittest.TestCase):
    def test_build_multipart_body(self):
        body, ctype = monitor.build_multipart_body(
            {"content": "hi @everyone", "nonce": "abc",
             "allowed_mentions": {"parse": []},
             "message_reference": {"message_id": "9"}},
            [("cat.png", "image/png", b"PNGDATA"),
             ('we"ird.txt', "text/plain", b"hello")],
            boundary="BOUND")
        self.assertEqual(ctype,
                         "multipart/form-data; boundary=BOUND")
        text = body.decode("utf-8", errors="replace")
        self.assertIn('name="payload_json"', text)
        self.assertIn('name="files[0]"; filename="cat.png"', text)
        self.assertIn('name="files[1]"; filename="we_ird.txt"', text)
        self.assertIn("PNGDATA", text)
        self.assertTrue(text.endswith("--BOUND--\r\n"))
        # payload_json carries the direct-multipart metadata.
        start = text.index("\r\n\r\n") + 4
        payload = json.loads(text[start:text.index("\r\n--BOUND")])
        self.assertEqual(payload["attachments"], [
            {"id": 0, "filename": "cat.png",
             "content_type": "image/png"},
            {"id": 1, "filename": "we_ird.txt",
             "content_type": "text/plain"}])
        self.assertEqual(payload["allowed_mentions"], {"parse": []})
        self.assertEqual(payload["message_reference"],
                         {"message_id": "9"})

    def test_send_message_multipart_and_mentions(self):
        api = monitor.FluxerAPI("https://example.invalid", TOKEN)
        api.api_base = "https://api.example.invalid"
        captured = {}
        def fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            captured["data"] = req.data
            captured["headers"] = dict(req.header_items())
            return FakeResponse(b'{"id": "55"}')
        orig = monitor.urllib.request.urlopen
        monitor.urllib.request.urlopen = fake_urlopen
        try:
            with tempfile.TemporaryDirectory() as tmp:
                path = os.path.join(tmp, "cat.png")
                with open(path, "wb") as f:
                    f.write(b"PNGDATA")
                status, payload = api.send_message(
                    "2000", "caption", "1000", "nonce32",
                    files=[{"path": path, "filename": "cat.png",
                            "content_type": "image/png"}])
            self.assertEqual(status, 200)
            self.assertEqual(payload, {"id": "55"})
            self.assertTrue(captured["url"].endswith(
                "/v1/channels/2000/messages"))
            self.assertIn(b'name="files[0]"', captured["data"])
            self.assertIn(b'"allowed_mentions": {"parse": []}',
                          captured["data"])
            # allowed_users: users without parse (docs forbid both).
            bodies = []
            api.request = lambda m, p, b=None, timeout=30: \
                bodies.append(b) or (201, {})
            api.send_message("2000", "ping", None, "n",
                             allowed_users=[OWNER])
            self.assertEqual(bodies[0]["allowed_mentions"],
                             {"users": [OWNER]})
        finally:
            monitor.urllib.request.urlopen = orig


class CompressTest(unittest.TestCase):
    def make_noisy_png(self, path, size=800):
        from PIL import Image
        import random
        rng = random.Random(42)
        img = Image.new("RGB", (size, size))
        img.putdata([(rng.randrange(256), rng.randrange(256),
                      rng.randrange(256))
                     for _ in range(size * size)])
        img.save(path, "PNG")
        return path

    def test_compress_with_pil(self):
        try:
            import PIL  # noqa: F401
        except ImportError:
            self.skipTest("PIL not present")
        with tempfile.TemporaryDirectory() as tmp:
            path = self.make_noisy_png(os.path.join(tmp, "big.png"))
            self.assertGreater(os.path.getsize(path), 50000)
            out = monitor.compress_image_file(path, max_bytes=50000)
            self.assertIsNotNone(out)
            self.assertLessEqual(os.path.getsize(out), 50000)
            self.assertEqual(os.path.dirname(out), tmp)

    @unittest.skipUnless(shutil.which("ffmpeg"),
                         "ffmpeg not present")
    def test_compress_with_ffmpeg(self):
        try:
            import PIL  # noqa: F401
        except ImportError:
            self.skipTest("PIL needed to make the fixture")
        with tempfile.TemporaryDirectory() as tmp:
            path = self.make_noisy_png(os.path.join(tmp, "big.png"))
            out = monitor.compress_image_file(
                path, max_bytes=50000, prefer_pil=False)
            self.assertIsNotNone(out)
            self.assertLessEqual(os.path.getsize(out), 50000)


class FakeAPI:
    def __init__(self, statuses=None):
        self.sent = []
        self.statuses = list(statuses or [])

    def send_message(self, channel_id, content, reply_to, nonce,
                     allowed_users=None, files=None):
        self.sent.append({"channel_id": channel_id,
                          "content": content, "reply_to": reply_to,
                          "nonce": nonce, "files": files,
                          "allowed_users": allowed_users})
        status = self.statuses.pop(0) if self.statuses else 201
        return status, {"id": "sent-%d" % len(self.sent)}

    def fetch_history(self, channel_id, before_id, limit=8):
        return []

    def trigger_typing(self, channel_id):
        return 204, None

    def add_reaction(self, channel_id, message_id, emoji):
        return 204, None


class OutboxAttachmentsTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.saved = {n: getattr(monitor, n) for n in PATH_NAMES}
        files = {"QUEUE_PATH": "reply_queue.json",
                 "OUTBOX_PATH": "reply_outbox.json",
                 "NONCES_PATH": "item_nonces.json",
                 "STATE_PATH": "state.json",
                 "LOCK_PATH": "reply.lock",
                 "WATCHES_PATH": "watches.json",
                 "WATCH_DUE_PATH": "watch_due.json",
                 "WATCH_RESULTS_PATH": "watch_results.json",
                 "LOG_PATH": "monitor.log",
                 "OWNER_ITEMS_PATH": "owner_items.json",
                 "PROACTIVE_PATH": "proactive.json",
                 "MAIN_RELAY_PATH": "main_relay.json",
                 "MEDIA_DIR": "media", "GENERATED_DIR": "generated"}
        for name, fn in files.items():
            setattr(monitor, name, os.path.join(self.dir, fn))
        monitor.PKG_DIR = self.dir
        self.mon = monitor.Monitor(
            {"owner_id": OWNER, "bot_id": BOT,
             "instance": "https://fluxer.app"}, TOKEN)
        self.mon.api = FakeAPI()

    def tearDown(self):
        for name, value in self.saved.items():
            setattr(monitor, name, value)
        shutil.rmtree(self.dir, ignore_errors=True)

    def item(self, mid="1000", author_id=OWNER, kind="dm",
             channel_id="2000"):
        return {"message_id": mid, "channel_id": channel_id,
                "channel_type": 1 if kind == "dm" else 0,
                "guild_id": None, "kind": kind, "author": "u",
                "author_id": author_id, "content": "draw a cat",
                "timestamp": None, "attachments": [],
                "reply_to": None, "history": [], "participants": [],
                "follow_up": False, "burst": False,
                "burst_fragments": [], "queued_at": int(NOW)}

    def enqueue(self, item):
        self.assertTrue(self.mon.enqueue(item))
        nonces = monitor.read_json(monitor.NONCES_PATH, {})
        return nonces[item["message_id"]]

    def state(self):
        return monitor.read_json(monitor.STATE_PATH, {})

    def write_generated(self, mid, name="cat.png", data=b"PNG"):
        path = os.path.join(monitor.GENERATED_DIR, mid, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
        return path

    def answer(self, item, nonce, **over):
        entry = {"item": item["message_id"],
                 "channel_id": item["channel_id"],
                 "reply_nonce": nonce}
        entry.update(over)
        monitor.write_json_atomic(monitor.OUTBOX_PATH, [entry])
        return self.mon.process_outbox_once()

    def test_enqueue_stamps_gate_and_approval(self):
        owner_item = self.item()
        self.enqueue(owner_item)
        queued = monitor.read_json(monitor.QUEUE_PATH, [])[0]
        self.assertTrue(queued["may_generate"])
        self.assertIsNone(queued["may_generate_reason"])
        self.assertEqual(queued["generated_dir"],
                         os.path.join(monitor.GENERATED_DIR, "1000"))
        self.assertEqual(queued["media"], [])
        approval = self.state()["generation_approvals"]["1000"]
        self.assertEqual(approval["channel_id"], "2000")
        self.assertGreater(approval["expires_at"],
                           approval["created_at"])
        mode = stat.S_IMODE(os.stat(monitor.STATE_PATH).st_mode)
        self.assertEqual(mode, 0o600)
        other = self.item(mid="1001", author_id=OTHER, kind="mention")
        self.enqueue(other)
        queued = monitor.read_json(monitor.QUEUE_PATH, [])[1]
        self.assertFalse(queued["may_generate"])
        self.assertIn("owner-only", queued["may_generate_reason"])
        # Channel items still get the report directory (anyone who
        # asks may receive a report.md), generation stays gated.
        self.assertEqual(queued["report_dir"],
                         os.path.join(monitor.GENERATED_DIR, "1001"))
        self.assertEqual(queued["generated_dir"],
                         queued["report_dir"])
        self.assertNotIn("1001",
                         self.state()["generation_approvals"])

    def test_send_with_attachments_spends_approval(self):
        item = self.item()
        nonce = self.enqueue(item)
        path = self.write_generated("1000")
        consumed = self.answer(item, nonce, text="here is a cat",
                               attachments=[path])
        self.assertEqual(consumed, 1)
        sent = self.mon.api.sent
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["content"], "here is a cat")
        self.assertEqual([f["filename"] for f in sent[0]["files"]],
                         ["cat.png"])
        # DM answers post standalone (no reply threading).
        self.assertIsNone(sent[0]["reply_to"])
        state = self.state()
        self.assertNotIn("1000", state["generation_approvals"])
        self.assertEqual(
            monitor.generation_daily_count(state), 1)
        self.assertEqual(monitor.read_json(monitor.QUEUE_PATH, []),
                         [])

    def test_attachments_only_and_parts_first_carries_files(self):
        item = self.item()
        nonce = self.enqueue(item)
        path = self.write_generated("1000")
        self.answer(item, nonce, attachments=[path])
        self.assertEqual(self.mon.api.sent[0]["content"], "")
        self.assertEqual(len(self.mon.api.sent[0]["files"]), 1)
        item2 = self.item(mid="1002")
        nonce2 = self.enqueue(item2)
        path2 = self.write_generated("1002", "dog.png")
        self.answer(item2, nonce2, parts=["one", "two"],
                    attachments=[path2])
        sent = self.mon.api.sent[1:]
        self.assertEqual([s["content"] for s in sent], ["one", "two"])
        self.assertEqual(len(sent[0]["files"]), 1)
        self.assertIsNone(sent[1]["files"])

    def test_non_owner_attachments_dropped_text_sent(self):
        item = self.item(author_id=OTHER, kind="mention")
        nonce = self.enqueue(item)
        path = self.write_generated("1000")
        self.answer(item, nonce, text="no image for you",
                    attachments=[path])
        self.assertEqual(len(self.mon.api.sent), 1)
        self.assertIsNone(self.mon.api.sent[0]["files"])
        self.assertEqual(
            monitor.generation_daily_count(self.state()), 0)

    def test_wrong_channel_and_expired_approval_dropped(self):
        for mutate in ("channel", "expiry"):
            self.setUp()
            try:
                item = self.item()
                nonce = self.enqueue(item)
                path = self.write_generated("1000")
                state = self.state()
                rec = state["generation_approvals"]["1000"]
                if mutate == "channel":
                    rec["channel_id"] = "9999"
                else:
                    rec["expires_at"] = 1
                monitor.write_json_atomic(monitor.STATE_PATH, state)
                self.answer(item, nonce, text="caption",
                            attachments=[path])
                self.assertIsNone(self.mon.api.sent[0]["files"],
                                  mutate)
                self.assertEqual(
                    monitor.generation_daily_count(self.state()), 0)
            finally:
                self.tearDown()

    def test_escape_and_secret_filename_dropped_no_log_leak(self):
        item = self.item()
        nonce = self.enqueue(item)
        outside = os.path.join(self.dir, "secret.txt")
        with open(outside, "w") as f:
            f.write("x")
        evil = self.write_generated("1000", TOKEN + ".png")
        self.answer(item, nonce, text="caption",
                    attachments=[outside, evil])
        self.assertIsNone(self.mon.api.sent[0]["files"])
        with open(monitor.LOG_PATH) as f:
            log_text = f.read()
        self.assertNotIn(TOKEN, log_text)
        self.assertIn("dropped attachment", log_text)

    def test_attachments_only_refused_closes_without_send(self):
        item = self.item()
        nonce = self.enqueue(item)
        self.answer(item, nonce,
                    attachments=["/etc/passwd"])
        self.assertEqual(self.mon.api.sent, [])
        self.assertEqual(monitor.read_json(monitor.QUEUE_PATH, []),
                         [])
        self.assertNotIn("1000",
                         self.state().get("generation_approvals", {}))

    def test_retry_keeps_approval_and_files(self):
        self.mon.api = FakeAPI(statuses=[500, 201])
        item = self.item()
        nonce = self.enqueue(item)
        path = self.write_generated("1000")
        self.answer(item, nonce, text="cat", attachments=[path])
        # Retry pending: entry + approval + file all survive.
        self.assertEqual(
            len(monitor.read_json(monitor.OUTBOX_PATH, [])), 1)
        self.assertIn("1000", self.state()["generation_approvals"])
        self.assertTrue(os.path.isfile(path))
        self.mon._send_retry_at["1000"] = 0
        self.assertEqual(self.mon.process_outbox_once(), 1)
        self.assertEqual(len(self.mon.api.sent), 2)
        # Same deterministic nonce on the retry (dedup).
        self.assertEqual(self.mon.api.sent[0]["nonce"],
                         self.mon.api.sent[1]["nonce"])
        self.assertNotIn("1000", self.state()["generation_approvals"])
        self.assertEqual(
            monitor.generation_daily_count(self.state()), 1)

    def test_upload_refusal_falls_back_to_text(self):
        self.mon.api = FakeAPI(statuses=[400, 201])
        item = self.item()
        nonce = self.enqueue(item)
        path = self.write_generated("1000")
        self.answer(item, nonce, text="cat", attachments=[path])
        sent = self.mon.api.sent
        self.assertEqual(len(sent), 2)
        self.assertEqual(len(sent[0]["files"]), 1)
        self.assertIsNone(sent[1]["files"])
        self.assertEqual(sent[0]["nonce"], sent[1]["nonce"])
        self.assertEqual(
            monitor.generation_daily_count(self.state()), 0)

    def test_daily_cap_at_prepare_drops_files(self):
        item = self.item()
        nonce = self.enqueue(item)
        path = self.write_generated("1000")
        state = self.state()
        state["generation_daily"] = {
            "date": monitor._utc_date(__import__("time").time()),
            "count": monitor.GENERATION_DAILY_CAP}
        monitor.write_json_atomic(monitor.STATE_PATH, state)
        self.answer(item, nonce, text="cat", attachments=[path])
        self.assertIsNone(self.mon.api.sent[0]["files"])

    def test_oversize_image_compressed_at_prepare(self):
        try:
            import PIL  # noqa: F401
        except ImportError:
            self.skipTest("PIL not present")
        import random
        from PIL import Image
        rng = random.Random(7)
        img = Image.new("RGB", (600, 600))
        img.putdata([(rng.randrange(256), rng.randrange(256),
                      rng.randrange(256)) for _ in range(600 * 600)])
        gen_dir = os.path.join(monitor.GENERATED_DIR, "1000")
        os.makedirs(gen_dir)
        path = os.path.join(gen_dir, "big.png")
        img.save(path, "PNG")
        item = self.item()
        nonce = self.enqueue(item)
        orig = monitor.MAX_UPLOAD_BYTES
        monitor.MAX_UPLOAD_BYTES = 40000
        try:
            self.answer(item, nonce, text="big cat",
                        attachments=[path])
        finally:
            monitor.MAX_UPLOAD_BYTES = orig
        files = self.mon.api.sent[0]["files"]
        self.assertEqual(len(files), 1)
        self.assertLessEqual(files[0]["size"], 40000)
        self.assertEqual(files[0]["content_type"], "image/jpeg")

    # -- owner DM report attachments (no generation gate/cap) --

    def exhaust_generation_cap(self):
        import time as _time
        state = self.state()
        state["generation_daily"] = {
            "date": monitor._utc_date(_time.time()),
            "count": monitor.GENERATION_DAILY_CAP}
        monitor.write_json_atomic(monitor.STATE_PATH, state)

    def test_owner_dm_report_md_without_may_generate(self):
        # Daily generation cap already exhausted: may_generate is
        # false and no approval exists, yet the owner DM item still
        # gets report_dir and its .md attaches.
        self.exhaust_generation_cap()
        item = self.item()
        nonce = self.enqueue(item)
        queued = monitor.read_json(monitor.QUEUE_PATH, [])[0]
        self.assertFalse(queued["may_generate"])
        self.assertEqual(queued["report_dir"],
                         os.path.join(monitor.GENERATED_DIR, "1000"))
        self.assertEqual(queued["attachments_dir"],
                         queued["report_dir"])
        self.assertEqual(queued["generated_dir"],
                         queued["report_dir"])
        self.assertNotIn(
            "1000", self.state().get("generation_approvals", {}))
        path = self.write_generated(
            "1000", "report.md", b"# Findings\n\nLong report.\n")
        self.answer(item, nonce, text="summary; full report attached",
                    attachments=[path])
        sent = self.mon.api.sent
        self.assertEqual(len(sent), 1)
        self.assertEqual([f["filename"] for f in sent[0]["files"]],
                         ["report.md"])
        # The generation daily count is untouched.
        self.assertEqual(
            monitor.generation_daily_count(self.state()),
            monitor.GENERATION_DAILY_CAP)

    def test_owner_dm_report_md_does_not_consume_cap(self):
        item = self.item()
        nonce = self.enqueue(item)
        self.assertTrue(
            monitor.read_json(monitor.QUEUE_PATH, [])[0]
            ["may_generate"])
        path = self.write_generated("1000", "report.md", b"# R\n")
        self.answer(item, nonce, text="summary", attachments=[path])
        self.assertEqual(
            [f["filename"] for f in self.mon.api.sent[0]["files"]],
            ["report.md"])
        self.assertEqual(
            monitor.generation_daily_count(self.state()), 0)

    def test_owner_dm_mixed_report_kept_media_dropped_no_gate(self):
        self.exhaust_generation_cap()
        item = self.item()
        nonce = self.enqueue(item)
        md = self.write_generated("1000", "report.md", b"# R\n")
        png = self.write_generated("1000", "cat.png")
        self.answer(item, nonce, text="summary",
                    attachments=[md, png])
        self.assertEqual(
            [f["filename"] for f in self.mon.api.sent[0]["files"]],
            ["report.md"])
        self.assertEqual(
            monitor.generation_daily_count(self.state()),
            monitor.GENERATION_DAILY_CAP)

    def test_owner_dm_mixed_report_and_media_spends_once(self):
        item = self.item()
        nonce = self.enqueue(item)
        md = self.write_generated("1000", "report.md", b"# R\n")
        png = self.write_generated("1000", "cat.png")
        self.answer(item, nonce, text="summary + cat",
                    attachments=[md, png])
        self.assertEqual(
            [f["filename"] for f in self.mon.api.sent[0]["files"]],
            ["report.md", "cat.png"])
        self.assertEqual(
            monitor.generation_daily_count(self.state()), 1)

    def test_non_owner_channel_report_md_allowed(self):
        item = self.item(author_id=OTHER, kind="mention")
        nonce = self.enqueue(item)
        queued = monitor.read_json(monitor.QUEUE_PATH, [])[0]
        self.assertFalse(queued["may_generate"])
        self.assertEqual(queued["report_dir"],
                         os.path.join(monitor.GENERATED_DIR, "1000"))
        path = self.write_generated("1000", "report.md", b"# R\n")
        self.answer(item, nonce, text="summary", attachments=[path])
        self.assertEqual(
            [f["filename"] for f in self.mon.api.sent[0]["files"]],
            ["report.md"])
        self.assertEqual(
            monitor.generation_daily_count(self.state()), 0)
        # Counted against the author's report cap, not generation.
        self.assertEqual(
            monitor.report_daily_count(self.state(), OTHER), 1)

    def test_non_owner_channel_mixed_media_still_gated(self):
        item = self.item(author_id=OTHER, kind="mention")
        nonce = self.enqueue(item)
        md = self.write_generated("1000", "report.md", b"# R\n")
        png = self.write_generated("1000", "cat.png")
        self.answer(item, nonce, text="summary",
                    attachments=[md, png])
        self.assertEqual(
            [f["filename"] for f in self.mon.api.sent[0]["files"]],
            ["report.md"])

    def test_non_owner_dm_and_bot_report_md_dropped(self):
        for author, kind, bot in ((OTHER, "dm", False),
                                  (OTHER, "mention", True)):
            self.setUp()
            try:
                item = self.item(author_id=author, kind=kind)
                item["author_bot"] = bot
                nonce = self.enqueue(item)
                queued = monitor.read_json(monitor.QUEUE_PATH, [])[0]
                self.assertIsNone(queued["report_dir"], (kind, bot))
                path = self.write_generated(
                    "1000", "report.md", b"# R\n")
                self.answer(item, nonce, text="hi",
                            attachments=[path])
                self.assertIsNone(self.mon.api.sent[0]["files"],
                                  (kind, bot))
            finally:
                self.tearDown()

    def test_non_owner_report_daily_cap_enforced(self):
        import time as _time
        state = self.state()
        state["report_daily"] = {
            "date": monitor._utc_date(_time.time()),
            "counts": {OTHER: monitor.REPORT_DAILY_CAP_PER_AUTHOR - 1}}
        monitor.write_json_atomic(monitor.STATE_PATH, state)
        item = self.item(author_id=OTHER, kind="mention")
        nonce = self.enqueue(item)
        one = self.write_generated("1000", "one.md", b"# 1\n")
        two = self.write_generated("1000", "two.md", b"# 2\n")
        self.answer(item, nonce, text="summary",
                    attachments=[one, two])
        # Only the file that fits under the cap goes out.
        self.assertEqual(
            [f["filename"] for f in self.mon.api.sent[0]["files"]],
            ["one.md"])
        self.assertEqual(
            monitor.report_daily_count(self.state(), OTHER),
            monitor.REPORT_DAILY_CAP_PER_AUTHOR)
        # At the cap, further reports are dropped, text still sent.
        item2 = self.item(mid="1002", author_id=OTHER,
                          kind="mention")
        nonce2 = self.enqueue(item2)
        three = self.write_generated("1002", "three.md", b"# 3\n")
        self.answer(item2, nonce2, text="again",
                    attachments=[three])
        self.assertIsNone(self.mon.api.sent[1]["files"])
        self.assertEqual(self.mon.api.sent[1]["content"], "again")

    def test_channel_report_never_share_content_held(self):
        settings_file = os.path.join(self.dir, "settings.json")
        with open(settings_file, "w") as f:
            json.dump({"version": 1, "scopes": {"global": {
                "privacy.never_share": ["my secret phrase"]}},
                "history": [], "done": {}}, f)
        saved_env = os.environ.get("MUSE_FLUXER_SETTINGS_PATH")
        os.environ["MUSE_FLUXER_SETTINGS_PATH"] = settings_file
        self.mon._settings_cache = None
        self.mon._settings_cache_key = None
        try:
            item = self.item(author_id=OTHER, kind="mention")
            nonce = self.enqueue(item)
            path = self.write_generated(
                "1000", "report.md",
                b"# R\n\nabout MY SECRET PHRASE here\n")
            self.answer(item, nonce, text="summary attached",
                        attachments=[path])
        finally:
            if saved_env is None:
                os.environ.pop("MUSE_FLUXER_SETTINGS_PATH", None)
            else:
                os.environ["MUSE_FLUXER_SETTINGS_PATH"] = saved_env
            self.mon._settings_cache = None
            self.mon._settings_cache_key = None
        # Whole reply held: nothing to the channel, item closed,
        # phrase nowhere in the log.
        self.assertEqual(self.mon.api.sent, [])
        self.assertEqual(monitor.read_json(monitor.QUEUE_PATH, []),
                         [])
        with open(monitor.LOG_PATH) as f:
            self.assertNotIn("secret phrase", f.read().lower())

    def test_report_md_secret_content_dropped_no_log_leak(self):
        item = self.item()
        nonce = self.enqueue(item)
        path = self.write_generated(
            "1000", "report.md",
            ("leak: " + TOKEN + "\n").encode())
        self.answer(item, nonce, text="summary", attachments=[path])
        self.assertIsNone(self.mon.api.sent[0]["files"])
        with open(monitor.LOG_PATH) as f:
            self.assertNotIn(TOKEN, f.read())

    def test_report_md_path_escape_dropped(self):
        self.exhaust_generation_cap()
        item = self.item()
        nonce = self.enqueue(item)
        outside = os.path.join(self.dir, "report.md")
        with open(outside, "w") as f:
            f.write("# outside\n")
        link = os.path.join(monitor.GENERATED_DIR, "1000",
                            "linked.md")
        os.makedirs(os.path.dirname(link), exist_ok=True)
        os.symlink(outside, link)
        self.answer(item, nonce, text="summary",
                    attachments=[outside, link])
        self.assertIsNone(self.mon.api.sent[0]["files"])

    def test_validate_plan_attachments_shapes(self):
        queue = [{"message_id": "1000", "channel_id": "2000"}]
        nonces = {"1000": "n1"}
        item, plan = monitor.validate_outbox_plan(
            {"item": "1000", "channel_id": "2000",
             "reply_nonce": "n1", "attachments": ["/x/y.png"]},
            queue, nonces, TOKEN)
        self.assertIsNotNone(item)
        self.assertEqual(plan["attachments"], ["/x/y.png"])
        item, reason = monitor.validate_outbox_plan(
            {"item": "1000", "channel_id": "2000",
             "reply_nonce": "n1", "silent": True,
             "attachments": ["/x/y.png"]}, queue, nonces, TOKEN)
        self.assertIsNone(item)
        self.assertIn("silent", reason)
        # Malformed attachments never refuse the text.
        item, plan = monitor.validate_outbox_plan(
            {"item": "1000", "channel_id": "2000",
             "reply_nonce": "n1", "text": "hi",
             "attachments": "not-a-list"}, queue, nonces, TOKEN)
        self.assertIsNotNone(item)
        self.assertEqual(plan["parts"], ["hi"])
        self.assertEqual(plan["attachments_invalid"], 1)


if __name__ == "__main__":
    unittest.main()

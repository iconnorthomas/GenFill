"""ComfyUI backend against a small fake server (no Nuke, no ComfyUI, no network)."""
import json
import os
import shutil
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

import fake_nuke
import sys
sys.modules.setdefault("nuke", fake_nuke)

from genfill import pngio  # noqa: E402
from genfill.backends import base, comfyui  # noqa: E402

RESULT = pngio.encode(pngio.Image(8, 8, 3))
QWEN_EDIT = {"UNETLoader": ("unet_name", ["sub/qwen_image_edit_2511_bf16.safetensors"]),
             "CLIPLoader": ("clip_name", ["qwen_2.5_vl_7b_fp8_scaled.safetensors"]),
             "VAELoader": ("vae_name", ["qwen_image_vae.safetensors", "flux2-vae.safetensors"]),
             "LoraLoaderModelOnly": ("lora_name", [comfyui.MODELS[1]["lora"][0]])}


class FakeComfy(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _reply(self, data, code=200):
        body = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        s = self.server
        path = self.path.split("?")[0]
        if path.startswith("/object_info/"):
            name = path.rsplit("/", 1)[1]
            if name in s.models:
                knob, names = s.models[name]
                self._reply({name: {"input": {"required": {knob: [names]}}}})
            else:
                self._reply({name: s.png16} if name == "SaveImageAdvanced" else {})
        elif path.startswith("/history/"):
            job = path.rsplit("/", 1)[1]
            self._reply({job: s.history} if s.history else {})
        elif path == "/queue":
            self._reply({"queue_running": [[1, "job1"], [2, "someone-else"]], "queue_pending": []})
        elif path == "/view":
            self._reply(RESULT)
        else:
            self._reply({}, 404)

    def do_POST(self):
        s = self.server
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.path == "/upload/image":
            name = body.split(b'filename="')[1].split(b'"')[0].decode()
            s.uploads.append(name)
            self._reply({"name": name, "subfolder": "genfill"})
        elif self.path == "/prompt":
            s.graphs.append(json.loads(body)["prompt"])
            self._reply({"prompt_id": "job1"})
        else:
            s.posts.append((self.path, json.loads(body)))
            self._reply({})


class ComfyUITests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.server = HTTPServer(("127.0.0.1", 0), FakeComfy)
        s = self.server
        s.models, s.png16, s.uploads, s.graphs, s.posts = dict(QWEN_EDIT), {"x": 1}, [], [], []
        s.history = {"status": {"status_str": "success"}, "outputs": {
            "out": {"images": [{"filename": "a.png", "subfolder": "genfill", "type": "output"}]}}}
        threading.Thread(target=s.serve_forever, daemon=True).start()
        url = "http://127.0.0.1:%d" % s.server_port
        for p in (mock.patch.dict(os.environ, {comfyui.URL_ENV_VAR: url}),
                  mock.patch.object(comfyui, "POLL_SECONDS", 0.01)):
            p.start()
            self.addCleanup(p.stop)
        img = pngio.Image(64, 64, 3)
        for y in range(64):
            for x in range(64):
                inside = 20 <= x < 44 and 20 <= y < 44
                img.rows[y][x * 3:x * 3 + 3] = bytes([250, 0, 0] if inside else [10, 100, 60])
        mask = pngio.Image(64, 64, 3)
        for y in range(20, 44):
            mask.rows[y][20 * 3:44 * 3] = b"\xff" * 72
        self.image, self.mask = img, mask
        self.paths = [os.path.join(self.tmp, n) for n in ("i.png", "m.png")]
        pngio.write(self.paths[0], img)
        pngio.write(self.paths[1], mask)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.tmp)

    def _run(self, prompt="a red car", count=2, model="", **kw):
        req = base.GenerationRequest(self.paths[0], self.paths[1], "", prompt, 64, 64, seed=7,
                                     count=count, model=model)
        return comfyui.ComfyUIBackend().generate(req, "", **kw)

    def test_generates_each_variation(self):
        seen = []
        out = self._run(on_image=lambda i, d: seen.append(i))
        self.assertEqual(out, [RESULT, RESULT])
        self.assertEqual(seen, [0, 1])
        g = self.server.graphs
        self.assertEqual([x["sample"]["inputs"]["seed"] for x in g], [7, 8])
        self.assertEqual(g[0]["unet"]["inputs"]["unet_name"], QWEN_EDIT["UNETLoader"][1][0])
        self.assertIn("a red car", g[0]["text"]["inputs"]["prompt"])
        self.assertEqual(g[0]["out"]["inputs"]["format.bit_depth"], "16-bit")
        self.assertEqual(len(self.server.uploads), 3)          # image, mask, background
        for node in g[0].values():                             # every link points at a node
            for v in node["inputs"].values():
                if isinstance(v, list):
                    self.assertIn(v[0], g[0])

    def test_edit_prompt_shows_the_object_to_the_model(self):
        self._run("edit: make it blue", count=1)
        g = self.server.graphs[0]
        self.assertNotIn("reference", g)
        self.assertEqual(g["text"]["inputs"]["prompt"], "make it blue")
        self.assertEqual(len(self.server.uploads), 2)

    def test_empty_prompt_removes(self):
        self._run("  ", count=1)
        self.assertEqual(self.server.graphs[0]["text"]["inputs"]["prompt"], comfyui.REMOVE_PROMPT)

    def test_old_server_falls_back_to_8_bit(self):
        self.server.png16 = {}
        self._run(count=1)
        self.assertEqual(self.server.graphs[0]["out"]["class_type"], "SaveImage")

    def test_missing_model_is_explained(self):
        with self.assertRaises(base.BackendError) as ctx:
            self._run(model="flux3-klein")
        self.assertIn("FLUX.3 [klein]", str(ctx.exception))
        with self.assertRaises(base.BackendError):
            self._run(model="no-such-model")

    def test_server_error_text_is_shown(self):
        self.server.history = {"status": {"status_str": "error", "messages": [
            ["execution_error", {"exception_message": "out of memory"}]]}}
        with self.assertRaises(base.BackendError) as ctx:
            self._run()
        self.assertIn("out of memory", str(ctx.exception))

    def test_cancel_only_touches_our_job(self):
        self.server.history = None
        polls = []
        with self.assertRaises(base.Cancelled):
            self._run(cancelled=lambda: len(polls) > 2, progress=lambda f, m: polls.append(m))
        self.assertEqual(self.server.posts, [("/queue", {"delete": ["job1"]}),
                                             ("/interrupt", {"prompt_id": "job1"})])

    def test_unreachable_server(self):
        with mock.patch.dict(os.environ, {comfyui.URL_ENV_VAR: "http://127.0.0.1:9"}):
            with self.assertRaises(base.BackendError) as ctx:
                self._run()
        self.assertIn("ComfyUI Server", str(ctx.exception))

    def test_background_ignores_the_selection(self):
        small = comfyui.background(self.image, self.mask, size=16)
        self.assertEqual((small.width, small.height), (16, 16))
        for row in small.rows:
            for i in range(0, len(row), 3):
                self.assertEqual(tuple(row[i:i + 3]), (10, 100, 60))

    def test_background_when_everything_is_selected(self):
        full = pngio.Image(64, 64, 3, [bytearray(b"\xff" * 192) for _ in range(64)])
        self.assertEqual(bytes(comfyui.background(self.image, full).rows[0][:3]), b"\x80\x80\x80")

    def test_model_size_never_enlarges(self):
        b = comfyui.ComfyUIBackend()
        self.assertEqual(b.model_size(1024, 1024), (1024, 1024))
        w, h = b.model_size(3000, 2000)
        self.assertLessEqual(w * h, 1440 * 1440 * 1.05)
        self.assertEqual((w % 32, h % 32), (0, 0))
        self.assertGreater(b.model_size(3000, 3000, "qwen-image-2.1")[0], 2000)


if __name__ == "__main__":
    unittest.main()

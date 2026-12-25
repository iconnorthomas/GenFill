"""Generation on a ComfyUI server: this computer or any other one on the network.

GenFill sends the crop and the selection to the server's HTTP API, queues a small
graph built from ComfyUI's own nodes (no custom node packs) and downloads the result
as a 16-bit PNG. Nothing is installed in Nuke and no model runs in it, so a laptop or
a Mac can use the GPU of a workstation.

How the fill works with an edit model:

* The crop is both the reference and the start latent, and noise is added only inside
  the selection, so the picture around it stays in place.
* The model must not see what was selected, or it tends to draw it again. The reference
  gets a blurred continuation of the background there. A flat color does not work: it
  can come back as a flat box and shift the colors of the whole crop.
* A prompt that starts with ``edit:`` leaves the object visible, to change it
  ("edit: make the mug red").
"""
from __future__ import annotations

import json
import random
import time
import uuid

try:
    from urllib import request as _urlrequest
    from urllib.error import HTTPError, URLError
    from urllib.parse import urlencode
except ImportError:  # pragma: no cover - Python 2 Nuke is not supported
    raise

from .base import USER_AGENT, Backend, BackendError, Cancelled, encode_multipart
from .. import config, pngio, region

DEFAULT_URL = "http://127.0.0.1:8188"
URL_ENV_VAR = "GENFILL_COMFYUI_URL"
MAX_SEED = 2 ** 32 - 1
JOB_TIMEOUT = 30 * 60
HOLE_SIZE = 96          # long side of the blurred background, in pixels

REMOVE_PROMPT = (
    "The blurred area is a damaged part of this photo. Restore it by continuing the surrounding "
    "background through it, sharp and detailed: same surface, lines, texture, perspective, light, "
    "focus and grain. There are no people and no new objects there. Everything else stays exactly "
    "the same.")
FILL_PROMPT = (
    "The blurred area is an empty place in this photo. Put there: %s. It is sharp and detailed and "
    "fits the photo: same perspective, scale, light, shadows, focus and grain, and the background "
    "continues naturally around it. Everything else stays exactly the same.")

# Files are looked up on the server; the first name it has is used, so a smaller
# quantized file works when the full one isn't there.
MODELS = (
    {"id": "flux3-klein", "label": "FLUX.3 [klein]", "clip_type": "flux3",
     "unet": ("flux3-image-klein-bf16.safetensors", "flux3-image-klein-int8-convrot.safetensors"),
     "clip": ("qwen3vl_4b_bf16.safetensors", "qwen3vl_4b_int8_convrot.safetensors"),
     "vae": ("flux2-vae.safetensors",),
     "steps": {"low": 8, "medium": 16, "auto": 16, "high": 24}, "max_side": 1440},
    {"id": "qwen-image-edit-2511", "label": "Qwen-Image-Edit 2511", "clip_type": "qwen_image",
     "unet": ("qwen_image_edit_2511_bf16.safetensors",
              "qwen_image_edit_2511_int8_convrot.safetensors"),
     "clip": ("qwen_2.5_vl_7b.safetensors", "qwen_2.5_vl_7b_fp8_scaled.safetensors"),
     "vae": ("qwen_image_vae.safetensors",),
     "lora": ("Qwen-Image-Edit-2511-Lightning-4steps-V1.0-bf16.safetensors",),
     "steps": {"low": 4, "medium": 8, "auto": 8, "high": 12}, "max_side": 1440},
    {"id": "qwen-image-2.1", "label": "Qwen-Image 2.1", "clip_type": "qwen_image",
     "unet": ("qwen_image_2.1_bf16.safetensors", "qwen_image_2.1_int8_convrot.safetensors"),
     "clip": ("qwen3vl_8b_bf16.safetensors", "qwen3vl_8b_int8_convrot.safetensors"),
     "vae": ("qwen_image_2.1_vae_bf16.safetensors",),
     "steps": {"low": 16, "medium": 25, "auto": 25, "high": 36}, "max_side": 2048},
)


def server_url():
    import os
    section = config.load().get("comfyui")
    saved = section.get("url") if isinstance(section, dict) else None
    return (os.environ.get(URL_ENV_VAR) or saved or DEFAULT_URL).strip().rstrip("/")


def set_server_url(url):
    data = config.load()
    section = data.get("comfyui")
    if not isinstance(section, dict):
        section = data["comfyui"] = {}
    section["url"] = (url or "").strip().rstrip("/")
    config.save(data)


def ask_server_url():
    """GenFill > ComfyUI Server...: set the address and say what is there."""
    import nuke
    url = nuke.getInput("ComfyUI server address", server_url())
    if url is None:
        return
    set_server_url(url)
    try:
        found = [m["label"] for m in MODELS if Server(server_url()).files_for(m)]
    except BackendError as exc:
        nuke.message(str(exc))
        return
    nuke.message("%s answers.\n\nModels GenFill can use there: %s"
                 % (server_url(), ", ".join(found) or "none, see the README"))


# --------------------------------------------------------------------------
# server
# --------------------------------------------------------------------------

class Server(object):
    def __init__(self, url):
        self.url = url
        self._options = {}

    def call(self, path, data=None, content_type="application/json", timeout=30):
        headers = {"User-Agent": USER_AGENT}
        if data is not None:
            headers["Content-Type"] = content_type
        req = _urlrequest.Request(self.url + path, data=data, headers=headers)
        try:
            with _urlrequest.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:500]
            raise BackendError("ComfyUI at %s replied HTTP %s: %s" % (self.url, exc.code, detail))
        except (URLError, OSError, ValueError) as exc:
            raise BackendError("ComfyUI at %s doesn't answer (%s). Start it, or set the address "
                               "with GenFill > ComfyUI Server..." % (self.url, exc))

    def json(self, path, data=None, timeout=30):
        body = json.dumps(data).encode("utf-8") if data is not None else None
        return json.loads((self.call(path, body, timeout=timeout) or b"{}").decode("utf-8"))

    def options(self, node, knob):
        """Choices of a node's menu, e.g. the installed models."""
        if (node, knob) not in self._options:
            info = self.json("/object_info/" + node).get(node, {}).get("input", {})
            spec = info.get("required", {}).get(knob) or [[]]
            names = spec[0] if isinstance(spec[0], list) else spec[1].get("options", [])
            self._options[(node, knob)] = names
        return self._options[(node, knob)]

    def has_node(self, node):
        return bool(self.json("/object_info/" + node).get(node))

    def files_for(self, model):
        """{'unet': name, ...} of the files on this server, or None if one is missing."""
        found = {}
        for kind, node, knob in (("unet", "UNETLoader", "unet_name"),
                                 ("clip", "CLIPLoader", "clip_name"),
                                 ("vae", "VAELoader", "vae_name"),
                                 ("lora", "LoraLoaderModelOnly", "lora_name")):
            if kind not in model:
                continue
            names = self.options(node, knob)
            # ComfyUI lists files in subfolders as "folder/file" (or "folder\\file").
            by_name = dict((n.replace("\\", "/").split("/")[-1], n) for n in reversed(names))
            found[kind] = next((by_name[f] for f in model[kind] if f in by_name), None)
            if found[kind] is None:
                return None
        return found

    def upload(self, data, name):
        body, ctype = encode_multipart({"subfolder": "genfill", "overwrite": "true"},
                                       {"image": (name, data, "image/png")})
        reply = json.loads(self.call("/upload/image", body, ctype, timeout=300).decode("utf-8"))
        sub = reply.get("subfolder")
        return "%s/%s" % (sub, reply["name"]) if sub else reply["name"]

    def run(self, graph, cancelled=None, waiting=None):
        """Queue ``graph``, wait for it and return the image saved by its node "out"."""
        job = self.json("/prompt", {"prompt": graph, "client_id": "genfill"})["prompt_id"]
        start, failures = time.time(), 0
        while True:
            if cancelled and cancelled():
                self.cancel(job)
                raise Cancelled("Cancelled")
            try:
                history, failures = self.json("/history/" + job), 0
            except BackendError:
                failures += 1       # a busy server can miss a poll or two
                if failures > 10:
                    raise
                history = {}
            if job in history:
                break
            if time.time() - start > JOB_TIMEOUT:
                self.cancel(job)
                raise BackendError("ComfyUI didn't finish in %d minutes." % (JOB_TIMEOUT // 60))
            if waiting:
                waiting(time.time() - start)
            time.sleep(POLL_SECONDS)
        entry = history[job]
        status = entry.get("status", {})
        if status.get("status_str") != "success":
            errors = [m[1].get("exception_message", "") for m in status.get("messages", [])
                      if m[0] == "execution_error"]
            raise BackendError("ComfyUI: %s" % ("; ".join(errors).strip() or "the job failed"))
        image = entry["outputs"]["out"]["images"][0]
        query = urlencode(dict((k, image[k]) for k in ("filename", "subfolder", "type")))
        return self.call("/view?" + query, timeout=300)

    def cancel(self, job):
        """Remove only this job: the server may be shared."""
        try:
            self.call("/queue", json.dumps({"delete": [job]}).encode("utf-8"))
            running = self.json("/queue").get("queue_running", [])
            if any(entry[1] == job for entry in running):
                self.call("/interrupt", json.dumps({"prompt_id": job}).encode("utf-8"))
        except (BackendError, ValueError):
            pass


POLL_SECONDS = 1.0


# --------------------------------------------------------------------------
# blurred background for the reference (small, so plain Python is fast enough)
# --------------------------------------------------------------------------

def background(image, mask, size=HOLE_SIZE):
    """Small :class:`pngio.Image` of ``image`` with the selection filled from around it.

    Averages only unselected pixels into a small grid, then repeatedly halves it: a cell
    without data takes the value of the next coarser level."""
    scale = max(1.0, max(image.width, image.height) / float(size))
    w, h = max(1, int(round(image.width / scale))), max(1, int(round(image.height / scale)))
    level = [[[0.0, 0.0, 0.0, 0.0] for _ in range(w)] for _ in range(h)]
    step = max(1, int(scale // 4))      # a few samples per cell are enough
    ic, mc = image.channels, mask.channels
    same = mask.width == image.width and mask.height == image.height
    for y in range(0, image.height, step):
        row = image.rows[y]
        mrow = mask.rows[y if same else y * mask.height // image.height]
        cells = level[min(h - 1, int(y / scale))]
        for x in range(0, image.width, step):
            mx = x if same else x * mask.width // image.width
            if mrow[mx * mc] < 8:
                cell = cells[min(w - 1, int(x / scale))]
                for c in range(3):
                    cell[c] += row[x * ic + (c if ic >= 3 else 0)]
                cell[3] += 1.0
    levels = [level]
    while len(level) > 1 or len(level[0]) > 1:
        lh, lw = len(level), len(level[0])
        nxt = [[[0.0] * 4 for _ in range((lw + 1) // 2)] for _ in range((lh + 1) // 2)]
        for y in range(lh):
            for x in range(lw):
                n = level[y][x][3]
                if n:
                    cell = nxt[y // 2][x // 2]
                    for c in range(3):
                        cell[c] += level[y][x][c] / n
                    cell[3] += 1.0
        levels.append(nxt)
        level = nxt
    value = [[_mean(cell) or (128.0,) * 3 for cell in row] for row in levels[-1]]
    for level in reversed(levels[:-1]):
        lh, lw = len(level), len(level[0])
        value = [[_mean(level[y][x]) or _between(value, x, y, lw, lh) for x in range(lw)]
                 for y in range(lh)]
    out = pngio.Image(w, h, 3)
    for y in range(h):
        out.rows[y] = bytearray(int(round(min(255.0, max(0.0, v)))) for cell in value[y] for v in cell)
    return out


def _mean(cell):
    return tuple(cell[c] / cell[3] for c in range(3)) if cell[3] else None


def _between(coarse, x, y, w, h):
    """Bilinear lookup in the coarser level."""
    ch, cw = len(coarse), len(coarse[0])
    fx = min(cw - 1.0, max(0.0, (x + 0.5) / 2.0 - 0.5))
    fy = min(ch - 1.0, max(0.0, (y + 0.5) / 2.0 - 0.5))
    x0, y0 = int(fx), int(fy)
    x1, y1 = min(cw - 1, x0 + 1), min(ch - 1, y0 + 1)
    tx, ty = fx - x0, fy - y0
    return tuple((coarse[y0][x0][c] * (1 - tx) + coarse[y0][x1][c] * tx) * (1 - ty)
                 + (coarse[y1][x0][c] * (1 - tx) + coarse[y1][x1][c] * tx) * ty for c in range(3))


# --------------------------------------------------------------------------
# graph
# --------------------------------------------------------------------------

def is_edit(prompt):
    return prompt.strip().lower().startswith("edit:")


def full_prompt(prompt):
    prompt = prompt.strip()
    if is_edit(prompt):
        return prompt[len("edit:"):].strip()
    return FILL_PROMPT % prompt.rstrip(". ") if prompt else REMOVE_PROMPT


def build_graph(model, files, image, mask, hole, width, height, prompt, seed, steps, png16=True):
    """ComfyUI API graph. ``hole`` is the small blurred background, None to keep the object."""
    def node(cls, **inputs):
        return {"class_type": cls, "inputs": inputs}

    g = {
        "unet": node("UNETLoader", unet_name=files["unet"], weight_dtype="default"),
        "clip": node("CLIPLoader", clip_name=files["clip"], type=model["clip_type"], device="default"),
        "vae": node("VAELoader", vae_name=files["vae"]),
        "image": node("LoadImage", image=image),
        "mask": node("LoadImageMask", image=mask, channel="red"),
        "start": node("VAEEncode", pixels=["image", 0], vae=["vae", 0]),
        "masked": node("SetLatentNoiseMask", samples=["start", 0], mask=["mask", 0]),
        "model": node("DifferentialDiffusion", model=["unet", 0], strength=1.0),
        "decode": node("VAEDecode", samples=["sample", 0], vae=["vae", 0]),
        "out": node("SaveImage", images=["decode", 0], filename_prefix="genfill/fill"),
    }
    if png16:
        g["out"] = node("SaveImageAdvanced", images=["decode", 0], filename_prefix="genfill/fill",
                        format="png")
        g["out"]["inputs"].update({"format.bit_depth": "16-bit", "format.input_color_space": "sRGB",
                                   "format.channels": "RGB (3 channels)"})
    reference, reference_latent = ["image", 0], ["start", 0]
    if hole:
        g["hole"] = node("LoadImage", image=hole)
        g["hole_big"] = node("ImageScale", image=["hole", 0], upscale_method="bicubic",
                             width=width, height=height, crop="disabled")
        g["reference"] = node("ImageCompositeMasked", destination=["image", 0],
                              source=["hole_big", 0], x=0, y=0, resize_source=False,
                              mask=["mask", 0])
        g["reference_latent"] = node("VAEEncode", pixels=["reference", 0], vae=["vae", 0])
        reference, reference_latent = ["reference", 0], ["reference_latent", 0]
    text = full_prompt(prompt)
    if model["id"] == "qwen-image-2.1":
        g["text"] = node("TextEncodeQwenImage21", clip=["clip", 0], vae=["vae", 0], prompt=text,
                         negative_prompt="", resolution=0)
        g["text"]["inputs"]["images.image_1"] = reference
        positive, negative = ["text", 0], ["text", 1]
    else:
        if model["id"] == "qwen-image-edit-2511":
            g["lora"] = node("LoraLoaderModelOnly", model=["unet", 0], lora_name=files["lora"],
                             strength_model=1.0)
            g["shift"] = node("ModelSamplingAuraFlow", model=["lora", 0], shift=3.1)
            g["model"]["inputs"]["model"] = ["shift", 0]
            g["text"] = node("TextEncodeQwenImageEditPlus", clip=["clip", 0], prompt=text,
                             image1=reference)
        else:
            g["text"] = node("CLIPTextEncode", clip=["clip", 0], text=text)
        g["with_reference"] = node("ReferenceLatent", conditioning=["text", 0],
                                   latent=reference_latent)
        positive = ["with_reference", 0]
        if model["id"] == "qwen-image-edit-2511":
            g["method"] = node("FluxKontextMultiReferenceLatentMethod", conditioning=positive,
                               reference_latents_method="index_timestep_zero")
            positive = ["method", 0]
        g["negative"] = node("ConditioningZeroOut", conditioning=positive)
        negative = ["negative", 0]
    g["sample"] = node("KSampler", model=["model", 0], positive=positive, negative=negative,
                       latent_image=["masked", 0], seed=seed, steps=steps, cfg=1.0,
                       sampler_name="euler", scheduler="simple", denoise=1.0)
    return g


# --------------------------------------------------------------------------
# backend
# --------------------------------------------------------------------------

class ComfyUIBackend(Backend):
    id = "comfyui"
    label = "ComfyUI (your own server)"
    needs_key = False
    models = tuple(m["id"] for m in MODELS)
    description = ("Models on your own ComfyUI server, on this or another computer "
                   "(GenFill > ComfyUI Server...). Start a prompt with \"edit:\" to change the "
                   "selected object instead of replacing it.\nEach model has its own license: "
                   "check it before commercial work.")

    def _model(self, name):
        name = (name or "").strip().lower()
        if not name:
            return None
        for m in MODELS:
            if m["id"] == name:
                return m
        raise BackendError("Unknown ComfyUI model %r. Use one of: %s, or leave 'model version' "
                           "empty." % (name, ", ".join(self.models)))

    def model_size(self, width, height, model=""):
        # Keep the plate's own pixels when the crop is small enough; never enlarge it.
        try:
            limit = (self._model(model) or MODELS[0])["max_side"]
        except BackendError:
            limit = MODELS[0]["max_side"]     # generate() reports the wrong name
        budget = min(width * height, limit * limit)
        return region.scale_to_pixel_budget(width, height, budget, 32, min_side=256,
                                            max_aspect=3.0)

    def generate(self, request, api_key, progress=None, cancelled=None, on_image=None):
        server = Server(server_url())
        wanted = self._model(request.model)
        if progress:
            progress(0.0, "Connecting to ComfyUI...")
        for model in (wanted,) if wanted else MODELS:
            files = server.files_for(model)
            if files:
                break
        else:
            raise BackendError("ComfyUI at %s doesn't have %s. The README lists the files."
                               % (server.url, wanted["label"] if wanted else "a model GenFill can use"))
        image, mask = request.read("image_path"), request.read("mask_path")
        tag = uuid.uuid4().hex[:12]
        hole = None
        if not is_edit(request.prompt):
            small = background(pngio.read(image), pngio.read(mask))
            hole = server.upload(pngio.encode(small), tag + "_hole.png")
        image = server.upload(image, tag + "_image.png")
        mask = server.upload(mask, tag + "_mask.png")
        png16 = server.has_node("SaveImageAdvanced")
        steps = model["steps"].get(request.quality, model["steps"]["auto"])
        seed = request.seed or random.randint(1, MAX_SEED - request.count)
        results = []
        for i in range(request.count):
            def waiting(seconds, i=i):
                if progress:
                    progress((i + min(0.95, seconds / 60.0)) / request.count,
                             "%s: variation %d of %d, %d s" % (model["label"], i + 1,
                                                               request.count, seconds))
            graph = build_graph(model, files, image, mask, hole, request.width, request.height,
                                request.prompt, (seed + i) % MAX_SEED, steps, png16)
            data = server.run(graph, cancelled=cancelled, waiting=waiting)
            results.append(data)
            if on_image:
                on_image(i, data)
        return results

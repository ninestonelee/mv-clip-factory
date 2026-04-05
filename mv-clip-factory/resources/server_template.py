#!/usr/bin/env python3
"""
MV Clip Factory — Dashboard Server Template
Usage: python3 server.py
Open: http://localhost:8787
"""

import os
import sys
import json
import time
import threading
import hashlib
from http.server import HTTPServer, SimpleHTTPRequestHandler
from pathlib import Path

# ===== CONFIGURATION =====
PORT = 8787
API_KEY = os.environ.get("GOOGLE_API_KEY", "")
IMG_DIR = "images"           # 웹툰 이미지 폴더
OUT_DIR = "clips"            # 영상 클립 출력 폴더
PER_PAGE = 10
VEO3_COST = 0.50

MODELS = [
    "veo-3.0-generate-001",
    "veo-3.0-fast-generate-001",
    "veo-2.0-generate-001",
]
MAX_RETRIES = 3
RETRY_DELAYS = [30, 60, 120]

# ===== STATE =====
gen_status = {}   # {filename: "idle"|"queued"|"generating:msg"|"done"|"error:msg"}
gen_lock = threading.Lock()
gen_cost = {"clips_generated": 0, "session_clips": 0, "session_cost": 0.0}

# ===== PROMPTS DB =====
# Fill this with your image→prompt mappings
# Format: { "filename.jpg": {"en": "English prompt", "ko": "한글 프롬프트"} }
PROMPTS = {}


def load_prompts_from_file(path="prompts.json"):
    """Load prompts from JSON file if exists."""
    global PROMPTS
    if os.path.exists(path):
        with open(path) as f:
            PROMPTS.update(json.load(f))
        print(f"Loaded {len(PROMPTS)} prompts from {path}")


def get_images_data():
    """Build image metadata list."""
    images = []
    for fname in sorted(PROMPTS.keys()):
        fpath = os.path.join(IMG_DIR, fname)
        clip_name = fname.replace(".jpg", ".mp4")
        clip_path = os.path.join(OUT_DIR, clip_name)
        has_clip = os.path.exists(clip_path)

        status = gen_status.get(fname, "idle")
        if has_clip and status != "done":
            gen_status[fname] = "done"
            status = "done"

        images.append({
            "filename": fname,
            "exists": os.path.exists(fpath),
            "prompt_en": PROMPTS[fname]["en"],
            "prompt_ko": PROMPTS[fname]["ko"],
            "has_clip": has_clip,
            "clip_name": clip_name,
            "status": status,
        })
    return images


def _do_generate(fname):
    """Generate a single video clip via Veo 3.0 API."""
    try:
        from google import genai
        from google.genai import types
    except ImportError:
        gen_status[fname] = "error:google-genai not installed"
        return

    clip_name = fname.replace(".jpg", ".mp4")
    clip_path = os.path.join(OUT_DIR, clip_name)

    if os.path.exists(clip_path):
        gen_status[fname] = "done"
        return

    img_path = os.path.join(IMG_DIR, fname)
    if not os.path.exists(img_path):
        gen_status[fname] = f"error:image not found"
        return

    with open(img_path, "rb") as f:
        img_data = f.read()

    prompt = PROMPTS.get(fname, {}).get("en", "")
    if not prompt:
        gen_status[fname] = "error:no prompt"
        return

    client = genai.Client(api_key=API_KEY)

    for model_idx, model in enumerate(MODELS):
        for retry in range(MAX_RETRIES):
            try:
                gen_status[fname] = f"generating:{model.split('-')[1]} 렌더링 대기중"

                op = client.models.generate_videos(
                    model=model,
                    prompt=prompt,
                    image=types.Image(image_bytes=img_data, mime_type="image/jpeg"),
                    config=types.GenerateVideosConfig(
                        aspect_ratio="16:9",
                        number_of_videos=1,
                    ),
                )

                elapsed = 0
                while not op.done:
                    time.sleep(10)
                    elapsed += 10
                    gen_status[fname] = f"generating:{model.split('-')[1]} 렌더링중 ({elapsed}s)"
                    op = client.operations.get(op)

                if op.result and op.result.generated_videos:
                    vid = op.result.generated_videos[0]
                    video_bytes = client.files.download(file=vid.video)
                    os.makedirs(OUT_DIR, exist_ok=True)
                    with open(clip_path, "wb") as f:
                        f.write(video_bytes)
                    gen_status[fname] = "done"
                    gen_cost["clips_generated"] += 1
                    gen_cost["session_clips"] += 1
                    gen_cost["session_cost"] += VEO3_COST
                    return
                else:
                    gen_status[fname] = "error:no video in result"
                    return

            except Exception as e:
                err = str(e)
                if "429" in err or "RESOURCE_EXHAUSTED" in err:
                    delay = RETRY_DELAYS[min(retry, len(RETRY_DELAYS) - 1)]
                    gen_status[fname] = f"rate-limit:{model.split('-')[1]} {delay}초 대기 ({retry+1}/{MAX_RETRIES})"
                    time.sleep(delay)
                    continue
                else:
                    gen_status[fname] = f"error:{err[:80]}"
                    return

        # All retries exhausted for this model, try next
        continue

    gen_status[fname] = "error:모든 모델 실패"


def generate_videos(filenames):
    """Sequential generation with lock."""
    with gen_lock:
        for fname in filenames:
            clip_path = os.path.join(OUT_DIR, fname.replace(".jpg", ".mp4"))
            if os.path.exists(clip_path):
                gen_status[fname] = "done"
                continue
            gen_status[fname] = "queued"

        for fname in filenames:
            if gen_status.get(fname) == "done":
                continue
            _do_generate(fname)
            time.sleep(2)


class MVHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass  # Suppress logs

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _json_response(self, data, code=200):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self._cors()
        self.end_headers()
        self.wfile.write(json.dumps(data, ensure_ascii=False).encode())

    def _file_response(self, path, content_type):
        if not os.path.exists(path):
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self._cors()
        self.end_headers()
        with open(path, "rb") as f:
            self.wfile.write(f.read())

    def do_OPTIONS(self):
        self.send_response(200)
        self._cors()
        self.end_headers()

    def do_GET(self):
        path = self.path.split("?")[0]

        if path in ("/", "/index.html"):
            self._file_response("index.html", "text/html")

        elif path == "/api/images":
            self._json_response(get_images_data())

        elif path == "/api/status":
            total = len(PROMPTS)
            done = sum(1 for s in gen_status.values() if s == "done")
            self._json_response({
                "status": dict(gen_status),
                "cost": {
                    "clips_generated": done,
                    "session_clips": gen_cost["session_clips"],
                    "session_cost_usd": gen_cost["session_cost"],
                    "total_estimated_usd": done * VEO3_COST,
                    "remaining_clips": total - done,
                    "remaining_cost_usd": (total - done) * VEO3_COST,
                    "per_clip_usd": VEO3_COST,
                },
            })

        elif path.startswith("/img/"):
            fname = path[5:]
            self._file_response(os.path.join(IMG_DIR, fname), "image/jpeg")

        elif path.startswith("/clip/"):
            fname = path[6:]
            self._file_response(os.path.join(OUT_DIR, fname), "video/mp4")

        else:
            self.send_error(404)

    def do_POST(self):
        if self.path == "/api/generate":
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length)) if length else {}
            filenames = body.get("filenames", [])

            if not filenames:
                self._json_response({"error": "no filenames"}, 400)
                return

            if not API_KEY:
                self._json_response({"error": "GOOGLE_API_KEY not set"}, 500)
                return

            # Clear previous errors
            for fname in filenames:
                old = gen_status.get(fname, "")
                if old.startswith("error") or old.startswith("rate-limit"):
                    gen_status.pop(fname, None)

            threading.Thread(target=generate_videos, args=(filenames,), daemon=True).start()
            self._json_response({"status": "started", "count": len(filenames)})

        else:
            self.send_error(404)


if __name__ == "__main__":
    os.makedirs(IMG_DIR, exist_ok=True)
    os.makedirs(OUT_DIR, exist_ok=True)
    load_prompts_from_file()

    if not API_KEY:
        print("WARNING: GOOGLE_API_KEY not set. Video generation will fail.")
        print("Set it with: export GOOGLE_API_KEY='your-key'")

    print(f"MV Clip Factory running at http://localhost:{PORT}")
    print(f"Images: {IMG_DIR}/ | Clips: {OUT_DIR}/")
    print(f"Prompts loaded: {len(PROMPTS)}")

    HTTPServer(("", PORT), MVHandler).serve_forever()

#!/usr/bin/env python3
"""
MV Hub Server — Multi-project MV Clip Factory
하위 폴더의 project.json을 자동 탐색하여 프로젝트를 등록합니다.

Usage:
  export GOOGLE_API_KEY='your-key'
  python3 hub_server.py

Open: http://localhost:8787
"""

import os
import sys
import json
import time
import threading
import hashlib
import subprocess
import re
import shutil
from http.server import HTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse, unquote

# ===== CONFIG =====
PORT = int(os.environ.get("MV_PORT", 8787))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
API_KEY = os.environ.get("GOOGLE_API_KEY", "")

# Veo pricing
MODELS = [
    "veo-3.0-generate-001",
    "veo-3.0-fast-generate-001",
    "veo-2.0-generate-001",
]
VEO3_COST = 0.50
MAX_RETRIES = 3
RETRY_DELAYS = [30, 60, 120]

# ===== PROJECT REGISTRY =====
projects = {}  # slug -> project_data


def discover_projects():
    """Scan subdirectories for project.json files."""
    global projects
    found = {}
    for entry in sorted(os.listdir(BASE_DIR)):
        proj_dir = os.path.join(BASE_DIR, entry)
        conf_path = os.path.join(proj_dir, "project.json")
        if os.path.isdir(proj_dir) and os.path.exists(conf_path):
            try:
                with open(conf_path) as f:
                    conf = json.load(f)
                slug = conf.get("slug", entry)
                conf["dir"] = proj_dir
                conf["folder"] = entry

                # Resolve dirs
                conf["_img_dir"] = os.path.join(proj_dir, conf.get("image_dir", "images"))
                conf["_clip_dir"] = os.path.join(proj_dir, conf.get("clip_dir", "clips"))
                os.makedirs(conf["_clip_dir"], exist_ok=True)

                # Load prompts
                prompts_file = os.path.join(proj_dir, conf.get("prompts_file", "prompts.json"))
                conf["_prompts"] = {}
                if os.path.exists(prompts_file):
                    with open(prompts_file) as f:
                        conf["_prompts"] = json.load(f)

                # Generation state
                conf["_gen_status"] = {}
                conf["_gen_cost"] = {"session_clips": 0, "session_cost": 0.0}
                conf["_gen_lock"] = threading.Lock()

                found[slug] = conf
            except Exception as e:
                print(f"  [WARN] {entry}/project.json 로드 실패: {e}")
    projects = found
    print(f"  프로젝트 {len(projects)}개 발견: {', '.join(projects.keys())}")


def get_project_images(proj):
    """Build image metadata for a project."""
    prompts = proj["_prompts"]
    img_dir = proj["_img_dir"]
    clip_dir = proj["_clip_dir"]
    status = proj["_gen_status"]
    images = []
    for fname in sorted(prompts.keys()):
        fpath = os.path.join(img_dir, fname)
        clip_name = fname.rsplit(".", 1)[0] + ".mp4"
        clip_path = os.path.join(clip_dir, clip_name)
        has_clip = os.path.exists(clip_path)

        st = status.get(fname, "idle")
        if has_clip and st != "done":
            status[fname] = "done"
            st = "done"

        images.append({
            "filename": fname,
            "exists": os.path.exists(fpath),
            "prompt_en": prompts[fname].get("en", ""),
            "prompt_ko": prompts[fname].get("ko", ""),
            "has_clip": has_clip,
            "clip_name": clip_name,
            "status": st,
        })
    return images


# ===== VIDEO GENERATION =====
def _do_generate(proj, fname):
    """Generate a single video clip via Veo API."""
    try:
        from google import genai
        from google.genai import types
    except ImportError:
        proj["_gen_status"][fname] = "error:google-genai not installed"
        return

    clip_name = fname.rsplit(".", 1)[0] + ".mp4"
    clip_path = os.path.join(proj["_clip_dir"], clip_name)

    if os.path.exists(clip_path):
        proj["_gen_status"][fname] = "done"
        return

    img_path = os.path.join(proj["_img_dir"], fname)
    if not os.path.exists(img_path):
        proj["_gen_status"][fname] = "error:image not found"
        return

    with open(img_path, "rb") as f:
        img_data = f.read()

    prompt = proj["_prompts"].get(fname, {}).get("en", "")
    if not prompt:
        proj["_gen_status"][fname] = "error:no prompt"
        return

    client = genai.Client(api_key=API_KEY)

    for model in MODELS:
        for retry in range(MAX_RETRIES):
            try:
                tag = model.split("-")[1]
                proj["_gen_status"][fname] = f"generating:{tag} 렌더링 대기중"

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
                poll_errors = 0
                while not op.done:
                    time.sleep(10)
                    elapsed += 10
                    proj["_gen_status"][fname] = f"generating:{tag} 렌더링중 ({elapsed}s)"
                    try:
                        op = client.operations.get(op)
                        poll_errors = 0
                    except Exception as poll_e:
                        poll_errors += 1
                        proj["_gen_status"][fname] = f"generating:{tag} 재연결 대기 ({poll_errors}/5)"
                        if poll_errors >= 5:
                            raise poll_e
                        time.sleep(15)

                if op.result and op.result.generated_videos:
                    vid = op.result.generated_videos[0]
                    video_bytes = None
                    for dl_try in range(3):
                        try:
                            proj["_gen_status"][fname] = f"generating:{tag} 다운로드중"
                            video_bytes = client.files.download(file=vid.video)
                            break
                        except Exception:
                            if dl_try < 2:
                                time.sleep(10)
                            else:
                                raise
                    with open(clip_path, "wb") as f:
                        f.write(video_bytes)
                    proj["_gen_status"][fname] = "done"
                    proj["_gen_cost"]["session_clips"] += 1
                    proj["_gen_cost"]["session_cost"] += VEO3_COST
                    return
                else:
                    proj["_gen_status"][fname] = "error:no video in result"
                    return

            except Exception as e:
                err = str(e)
                retryable = (
                    "429" in err or "RESOURCE_EXHAUSTED" in err
                    or "Connection reset" in err or "Errno 54" in err
                    or "UNEXPECTED_EOF" in err or "SSL" in err
                    or "ConnectionError" in err or "TimeoutError" in err
                    or "Errno 104" in err or "RemoteDisconnected" in err
                )
                if retryable:
                    delay = RETRY_DELAYS[min(retry, len(RETRY_DELAYS) - 1)]
                    reason = "rate-limit" if ("429" in err or "RESOURCE_EXHAUSTED" in err) else "reconnect"
                    proj["_gen_status"][fname] = f"{reason}:{tag} {delay}초 대기 ({retry+1}/{MAX_RETRIES})"
                    time.sleep(delay)
                    continue
                else:
                    proj["_gen_status"][fname] = f"error:{err[:80]}"
                    return
        continue

    proj["_gen_status"][fname] = "error:모든 모델 실패"


def generate_videos(proj, filenames):
    """Sequential generation with lock."""
    with proj["_gen_lock"]:
        for fname in filenames:
            clip_path = os.path.join(proj["_clip_dir"], fname.rsplit(".", 1)[0] + ".mp4")
            if os.path.exists(clip_path):
                proj["_gen_status"][fname] = "done"
                continue
            proj["_gen_status"][fname] = "queued"

        for fname in filenames:
            if proj["_gen_status"].get(fname) == "done":
                continue
            _do_generate(proj, fname)
            time.sleep(2)


# ===== WIZARD BACKEND =====
wizard_state = {}  # session_id -> state dict


def wizard_download(url):
    """Download YouTube video and return info."""
    match = re.search(r'(?:v=|youtu\.be/)([a-zA-Z0-9_-]{11})', url)
    if not match:
        return {"error": "유효한 YouTube URL이 아닙니다"}
    vid = match.group(1)

    dl_dir = os.path.join(BASE_DIR, "_wizard_temp", vid)
    os.makedirs(dl_dir, exist_ok=True)
    video_path = os.path.join(dl_dir, f"{vid}.mp4")

    if not os.path.exists(video_path):
        cmd = [
            "yt-dlp", "-f", "bestvideo[height<=720]+bestaudio/best[height<=720]",
            "--merge-output-format", "mp4", "-o", video_path, url
        ]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            return {"error": f"다운로드 실패: {r.stderr[:200]}"}

    probe = subprocess.run(
        ["ffprobe", "-v", "quiet", "-show_entries", "format=duration",
         "-of", "csv=p=0", video_path],
        capture_output=True, text=True
    )
    duration = float(probe.stdout.strip()) if probe.stdout.strip() else 0

    return {"video_id": vid, "path": video_path, "duration": round(duration, 1), "dir": dl_dir}


def wizard_extract_frames(vid, start=0, duration=10, fps=5):
    """Extract frames from video at given interval."""
    dl_dir = os.path.join(BASE_DIR, "_wizard_temp", vid)
    video_path = os.path.join(dl_dir, f"{vid}.mp4")
    frames_dir = os.path.join(dl_dir, "frames")

    if not os.path.exists(video_path):
        return {"error": "영상 파일을 찾을 수 없습니다"}

    if os.path.exists(frames_dir):
        shutil.rmtree(frames_dir)
    os.makedirs(frames_dir)

    cmd = [
        "ffmpeg", "-ss", str(start), "-i", video_path,
        "-t", str(duration), "-vf", f"fps={fps}",
        "-q:v", "2", os.path.join(frames_dir, "frame_%04d.jpg"), "-y"
    ]
    subprocess.run(cmd, capture_output=True, timeout=60)

    frames = sorted(f for f in os.listdir(frames_dir) if f.endswith(".jpg"))
    return {
        "count": len(frames),
        "frames": frames,
        "start": start,
        "duration": duration,
        "fps": fps,
    }


def wizard_detect_scenes(vid, start=0, duration=0, threshold=0.35):
    """Detect scene changes and extract 3 frames per scene."""
    dl_dir = os.path.join(BASE_DIR, "_wizard_temp", vid)
    video_path = os.path.join(dl_dir, f"{vid}.mp4")
    frames_dir = os.path.join(dl_dir, "frames")

    if not os.path.exists(video_path):
        return {"error": "영상 파일을 찾을 수 없습니다"}

    if os.path.exists(frames_dir):
        shutil.rmtree(frames_dir)
    os.makedirs(frames_dir)

    input_args = ["-i", video_path]
    if start > 0:
        input_args = ["-ss", str(start)] + input_args
    if duration > 0:
        input_args += ["-t", str(duration)]

    cmd = [
        "ffmpeg", *input_args,
        "-vf", f"select='gt(scene,{threshold})',showinfo",
        "-vsync", "vfr", "-f", "null", "-"
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)

    scene_times = [start]
    for line in r.stderr.split("\n"):
        if "pts_time:" in line:
            m = re.search(r'pts_time:(\d+\.?\d*)', line)
            if m:
                t = float(m.group(1)) + start
                scene_times.append(round(t, 2))

    if duration > 0:
        end_time = start + duration
    else:
        probe = subprocess.run(
            ["ffprobe", "-v", "quiet", "-show_entries", "format=duration",
             "-of", "csv=p=0", video_path],
            capture_output=True, text=True
        )
        end_time = float(probe.stdout.strip()) if probe.stdout.strip() else start + 60
    scene_times.append(end_time)
    scene_times = sorted(set(scene_times))

    scenes = []
    for i in range(len(scene_times) - 1):
        s_start = scene_times[i]
        s_end = scene_times[i + 1]
        s_dur = s_end - s_start
        if s_dur < 0.5:
            continue
        scenes.append({"start": s_start, "end": s_end, "duration": round(s_dur, 2)})

    all_frames = []
    for si, scene in enumerate(scenes):
        s_start = scene["start"]
        s_dur = scene["duration"]
        for fi, pct in enumerate([0.25, 0.50, 0.75]):
            t = s_start + s_dur * pct
            fname = f"scene_{si+1:03d}_{fi+1}.jpg"
            fpath = os.path.join(frames_dir, fname)
            cmd = [
                "ffmpeg", "-ss", str(t), "-i", video_path,
                "-frames:v", "1", "-q:v", "2", fpath, "-y"
            ]
            subprocess.run(cmd, capture_output=True, timeout=10)
            if os.path.exists(fpath):
                all_frames.append({
                    "filename": fname,
                    "scene": si + 1,
                    "time": round(t, 2),
                    "position": ["시작", "중간", "끝"][fi],
                })

    return {
        "scenes": len(scenes),
        "scene_list": scenes,
        "frames": all_frames,
        "total_frames": len(all_frames),
        "threshold": threshold,
    }


def wizard_convert_webtoon(vid, filenames):
    """Convert selected frames to webtoon style via Imagen."""
    try:
        from google import genai
        from google.genai import types
        from PIL import Image as PILImage
    except ImportError:
        return {"error": "google-genai 또는 Pillow 미설치"}

    dl_dir = os.path.join(BASE_DIR, "_wizard_temp", vid)
    frames_dir = os.path.join(dl_dir, "frames")
    webtoon_dir = os.path.join(dl_dir, "webtoon")
    os.makedirs(webtoon_dir, exist_ok=True)

    client = genai.Client(api_key=API_KEY)

    # 스타일 프롬프트 — 프로젝트에 맞게 수정하세요
    STYLE = (
        "Korean historical sageuk webtoon/manhwa illustration style, "
        "detailed ink linework with digital coloring, warm earth tones, "
        "muted color palette, cinematic 16:9 widescreen composition, "
        "dramatic lighting, film-quality atmosphere. "
        "Transform this movie screenshot into a webtoon illustration. "
        "Remove all text, subtitles, watermarks, and UI elements. "
        "Keep the exact same composition, camera angle, number of people, "
        "poses, and expressions from the original frame."
    )

    results = []
    for fname in filenames:
        src = os.path.join(frames_dir, fname)
        dst_name = fname.replace("frame_", "webtoon_").replace("scene_", "webtoon_")
        dst = os.path.join(webtoon_dir, dst_name)

        if os.path.exists(dst):
            results.append({"filename": dst_name, "status": "done"})
            continue

        with open(src, "rb") as f:
            ref_bytes = f.read()

        try:
            response = client.models.generate_images(
                model="imagen-4.0-generate-001",
                prompt=STYLE,
                reference_images=[types.RawReferenceImage(
                    reference_image=types.Image(image_bytes=ref_bytes, mime_type="image/jpeg"),
                    reference_id=0,
                    reference_type="STYLE",
                )],
                config=types.GenerateImagesConfig(
                    number_of_images=1,
                    aspect_ratio="16:9",
                    output_mime_type="image/jpeg",
                ),
            )

            if response.generated_images:
                import io
                img_bytes = response.generated_images[0].image.image_bytes
                img = PILImage.open(io.BytesIO(img_bytes))
                img.save(dst, "JPEG", quality=95)
                results.append({"filename": dst_name, "status": "done"})
            else:
                results.append({"filename": dst_name, "status": "error:no image"})
        except Exception as e:
            err = str(e)[:80]
            results.append({"filename": dst_name, "status": f"error:{err}"})

        time.sleep(3)

    return {"results": results, "webtoon_dir": webtoon_dir}


def wizard_create_project(vid, project_name, slug, color, webtoon_files):
    """Create a new project from wizard results."""
    dl_dir = os.path.join(BASE_DIR, "_wizard_temp", vid)
    webtoon_dir = os.path.join(dl_dir, "webtoon")

    proj_dir = os.path.join(BASE_DIR, slug)
    img_dir = os.path.join(proj_dir, "images")
    clip_dir = os.path.join(proj_dir, "clips")
    os.makedirs(img_dir, exist_ok=True)
    os.makedirs(clip_dir, exist_ok=True)

    prompts = {}
    for i, fname in enumerate(sorted(webtoon_files), 1):
        src = os.path.join(webtoon_dir, fname)
        new_name = f"{i:02d}_{fname.replace('webtoon_', '').replace('.jpg', '')}.jpg"
        dst = os.path.join(img_dir, new_name)
        if os.path.exists(src):
            shutil.copy2(src, dst)
            prompts[new_name] = {
                "en": "Animate this illustration. Gentle movement, atmospheric animation. 5 seconds.",
                "ko": "이 일러스트를 애니메이트. 부드러운 움직임, 분위기 있는 애니메이션. 5초."
            }

    with open(os.path.join(proj_dir, "prompts.json"), "w") as f:
        json.dump(prompts, f, indent=2, ensure_ascii=False)

    with open(os.path.join(proj_dir, "project.json"), "w") as f:
        json.dump({
            "name": project_name,
            "slug": slug,
            "color": color,
            "image_dir": "images",
            "clip_dir": "clips",
            "prompts_file": "prompts.json",
        }, f, indent=2, ensure_ascii=False)

    discover_projects()
    return {"slug": slug, "images": len(prompts)}


# ===== HTML BUILDERS =====
def build_hub_html():
    """Generate the hub landing page."""
    cards = ""
    for slug, proj in projects.items():
        total = len(proj["_prompts"])
        clip_dir = proj["_clip_dir"]
        done = len([f for f in os.listdir(clip_dir) if f.endswith(".mp4")]) if os.path.isdir(clip_dir) else 0
        pct = round(done / total * 100) if total > 0 else 0
        color = proj.get("color", "#4A90D9")

        proj_dir = proj["dir"]
        img_dir = proj["_img_dir"]
        clip_dir_path = proj["_clip_dir"]

        cards += f'''
      <div class="card" style="--accent-c:{color}">
        <div class="card-accent"></div>
        <a href="/{slug}/" class="card-link">
          <div class="card-top">
            <div class="card-emoji">🎬</div>
            <div class="card-pct">{pct}%</div>
          </div>
          <h2 class="card-title">{proj["name"]}</h2>
          <p class="card-sub">{proj.get("subtitle", "")}</p>
          <p class="card-desc">{proj.get("description", "")}</p>
          <div class="card-nums">
            <div class="card-num"><strong style="color:{color}">{done}</strong><small>완성 클립</small></div>
            <div class="card-num"><strong>{total}</strong><small>전체 이미지</small></div>
            <div class="card-num"><strong>${done * VEO3_COST:.0f}</strong><small>비용</small></div>
          </div>
          <div class="card-bar-wrap"><div class="card-bar-fill" style="width:{pct}%;background:linear-gradient(90deg,{color},{color}88)"></div></div>
        </a>
        <div class="card-folders">
          <a href="file://{proj_dir}" class="folder-link">📁 프로젝트</a>
          <a href="file://{img_dir}" class="folder-link">🖼 이미지</a>
          <a href="file://{clip_dir_path}" class="folder-link">🎬 클립</a>
        </div>
      </div>'''

    total_clips = sum(len([f for f in os.listdir(p["_clip_dir"]) if f.endswith(".mp4")]) if os.path.isdir(p["_clip_dir"]) else 0 for p in projects.values())
    total_images = sum(len(p["_prompts"]) for p in projects.values())

    return f'''<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>MV Clip Factory</title>
<link href="https://cdn.jsdelivr.net/gh/orioncactus/pretendard@v1.3.9/dist/web/variable/pretendardvariable-dynamic-subset.min.css" rel="stylesheet">
<style>
:root {{
  --bg: #FBF7F0; --bg2: #F5EFE6; --white: #ffffff;
  --text: #1a1a1a; --text2: #555; --text3: #999;
  --accent: #D4A853; --accent2: #4A90D9;
  --shadow: 0 4px 24px rgba(0,0,0,0.06);
  --shadow-hover: 0 12px 40px rgba(0,0,0,0.10);
  --radius: 20px;
}}
* {{ margin:0; padding:0; box-sizing:border-box; }}
body {{ font-family:'Pretendard Variable',-apple-system,sans-serif; background:var(--bg); color:var(--text); min-height:100vh; }}
::selection {{ background:var(--accent); color:#fff; }}
::-webkit-scrollbar {{ width:6px; }}
::-webkit-scrollbar-thumb {{ background:var(--accent); border-radius:3px; }}
a {{ text-decoration:none; color:inherit; }}

.nav {{ display:flex; align-items:center; justify-content:space-between; max-width:1100px; margin:0 auto; padding:20px 32px; }}
.nav-logo {{ font-size:18px; font-weight:900; color:var(--text); }}
.nav-logo span {{ color:var(--accent); }}
.nav-links {{ display:flex; gap:24px; align-items:center; }}
.nav-links a {{ font-size:13px; font-weight:600; color:var(--text2); transition:color 0.2s; }}
.nav-links a:hover {{ color:var(--accent); }}

.hero {{
  max-width:1100px; margin:0 auto; padding:40px 32px 60px;
  text-align:center; position:relative;
}}
.hero-badge {{ display:inline-block; padding:6px 18px; border-radius:20px; background:var(--white); font-size:11px; font-weight:700; color:var(--accent); letter-spacing:2px; box-shadow:var(--shadow); margin-bottom:24px; }}
.hero h1 {{ font-size:clamp(32px,7vw,56px); font-weight:900; line-height:1.15; letter-spacing:-1px; margin-bottom:16px; color:var(--text); }}
.hero h1 em {{ font-style:normal; color:var(--accent); }}
.hero p {{ font-size:15px; color:var(--text2); max-width:500px; margin:0 auto 40px; line-height:1.6; }}

.stats-row {{
  display:flex; justify-content:center; gap:2px; max-width:600px; margin:0 auto 60px;
  background:var(--white); border-radius:var(--radius); overflow:hidden; box-shadow:var(--shadow);
}}
.stat-item {{ flex:1; padding:24px 16px; text-align:center; transition:background 0.2s; }}
.stat-item:hover {{ background:var(--bg2); }}
.stat-val {{ font-size:28px; font-weight:900; color:var(--text); }}
.stat-val span {{ color:var(--accent); }}
.stat-lbl {{ font-size:10px; color:var(--text3); letter-spacing:1px; text-transform:uppercase; margin-top:4px; }}

.section-title {{ max-width:1100px; margin:0 auto; padding:0 32px 24px; font-size:24px; font-weight:800; }}
.grid {{ display:grid; grid-template-columns:repeat(auto-fill,minmax(420px,1fr)); gap:24px; max-width:1100px; margin:0 auto; padding:0 32px; }}
@media(max-width:500px) {{ .grid {{ grid-template-columns:1fr; }} }}

.card {{
  background:var(--white); border-radius:var(--radius); overflow:hidden;
  box-shadow:var(--shadow); transition:all 0.35s cubic-bezier(0.16,1,0.3,1);
  position:relative;
}}
.card:hover {{ transform:translateY(-6px); box-shadow:var(--shadow-hover); }}
.card-accent {{ height:4px; background:linear-gradient(90deg,var(--accent-c),transparent 80%); }}
.card-link {{ display:block; padding:28px 28px 0; }}
.card-top {{ display:flex; justify-content:space-between; align-items:center; margin-bottom:16px; }}
.card-pct {{
  font-size:13px; font-weight:800; padding:5px 14px; border-radius:10px;
  background:linear-gradient(135deg,var(--accent-c)15,var(--accent-c)08);
  color:var(--accent-c);
}}
.card-emoji {{ font-size:28px; }}
.card-title {{ font-size:22px; font-weight:800; margin-bottom:4px; color:var(--text); }}
.card-sub {{ font-size:12px; color:var(--text3); letter-spacing:0.5px; margin-bottom:10px; }}
.card-desc {{ font-size:13px; color:var(--text2); line-height:1.6; margin-bottom:24px; }}
.card-nums {{ display:flex; gap:20px; margin-bottom:20px; }}
.card-num {{ display:flex; flex-direction:column; }}
.card-num strong {{ font-size:22px; font-weight:900; color:var(--text); }}
.card-num small {{ font-size:10px; color:var(--text3); letter-spacing:1px; margin-top:2px; }}
.card-bar-wrap {{ height:6px; background:var(--bg); border-radius:3px; overflow:hidden; margin-bottom:0; }}
.card-bar-fill {{ height:100%; border-radius:3px; transition:width 1s; }}
.card-folders {{
  display:flex; gap:8px; padding:16px 28px 22px;
  border-top:1px solid var(--bg);
}}
.folder-link {{
  font-size:11px; font-weight:600; color:var(--text3); padding:6px 14px;
  border-radius:10px; background:var(--bg); border:none;
  text-decoration:none; transition:all 0.2s; white-space:nowrap;
}}
.folder-link:hover {{ background:var(--bg2); color:var(--text2); }}

.add-hint {{
  display:flex; align-items:center; justify-content:center; flex-direction:column;
  border:2px dashed rgba(0,0,0,0.08); border-radius:var(--radius);
  padding:48px 32px; color:var(--text3); font-size:13px; text-align:center; line-height:2;
}}
.add-hint code {{ background:var(--bg2); padding:2px 10px; border-radius:6px; font-size:11px; color:var(--text2); }}

.footer {{ text-align:center; padding:60px 24px 40px; color:var(--text3); font-size:11px; letter-spacing:1px; }}
.footer a {{ color:var(--accent); }}
</style>
</head>
<body>

<nav class="nav">
  <div class="nav-logo">MV <span>Factory</span></div>
  <div class="nav-links">
    <a href="/">프로젝트</a>
    <a href="/new" style="background:var(--accent);color:#fff;padding:8px 18px;border-radius:10px;font-weight:700">+ 새 MV 만들기</a>
  </div>
</nav>

<div class="hero">
  <div class="hero-badge">AI-POWERED PRODUCTION</div>
  <h1>뮤직비디오를<br><em>AI로 만듭니다</em></h1>
  <p>이미지에서 영상 클립까지, 전 과정 AI 파이프라인으로 제작하는 MV 팩토리</p>
</div>

<div class="stats-row">
  <div class="stat-item"><div class="stat-val">{len(projects)}</div><div class="stat-lbl">프로젝트</div></div>
  <div class="stat-item"><div class="stat-val">{total_images}</div><div class="stat-lbl">이미지</div></div>
  <div class="stat-item"><div class="stat-val"><span>{total_clips}</span></div><div class="stat-lbl">완성 클립</div></div>
  <div class="stat-item"><div class="stat-val">${total_clips * VEO3_COST:.0f}</div><div class="stat-lbl">누적 비용</div></div>
</div>

<div class="section-title">진행 중인 프로젝트</div>
<div class="grid">
  {cards}
  <div class="add-hint">
    <span style="font-size:32px;margin-bottom:12px">+</span>
    새 MV 추가하려면<br>
    하위 폴더에<br>
    <code>project.json</code> + <code>prompts.json</code> + <code>images/</code><br>
    를 넣고 서버를 재시작하세요
  </div>
</div>

<div class="footer">MV Clip Factory · Powered by <a href="#">Veo 3.0 + Imagen 4.0</a></div>
</body>
</html>'''


def build_project_html(proj, slug):
    """Generate the clip generator page for a project."""
    color = proj.get("color", "#4A90D9")
    name = proj.get("name", slug)
    subtitle = proj.get("subtitle", "")
    proj_dir = proj["dir"]
    img_dir = proj["_img_dir"]
    clip_dir_path = proj["_clip_dir"]

    return f'''<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{name} — MV Clip Generator</title>
<link href="https://cdn.jsdelivr.net/gh/orioncactus/pretendard@v1.3.9/dist/web/variable/pretendardvariable-dynamic-subset.min.css" rel="stylesheet">
<style>
:root {{
  --bg:#FBF7F0; --bg2:#F5EFE6; --white:#ffffff;
  --text:#1a1a1a; --text2:#555; --text3:#999;
  --accent:{color}; --accent-dim:{color}15;
  --red:#D94A4A; --green:#2EAA6F;
  --shadow:0 4px 24px rgba(0,0,0,0.06);
  --radius:16px;
}}
* {{ margin:0; padding:0; box-sizing:border-box; }}
body {{ font-family:'Pretendard Variable',sans-serif; background:var(--bg); color:var(--text); }}
::selection {{ background:var(--accent); color:#fff; }}
::-webkit-scrollbar {{ width:6px; }}
::-webkit-scrollbar-thumb {{ background:var(--accent); border-radius:3px; }}
a {{ text-decoration:none; color:inherit; }}

.header {{
  display:flex; align-items:center; gap:16px; flex-wrap:wrap;
  max-width:1100px; margin:0 auto; padding:24px 32px;
  border-bottom:1px solid rgba(0,0,0,0.06);
}}
.header-folders {{ display:flex; gap:6px; margin-left:auto; }}
.folder-btn {{ font-size:11px; font-weight:600; color:var(--text3); padding:7px 14px; border-radius:10px; background:var(--white); box-shadow:var(--shadow); border:none; transition:all 0.2s; white-space:nowrap; }}
.folder-btn:hover {{ color:var(--accent); box-shadow:0 4px 16px rgba(0,0,0,0.1); }}
.back {{ display:flex; align-items:center; gap:6px; padding:8px 16px; border-radius:10px; background:var(--white); box-shadow:var(--shadow); color:var(--text2); font-size:12px; font-weight:600; transition:all 0.2s; }}
.back:hover {{ color:var(--accent); }}
.header-text h1 {{ font-size:22px; font-weight:900; color:var(--text); }}
.header-text p {{ font-size:11px; color:var(--text3); letter-spacing:1px; margin-top:2px; }}

.stats-bar {{
  display:flex; justify-content:center; gap:2px; max-width:600px; margin:20px auto;
  background:var(--white); border-radius:var(--radius); overflow:hidden; box-shadow:var(--shadow);
}}
.stat {{ padding:18px 24px; text-align:center; flex:1; }}
.stat-num {{ font-size:22px; font-weight:900; color:var(--accent); }}
.stat-label {{ font-size:9px; color:var(--text3); letter-spacing:1px; margin-top:2px; text-transform:uppercase; }}

.toolbar {{
  display:flex; align-items:center; justify-content:space-between; max-width:1100px; margin:0 auto;
  padding:14px 32px; position:sticky; top:0; z-index:10;
  background:rgba(251,247,240,0.92); backdrop-filter:blur(20px);
  border-bottom:1px solid rgba(0,0,0,0.05);
}}
.pages {{ display:flex; gap:4px; align-items:center; }}
.page-btn {{ width:32px; height:32px; border-radius:10px; border:1px solid rgba(0,0,0,0.1); background:var(--white); color:var(--text2); font-size:12px; font-weight:600; cursor:pointer; transition:all 0.2s; }}
.page-btn.active {{ background:var(--accent); border-color:var(--accent); color:#fff; }}
.page-btn:hover {{ border-color:var(--accent); }}
.page-info {{ font-size:11px; color:var(--text3); margin-left:8px; }}

.actions {{ display:flex; gap:8px; align-items:center; }}
.sel-count {{ font-size:12px; color:var(--accent); font-weight:700; margin-right:8px; }}
.btn {{ padding:8px 18px; border-radius:10px; font-size:11px; font-weight:700; cursor:pointer; border:1px solid rgba(0,0,0,0.1); background:var(--white); color:var(--text2); transition:all 0.2s; }}
.btn:hover {{ border-color:var(--accent); color:var(--accent); }}
.btn-primary {{ background:var(--accent); border-color:var(--accent); color:#fff; box-shadow:0 2px 12px rgba(0,0,0,0.1); }}
.btn-primary:hover {{ filter:brightness(1.1); }}

.grid {{ display:grid; grid-template-columns:repeat(2,1fr); gap:16px; max-width:1100px; margin:0 auto; padding:20px 32px; }}
@media(max-width:900px) {{ .grid {{ grid-template-columns:1fr; }} }}

.card {{
  background:var(--white); border:1px solid rgba(0,0,0,0.06); border-radius:var(--radius);
  overflow:hidden; transition:all 0.3s; cursor:pointer; position:relative;
  box-shadow:var(--shadow);
}}
.card:hover {{ transform:translateY(-3px); box-shadow:0 8px 32px rgba(0,0,0,0.1); }}
.card.selected {{ border-color:var(--accent); box-shadow:0 0 0 3px var(--accent-dim),var(--shadow); }}

.card-check {{
  position:absolute; top:10px; left:10px; z-index:2; width:26px; height:26px; border-radius:50%;
  border:2px solid rgba(255,255,255,0.7); background:rgba(255,255,255,0.4); backdrop-filter:blur(8px);
  display:flex; align-items:center; justify-content:center; font-size:13px; color:transparent; transition:all 0.2s;
}}
.card.selected .card-check {{ background:var(--accent); border-color:var(--accent); color:#fff; }}

.card-status {{ position:absolute; top:10px; right:10px; z-index:2; padding:4px 12px; border-radius:8px; font-size:10px; font-weight:700; letter-spacing:0.5px; backdrop-filter:blur(8px); }}
.card-status.done {{ background:rgba(46,170,111,0.15); color:var(--green); }}
.card-status.generating {{ background:rgba(212,168,83,0.2); color:#B8860B; animation:pulse 1.5s infinite; }}
.card-status.queued {{ background:rgba(0,0,0,0.06); color:var(--text3); }}
.card-status.error {{ background:rgba(217,74,74,0.12); color:var(--red); }}
@keyframes pulse {{ 0%,100%{{ opacity:1; }} 50%{{ opacity:0.5; }} }}

.card-img {{ width:100%; aspect-ratio:16/9; object-fit:cover; display:block; background:var(--bg2); }}
.card-body {{ padding:14px 16px; }}
.card-name {{ font-size:13px; font-weight:700; color:var(--text); margin-bottom:4px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }}
.card-prompt {{ font-size:11px; color:var(--text3); line-height:1.5; display:-webkit-box; -webkit-line-clamp:2; -webkit-box-orient:vertical; overflow:hidden; }}

.empty {{ text-align:center; padding:80px 32px; color:var(--text3); }}
.empty-icon {{ font-size:48px; margin-bottom:16px; }}
</style>
</head>
<body>

<div class="header">
  <a href="/" class="back">&larr; Hub</a>
  <div class="header-text">
    <h1>{name}</h1>
    <p>{subtitle}</p>
  </div>
  <div class="header-folders">
    <a href="file://{proj_dir}" class="folder-btn">📁 프로젝트</a>
    <a href="file://{img_dir}" class="folder-btn">🖼 이미지</a>
    <a href="file://{clip_dir_path}" class="folder-btn">🎬 클립</a>
  </div>
</div>

<div class="stats-bar" id="statsBar">
  <div class="stat"><div class="stat-num" id="sDone">-</div><div class="stat-label">완성</div></div>
  <div class="stat"><div class="stat-num" id="sTotal">-</div><div class="stat-label">전체</div></div>
  <div class="stat"><div class="stat-num" id="sCost">-</div><div class="stat-label">비용</div></div>
  <div class="stat"><div class="stat-num" id="sRemain">-</div><div class="stat-label">잔여</div></div>
</div>

<div class="toolbar">
  <div class="pages" id="pages"></div>
  <div class="actions">
    <span class="sel-count" id="selCount"></span>
    <button class="btn" onclick="selectAll()">전체선택</button>
    <button class="btn" onclick="deselectAll()">해제</button>
    <button class="btn" onclick="retryIncomplete()" style="border-color:var(--accent);color:var(--accent)">미완성 전체생성</button>
    <button class="btn btn-primary" onclick="generateSelected()">생성 시작</button>
  </div>
</div>

<div class="grid" id="grid"></div>

<script>
const SLUG = "{slug}";
const PER_PAGE = 10;
let images = [];
let selected = new Set();
let page = 1;
let pollTimer = null;

async function loadImages() {{
  const res = await fetch(`/${{SLUG}}/api/images`);
  images = await res.json();
  renderPages();
  renderGrid();
  updateStats();
}}

function renderPages() {{
  const total = Math.ceil(images.length / PER_PAGE);
  const el = document.getElementById("pages");
  let h = "";
  for (let i = 1; i <= total; i++)
    h += `<button class="page-btn ${{i===page?'active':''}}" onclick="goPage(${{i}})">${{i}}</button>`;
  h += `<span class="page-info">${{images.length}}개 이미지</span>`;
  el.innerHTML = h;
}}

function goPage(p) {{ page = p; renderPages(); renderGrid(); }}

function renderGrid() {{
  const start = (page - 1) * PER_PAGE;
  const slice = images.slice(start, start + PER_PAGE);
  const el = document.getElementById("grid");

  if (!slice.length) {{
    el.innerHTML = '<div class="empty"><div class="empty-icon">📭</div>이미지가 없습니다</div>';
    return;
  }}

  el.innerHTML = slice.map(img => {{
    const sel = selected.has(img.filename) ? "selected" : "";
    let statusHtml = "";
    if (img.status === "done") statusHtml = '<div class="card-status done">완성</div>';
    else if (img.status.startsWith("generating")) statusHtml = `<div class="card-status generating">${{img.status.split(":")[1] || "생성중"}}</div>`;
    else if (img.status === "queued") statusHtml = '<div class="card-status queued">대기</div>';
    else if (img.status.startsWith("error")) statusHtml = `<div class="card-status error">${{img.status.split(":")[1] || "오류"}}</div>`;
    else if (img.status.startsWith("rate-limit")) statusHtml = `<div class="card-status generating">${{img.status.split(":")[1] || "제한"}}</div>`;

    return `<div class="card ${{sel}}" onclick="toggleSelect('${{img.filename}}')">
      <div class="card-check">✓</div>
      ${{statusHtml}}
      <img class="card-img" src="/${{SLUG}}/img/${{encodeURIComponent(img.filename)}}" loading="lazy" onerror="this.style.display='none'">
      <div class="card-body">
        <div class="card-name">${{img.filename}}</div>
        <div class="card-prompt">${{img.prompt_ko || img.prompt_en}}</div>
      </div>
    </div>`;
  }}).join("");
}}

function toggleSelect(fname) {{
  if (selected.has(fname)) selected.delete(fname);
  else selected.add(fname);
  renderGrid();
  document.getElementById("selCount").textContent = selected.size ? `${{selected.size}}개 선택` : "";
}}

function selectAll() {{
  const start = (page - 1) * PER_PAGE;
  images.slice(start, start + PER_PAGE).forEach(img => {{
    if (img.status !== "done") selected.add(img.filename);
  }});
  renderGrid();
  document.getElementById("selCount").textContent = selected.size ? `${{selected.size}}개 선택` : "";
}}

function deselectAll() {{
  selected.clear();
  renderGrid();
  document.getElementById("selCount").textContent = "";
}}

async function retryIncomplete() {{
  const incomplete = images.filter(i => !i.has_clip && i.status !== "done" && i.status !== "queued" && !i.status.startsWith("generating")).map(i => i.filename);
  if (!incomplete.length) return alert("미완성 클립이 없습니다");
  if (!confirm(`미완성 클립 ${{incomplete.length}}개를 생성합니다.`)) return;
  await fetch(`/${{SLUG}}/api/generate`, {{
    method: "POST",
    headers: {{"Content-Type": "application/json"}},
    body: JSON.stringify({{ filenames: incomplete }})
  }});
  if (pollTimer) {{ clearInterval(pollTimer); pollTimer = null; }}
  isActive = true;
  startPolling();
}}

async function generateSelected() {{
  if (!selected.size) return alert("이미지를 선택하세요");
  const filenames = [...selected];
  await fetch(`/${{SLUG}}/api/generate`, {{
    method: "POST",
    headers: {{"Content-Type": "application/json"}},
    body: JSON.stringify({{ filenames }})
  }});
  selected.clear();
  document.getElementById("selCount").textContent = "";
  if (pollTimer) {{ clearInterval(pollTimer); pollTimer = null; }}
  isActive = true;
  startPolling();
}}

const POLL_FAST = 3000;
const POLL_SLOW = 15000;
let isActive = false;

function startPolling() {{
  if (pollTimer) return;
  tick();
  pollTimer = setInterval(tick, isActive ? POLL_FAST : POLL_SLOW);
}}

async function tick() {{
  try {{
    const res = await fetch(`/${{SLUG}}/api/status`);
    const data = await res.json();

    images.forEach(img => {{
      if (data.status[img.filename]) {{
        const newStatus = data.status[img.filename];
        if (img.status !== newStatus) {{
          img.status = newStatus;
          if (newStatus === "done") img.has_clip = true;
        }}
      }}
    }});
    renderGrid();
    updateStats(data.cost);

    const wasActive = isActive;
    isActive = Object.values(data.status).some(s =>
      s.startsWith("generating") || s === "queued" || s.startsWith("rate-limit"));

    if (wasActive !== isActive) {{
      clearInterval(pollTimer);
      pollTimer = setInterval(tick, isActive ? POLL_FAST : POLL_SLOW);
    }}

    if (wasActive && !isActive) loadImages();
  }} catch(e) {{ /* network error */ }}
}}

function updateStats(cost) {{
  const done = images.filter(i => i.has_clip || i.status === "done").length;
  document.getElementById("sDone").textContent = cost ? cost.clips_generated : done;
  document.getElementById("sTotal").textContent = cost ? (cost.clips_generated + cost.remaining_clips) : images.length;
  document.getElementById("sCost").textContent = cost ? `$${{cost.total_estimated_usd.toFixed(1)}}` : `$${{(done * {VEO3_COST}).toFixed(1)}}`;
  document.getElementById("sRemain").textContent = cost ? cost.remaining_clips : (images.length - done);
}}

loadImages();
setTimeout(startPolling, 1000);
</script>
</body>
</html>'''


def build_wizard_html():
    return '''<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>새 MV 만들기 — Wizard</title>
<link href="https://cdn.jsdelivr.net/gh/orioncactus/pretendard@v1.3.9/dist/web/variable/pretendardvariable-dynamic-subset.min.css" rel="stylesheet">
<style>
:root { --bg:#FBF7F0; --bg2:#F5EFE6; --white:#fff; --text:#1a1a1a; --text2:#555; --text3:#999; --accent:#D4A853; --green:#2EAA6F; --red:#D94A4A; --shadow:0 4px 24px rgba(0,0,0,0.06); --radius:16px; }
* { margin:0; padding:0; box-sizing:border-box; }
body { font-family:'Pretendard Variable',sans-serif; background:var(--bg); color:var(--text); min-height:100vh; }
a { text-decoration:none; color:inherit; }

.top { display:flex; align-items:center; gap:16px; max-width:900px; margin:0 auto; padding:24px 32px; }
.top a { padding:8px 16px; border-radius:10px; background:var(--white); box-shadow:var(--shadow); color:var(--text2); font-size:12px; font-weight:600; }
.top h1 { font-size:20px; font-weight:900; }

.wizard { max-width:900px; margin:0 auto; padding:0 32px 60px; }

.steps { display:flex; gap:4px; margin-bottom:40px; }
.step-dot { flex:1; height:6px; border-radius:3px; background:var(--bg2); transition:background 0.3s; }
.step-dot.active { background:var(--accent); }
.step-dot.done { background:var(--green); }

.step-panel { display:none; }
.step-panel.active { display:block; }
.step-title { font-size:28px; font-weight:900; margin-bottom:8px; }
.step-desc { font-size:14px; color:var(--text2); margin-bottom:32px; line-height:1.6; }

.input-group { display:flex; gap:10px; margin-bottom:24px; }
.input-group input { flex:1; padding:14px 18px; border-radius:12px; border:1px solid rgba(0,0,0,0.1); font-size:14px; background:var(--white); box-shadow:var(--shadow); outline:none; font-family:inherit; }
.input-group input:focus { border-color:var(--accent); }
.input-row { display:flex; gap:12px; margin-bottom:16px; }
.input-row label { font-size:12px; font-weight:600; color:var(--text2); margin-bottom:4px; display:block; }
.input-row input, .input-row select { padding:10px 14px; border-radius:10px; border:1px solid rgba(0,0,0,0.1); font-size:13px; background:var(--white); font-family:inherit; outline:none; width:100%; }
.input-field { flex:1; }

.btn { padding:12px 28px; border-radius:12px; font-size:13px; font-weight:700; cursor:pointer; border:none; transition:all 0.2s; }
.btn-primary { background:var(--accent); color:#fff; box-shadow:0 2px 12px rgba(212,168,83,0.3); }
.btn-primary:hover { filter:brightness(1.1); }
.btn-secondary { background:var(--white); color:var(--text2); border:1px solid rgba(0,0,0,0.1); }
.btn-secondary:hover { border-color:var(--accent); color:var(--accent); }
.btn:disabled { opacity:0.5; cursor:not-allowed; }

.frame-grid { display:grid; grid-template-columns:repeat(auto-fill,minmax(180px,1fr)); gap:10px; margin:20px 0; }
.frame-item { position:relative; border-radius:10px; overflow:hidden; cursor:pointer; box-shadow:var(--shadow); transition:all 0.2s; border:3px solid transparent; }
.frame-item:hover { transform:translateY(-2px); }
.frame-item.selected { border-color:var(--accent); box-shadow:0 0 0 2px rgba(212,168,83,0.3); }
.frame-item img { width:100%; aspect-ratio:16/9; object-fit:cover; display:block; }
.frame-item .frame-check { position:absolute; top:6px; right:6px; width:22px; height:22px; border-radius:50%; background:rgba(255,255,255,0.6); backdrop-filter:blur(4px); display:flex; align-items:center; justify-content:center; font-size:12px; color:transparent; }
.frame-item.selected .frame-check { background:var(--accent); color:#fff; }
.frame-item .frame-label { position:absolute; bottom:0; left:0; right:0; padding:4px 8px; background:rgba(0,0,0,0.5); color:#fff; font-size:10px; font-weight:600; }

.compare-grid { display:grid; grid-template-columns:repeat(auto-fill,minmax(300px,1fr)); gap:16px; margin:20px 0; }
.compare-card { background:var(--white); border-radius:var(--radius); overflow:hidden; box-shadow:var(--shadow); }
.compare-imgs { display:flex; }
.compare-imgs img { width:50%; aspect-ratio:16/9; object-fit:cover; }
.compare-label { padding:10px 14px; font-size:12px; color:var(--text2); display:flex; justify-content:space-between; }
.compare-status { font-weight:700; }
.compare-status.done { color:var(--green); }
.compare-status.error { color:var(--red); }

.form-grid { display:grid; grid-template-columns:1fr 1fr; gap:16px; margin:20px 0; }
.form-grid .full { grid-column:1/-1; }
.form-field label { font-size:12px; font-weight:600; color:var(--text2); margin-bottom:6px; display:block; }
.form-field input { width:100%; padding:12px 16px; border-radius:10px; border:1px solid rgba(0,0,0,0.1); font-size:14px; background:var(--white); font-family:inherit; outline:none; }
.form-field input:focus { border-color:var(--accent); }

.loading { text-align:center; padding:40px; color:var(--text3); }
.spinner { display:inline-block; width:32px; height:32px; border:3px solid var(--bg2); border-top-color:var(--accent); border-radius:50%; animation:spin 0.8s linear infinite; margin-bottom:12px; }
@keyframes spin { to { transform:rotate(360deg); } }

.info-box { background:var(--white); border-radius:var(--radius); padding:20px 24px; box-shadow:var(--shadow); margin:16px 0; }
.info-row { display:flex; justify-content:space-between; padding:6px 0; font-size:13px; }
.info-row span:first-child { color:var(--text3); }
.info-row span:last-child { font-weight:700; }

.actions-bar { display:flex; gap:10px; margin-top:32px; justify-content:flex-end; }

.mode-btn { text-align:center; border:2px solid rgba(0,0,0,0.06) !important; transition:all 0.2s; }
.mode-btn.active { border-color:var(--accent) !important; background:rgba(212,168,83,0.06) !important; color:var(--text) !important; }
.mode-btn:not(.active) { opacity:0.6; }
</style>
</head>
<body>

<div class="top">
  <a href="/">&larr; Hub</a>
  <h1>새 MV 만들기</h1>
</div>

<div class="wizard">
  <div class="steps" id="stepsBar">
    <div class="step-dot active"></div>
    <div class="step-dot"></div>
    <div class="step-dot"></div>
    <div class="step-dot"></div>
    <div class="step-dot"></div>
  </div>

  <div class="step-panel active" id="step1">
    <div class="step-title">YouTube 레퍼런스 입력</div>
    <div class="step-desc">MV의 레퍼런스가 될 YouTube 영상 URL을 입력하세요.<br>영상을 다운로드하고 프레임을 추출합니다.</div>
    <div class="input-group">
      <input type="text" id="ytUrl" placeholder="https://youtu.be/... 또는 https://youtube.com/watch?v=..." />
      <button class="btn btn-primary" onclick="doDownload()">다운로드</button>
    </div>
    <div id="dlStatus"></div>
  </div>

  <div class="step-panel" id="step2">
    <div class="step-title">프레임 추출</div>
    <div class="step-desc">추출 방식을 선택하세요. <strong>씬 자동감지</strong>는 화면 전환을 인식해 각 씬당 3장을 추출합니다.</div>
    <div class="info-box" id="videoInfo"></div>
    <div style="display:flex;gap:8px;margin-bottom:20px">
      <button class="btn mode-btn active" id="modeScene" onclick="setMode('scene')" style="flex:1;padding:14px;border-radius:12px">
        <div style="font-weight:800">씬 자동감지</div>
        <div style="font-size:11px;color:var(--text3);margin-top:2px">화면 전환 인식</div>
      </button>
      <button class="btn mode-btn" id="modeInterval" onclick="setMode('interval')" style="flex:1;padding:14px;border-radius:12px">
        <div style="font-weight:800">일정 간격</div>
        <div style="font-size:11px;color:var(--text3);margin-top:2px">시간 간격으로 균등 추출</div>
      </button>
    </div>
    <div class="input-row">
      <div class="input-field"><label>시작 시간 (초)</label><input type="number" id="exStart" value="0" min="0" /></div>
      <div class="input-field"><label>길이 (초, 0=전체)</label><input type="number" id="exDuration" value="60" min="0" max="600" /></div>
      <div class="input-field" id="optThreshold"><label>감지 민감도</label>
        <select id="exThreshold">
          <option value="0.25">높음 (씬 많이)</option>
          <option value="0.35" selected>보통</option>
          <option value="0.50">낮음 (씬 적게)</option>
        </select>
      </div>
      <div class="input-field" id="optFps" style="display:none"><label>간격</label>
        <select id="exFps">
          <option value="2">0.5초</option>
          <option value="5" selected>0.2초</option>
          <option value="10">0.1초</option>
        </select>
      </div>
    </div>
    <button class="btn btn-primary" onclick="doExtract()">프레임 추출</button>
    <div id="exStatus"></div>
    <div id="sceneInfo" style="display:none"></div>
    <div class="frame-grid" id="frameGrid"></div>
    <div class="actions-bar" id="step2Actions" style="display:none">
      <span id="frameSelCount" style="font-size:13px;color:var(--accent);font-weight:700;margin-right:auto"></span>
      <button class="btn btn-secondary" onclick="selectAllFrames()">전체선택</button>
      <button class="btn btn-secondary" onclick="deselectAllFrames()">해제</button>
      <button class="btn btn-primary" onclick="goStep(3)">다음: 웹툰 변환 &rarr;</button>
    </div>
  </div>

  <div class="step-panel" id="step3">
    <div class="step-title">웹툰 스타일 변환</div>
    <div class="step-desc">선택한 프레임을 Imagen 4.0으로 웹툰 스타일로 변환합니다.</div>
    <div class="info-box">
      <div class="info-row"><span>선택된 프레임</span><span id="convertCount">0</span></div>
      <div class="info-row"><span>예상 소요 시간</span><span id="convertEta">-</span></div>
    </div>
    <button class="btn btn-primary" id="convertBtn" onclick="doConvert()">변환 시작</button>
    <div id="convertStatus"></div>
    <div class="compare-grid" id="compareGrid"></div>
    <div class="actions-bar" id="step3Actions" style="display:none">
      <button class="btn btn-primary" onclick="goStep(4)">다음: 프로젝트 생성 &rarr;</button>
    </div>
  </div>

  <div class="step-panel" id="step4">
    <div class="step-title">프로젝트 생성</div>
    <div class="step-desc">MV 프로젝트 정보를 입력하고 허브에 등록합니다.</div>
    <div class="form-grid">
      <div class="form-field full"><label>프로젝트 이름</label><input type="text" id="projName" placeholder="예: 강을 건너다" /></div>
      <div class="form-field"><label>슬러그 (영문, URL용)</label><input type="text" id="projSlug" placeholder="예: crossing-river" /></div>
      <div class="form-field"><label>테마 색상</label><input type="color" id="projColor" value="#D4A853" style="height:44px" /></div>
    </div>
    <div class="actions-bar">
      <button class="btn btn-primary" onclick="doCreateProject()">프로젝트 생성 &amp; 허브 등록</button>
    </div>
    <div id="createStatus"></div>
  </div>

  <div class="step-panel" id="step5">
    <div class="step-title">완료!</div>
    <div class="step-desc">프로젝트가 허브에 등록되었습니다.</div>
    <div class="info-box" id="doneInfo"></div>
    <div class="actions-bar">
      <a href="/" class="btn btn-secondary">허브로 돌아가기</a>
      <a id="goProjectBtn" href="#" class="btn btn-primary">프로젝트 열기 &rarr;</a>
    </div>
  </div>
</div>

<script>
let videoId = "";
let videoDuration = 0;
let selectedFrames = new Set();
let convertedFiles = [];
let currentStep = 1;
let extractMode = "scene";

function goStep(n) {
  currentStep = n;
  document.querySelectorAll(".step-panel").forEach((el, i) => {
    el.classList.toggle("active", i + 1 === n);
  });
  document.querySelectorAll(".step-dot").forEach((el, i) => {
    el.classList.remove("active", "done");
    if (i + 1 === n) el.classList.add("active");
    else if (i + 1 < n) el.classList.add("done");
  });
  if (n === 3) {
    document.getElementById("convertCount").textContent = selectedFrames.size + "장";
    document.getElementById("convertEta").textContent = `약 ${Math.ceil(selectedFrames.size * 8)}초`;
  }
}

async function doDownload() {
  const url = document.getElementById("ytUrl").value.trim();
  if (!url) return alert("URL을 입력하세요");
  const el = document.getElementById("dlStatus");
  el.innerHTML = '<div class="loading"><div class="spinner"></div><div>영상 다운로드 중... (최대 2분)</div></div>';

  const res = await fetch("/wizard/api/download", {
    method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({ url })
  });
  const data = await res.json();

  if (data.error) { el.innerHTML = `<div style="color:var(--red);margin-top:12px">${data.error}</div>`; return; }

  videoId = data.video_id;
  videoDuration = data.duration;
  el.innerHTML = `<div style="color:var(--green);margin-top:12px">다운로드 완료! (${data.duration}초)</div>`;

  setTimeout(() => {
    document.getElementById("videoInfo").innerHTML = `
      <div class="info-row"><span>Video ID</span><span>${videoId}</span></div>
      <div class="info-row"><span>영상 길이</span><span>${videoDuration}초 (${Math.floor(videoDuration/60)}분 ${Math.round(videoDuration%60)}초)</span></div>
    `;
    document.getElementById("exStart").max = videoDuration;
    goStep(2);
  }, 500);
}

function setMode(m) {
  extractMode = m;
  document.getElementById("modeScene").classList.toggle("active", m === "scene");
  document.getElementById("modeInterval").classList.toggle("active", m === "interval");
  document.getElementById("optThreshold").style.display = m === "scene" ? "" : "none";
  document.getElementById("optFps").style.display = m === "interval" ? "" : "none";
}

async function doExtract() {
  const start = parseFloat(document.getElementById("exStart").value);
  const duration = parseFloat(document.getElementById("exDuration").value);
  const el = document.getElementById("exStatus");
  const sceneInfoEl = document.getElementById("sceneInfo");

  const body = { video_id: videoId, start, duration, mode: extractMode };
  if (extractMode === "scene") {
    body.threshold = parseFloat(document.getElementById("exThreshold").value);
    el.innerHTML = '<div class="loading"><div class="spinner"></div><div>씬 감지 + 프레임 추출 중...</div></div>';
  } else {
    body.fps = parseInt(document.getElementById("exFps").value);
    el.innerHTML = '<div class="loading"><div class="spinner"></div><div>프레임 추출 중...</div></div>';
  }

  const res = await fetch("/wizard/api/extract", {
    method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify(body)
  });
  const data = await res.json();

  if (data.error) { el.innerHTML = `<div style="color:var(--red)">${data.error}</div>`; return; }

  selectedFrames.clear();
  const grid = document.getElementById("frameGrid");

  if (extractMode === "scene" && data.scenes) {
    el.innerHTML = `<div style="color:var(--green)">${data.scenes}개 씬 감지 → ${data.total_frames}개 프레임 추출</div>`;
    sceneInfoEl.style.display = "block";
    sceneInfoEl.innerHTML = `<div class="info-box"><div class="info-row"><span>감지된 씬</span><span>${data.scenes}개</span></div><div class="info-row"><span>추출 프레임</span><span>${data.total_frames}장 (씬당 3장)</span></div></div>`;

    let html = "";
    let currentScene = 0;
    data.frames.forEach(f => {
      if (f.scene !== currentScene) {
        if (currentScene > 0) html += '</div>';
        currentScene = f.scene;
        const sc = data.scene_list[f.scene - 1];
        const sm = Math.floor(sc.start/60), ss2 = Math.round(sc.start%60);
        html += `<div style="grid-column:1/-1;margin-top:16px;padding:8px 14px;background:var(--white);border-radius:10px;box-shadow:var(--shadow);font-size:13px;font-weight:700;display:flex;justify-content:space-between">
          <span>씬 ${f.scene} <span style="color:var(--text3);font-weight:400">${String(sm).padStart(2,'0')}:${String(ss2).padStart(2,'0')}</span></span>
          <span style="color:var(--text3);font-weight:400">${sc.duration}초</span>
        </div>`;
      }
      const mm = Math.floor(f.time/60), ss = Math.round(f.time%60);
      html += `<div class="frame-item" data-file="${f.filename}" onclick="toggleFrame('${f.filename}')">
        <div class="frame-check">✓</div>
        <img src="/wizard/frame/${videoId}/${f.filename}" loading="lazy" />
        <div class="frame-label">${String(mm).padStart(2,'0')}:${String(ss).padStart(2,'0')} · ${f.position}</div>
      </div>`;
    });
    grid.innerHTML = html;
  } else {
    sceneInfoEl.style.display = "none";
    const fps = parseInt(document.getElementById("exFps").value);
    el.innerHTML = `<div style="color:var(--green)">${data.count}개 프레임 추출 완료</div>`;
    grid.innerHTML = data.frames.map(f => {
      const t = start + (parseInt(f.match(/\\d+/)[0]) - 1) / fps;
      const mm = Math.floor(t/60), ss = Math.round(t%60);
      return `<div class="frame-item" data-file="${f}" onclick="toggleFrame('${f}')">
        <div class="frame-check">✓</div>
        <img src="/wizard/frame/${videoId}/${f}" loading="lazy" />
        <div class="frame-label">${String(mm).padStart(2,'0')}:${String(ss).padStart(2,'0')}</div>
      </div>`;
    }).join("");
  }

  document.getElementById("step2Actions").style.display = "flex";
  updateFrameCount();
}

function toggleFrame(f) {
  if (selectedFrames.has(f)) selectedFrames.delete(f);
  else selectedFrames.add(f);
  document.querySelectorAll(".frame-item").forEach(el => {
    el.classList.toggle("selected", selectedFrames.has(el.dataset.file));
  });
  updateFrameCount();
}
function selectAllFrames() { document.querySelectorAll(".frame-item").forEach(el => { selectedFrames.add(el.dataset.file); el.classList.add("selected"); }); updateFrameCount(); }
function deselectAllFrames() { selectedFrames.clear(); document.querySelectorAll(".frame-item").forEach(el => el.classList.remove("selected")); updateFrameCount(); }
function updateFrameCount() { document.getElementById("frameSelCount").textContent = selectedFrames.size ? `${selectedFrames.size}장 선택` : ""; }

async function doConvert() {
  if (!selectedFrames.size) return alert("프레임을 선택하세요");
  const btn = document.getElementById("convertBtn");
  btn.disabled = true;
  const el = document.getElementById("convertStatus");
  el.innerHTML = '<div class="loading"><div class="spinner"></div><div>웹툰 변환 중... (프레임당 ~8초)</div></div>';

  await fetch("/wizard/api/convert", {
    method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({ video_id: videoId, filenames: [...selectedFrames] })
  });

  const pollConvert = setInterval(async () => {
    const res = await fetch("/wizard/api/convert-status", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ video_id: videoId })
    });
    const data = await res.json();

    if (data.done_files.length > 0) {
      const grid = document.getElementById("compareGrid");
      grid.innerHTML = data.done_files.map(wf => {
        const origF = wf.replace("webtoon_", "frame_").replace("webtoon_", "scene_");
        return `<div class="compare-card">
          <div class="compare-imgs">
            <img src="/wizard/frame/${videoId}/${origF}" />
            <img src="/wizard/webtoon/${videoId}/${wf}" />
          </div>
          <div class="compare-label"><span>원본 → 웹툰</span><span class="compare-status done">완성</span></div>
        </div>`;
      }).join("");
      convertedFiles = data.done_files;
    }

    el.innerHTML = `<div style="color:var(--accent)">${data.done_files.length} / ${selectedFrames.size} 변환 완료</div>`;

    if (data.status === "done") {
      clearInterval(pollConvert);
      btn.disabled = false;
      el.innerHTML = `<div style="color:var(--green)">전체 변환 완료! (${data.done_files.length}장)</div>`;
      document.getElementById("step3Actions").style.display = "flex";
    }
  }, 3000);
}

async function doCreateProject() {
  const name = document.getElementById("projName").value.trim();
  const slug = document.getElementById("projSlug").value.trim();
  const color = document.getElementById("projColor").value;
  if (!name || !slug) return alert("프로젝트 이름과 슬러그를 입력하세요");

  const el = document.getElementById("createStatus");
  el.innerHTML = '<div class="loading"><div class="spinner"></div><div>프로젝트 생성 중...</div></div>';

  const res = await fetch("/wizard/api/create-project", {
    method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({ video_id: videoId, name, slug, color, webtoon_files: convertedFiles })
  });
  const data = await res.json();

  if (data.error) { el.innerHTML = `<div style="color:var(--red)">${data.error}</div>`; return; }

  el.innerHTML = "";
  document.getElementById("doneInfo").innerHTML = `
    <div class="info-row"><span>프로젝트</span><span>${name}</span></div>
    <div class="info-row"><span>이미지</span><span>${data.images}장</span></div>
    <div class="info-row"><span>URL</span><span>/${slug}/</span></div>
  `;
  document.getElementById("goProjectBtn").href = `/${slug}/`;
  goStep(5);
}
</script>
</body>
</html>'''


# ===== HTTP HANDLER =====
class HubHandler(SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _html(self, content):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self._cors()
        self.end_headers()
        self.wfile.write(content.encode("utf-8"))

    def _json(self, data, code=200):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self._cors()
        self.end_headers()
        self.wfile.write(json.dumps(data, ensure_ascii=False).encode("utf-8"))

    def _file(self, path, ctype):
        if not os.path.exists(path):
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self._cors()
        self.end_headers()
        with open(path, "rb") as f:
            self.wfile.write(f.read())

    def do_OPTIONS(self):
        self.send_response(200)
        self._cors()
        self.end_headers()

    def do_GET(self):
        path = unquote(urlparse(self.path).path)

        if path in ("/", "/index.html"):
            return self._html(build_hub_html())

        if path == "/api/projects":
            return self._json([{
                "slug": s, "name": p["name"],
                "subtitle": p.get("subtitle", ""),
                "color": p.get("color", "#4A90D9"),
                "total": len(p["_prompts"]),
                "done": len([f for f in os.listdir(p["_clip_dir"]) if f.endswith(".mp4")]) if os.path.isdir(p["_clip_dir"]) else 0,
            } for s, p in projects.items()])

        if path in ("/new", "/new/"):
            return self._html(build_wizard_html())

        if path.startswith("/wizard/frame/"):
            parts2 = path[len("/wizard/frame/"):].split("/", 1)
            if len(parts2) == 2:
                vid, fname = parts2
                fpath = os.path.join(BASE_DIR, "_wizard_temp", vid, "frames", fname)
                return self._file(fpath, "image/jpeg")

        if path.startswith("/wizard/webtoon/"):
            parts2 = path[len("/wizard/webtoon/"):].split("/", 1)
            if len(parts2) == 2:
                vid, fname = parts2
                fpath = os.path.join(BASE_DIR, "_wizard_temp", vid, "webtoon", fname)
                return self._file(fpath, "image/jpeg")

        parts = path.strip("/").split("/", 1)
        slug = parts[0]
        rest = "/" + parts[1] if len(parts) > 1 else "/"

        if slug not in projects:
            self.send_error(404, f"Project '{slug}' not found")
            return

        proj = projects[slug]

        if rest in ("/", "/index.html"):
            own_html = os.path.join(proj["dir"], "index.html")
            if os.path.exists(own_html):
                with open(own_html) as f:
                    content = f.read()
                content = content.replace('"/api/', f'"/{slug}/api/')
                content = content.replace("'/api/", f"'/{slug}/api/")
                content = content.replace('"/img/', f'"/{slug}/img/')
                content = content.replace("'/img/", f"'/{slug}/img/")
                content = content.replace('"/clip/', f'"/{slug}/clip/')
                content = content.replace("'/clip/", f"'/{slug}/clip/")
                inject = f'''<div style="position:fixed;top:16px;left:16px;z-index:100;display:flex;gap:6px;font-family:sans-serif;">
<a href="/" style="padding:8px 14px;border-radius:8px;background:#0a0a0a;border:1px solid rgba(255,255,255,0.06);color:#888;font-size:12px;font-weight:600;text-decoration:none;">&larr; Hub</a>
</div>'''
                content = content.replace("<body>", f"<body>{inject}")
                return self._html(content)
            else:
                return self._html(build_project_html(proj, slug))

        elif rest == "/api/images":
            return self._json(get_project_images(proj))

        elif rest == "/api/status":
            total = len(proj["_prompts"])
            clip_dir = proj["_clip_dir"]
            for fname in proj["_prompts"]:
                clip_name = fname.rsplit(".", 1)[0] + ".mp4"
                clip_path = os.path.join(clip_dir, clip_name)
                if os.path.exists(clip_path):
                    proj["_gen_status"][fname] = "done"
            done = sum(1 for s in proj["_gen_status"].values() if s == "done")
            return self._json({
                "status": dict(proj["_gen_status"]),
                "cost": {
                    "clips_generated": done,
                    "session_clips": proj["_gen_cost"]["session_clips"],
                    "session_cost_usd": proj["_gen_cost"]["session_cost"],
                    "total_estimated_usd": round(done * VEO3_COST, 2),
                    "remaining_clips": total - done,
                    "remaining_cost_usd": round((total - done) * VEO3_COST, 2),
                    "per_clip_usd": VEO3_COST,
                },
            })

        elif rest.startswith("/img/"):
            fname = rest[5:]
            return self._file(os.path.join(proj["_img_dir"], fname), "image/jpeg")

        elif rest.startswith("/clip/"):
            fname = rest[6:]
            return self._file(os.path.join(proj["_clip_dir"], fname), "video/mp4")

        else:
            self.send_error(404)

    def do_POST(self):
        path = unquote(urlparse(self.path).path)
        length = int(self.headers.get("Content-Length", 0))

        # Wizard endpoints
        if path == "/wizard/api/download":
            body = json.loads(self.rfile.read(length)) if length else {}
            url = body.get("url", "")
            if not url:
                return self._json({"error": "URL이 필요합니다"}, 400)
            result = wizard_download(url)
            return self._json(result)

        if path == "/wizard/api/extract":
            body = json.loads(self.rfile.read(length)) if length else {}
            vid = body.get("video_id", "")
            mode = body.get("mode", "interval")
            start = body.get("start", 0)
            duration = body.get("duration", 10)
            fps = body.get("fps", 5)
            threshold = body.get("threshold", 0.35)
            if mode == "scene":
                result = wizard_detect_scenes(vid, start, duration, threshold)
            else:
                result = wizard_extract_frames(vid, start, duration, fps)
            return self._json(result)

        if path == "/wizard/api/convert":
            body = json.loads(self.rfile.read(length)) if length else {}
            vid = body.get("video_id", "")
            filenames = body.get("filenames", [])
            if not vid or not filenames:
                return self._json({"error": "video_id와 filenames 필요"}, 400)
            def do_convert():
                wizard_state[vid] = {"status": "converting", "results": []}
                result = wizard_convert_webtoon(vid, filenames)
                wizard_state[vid] = {"status": "done", "results": result.get("results", [])}
            threading.Thread(target=do_convert, daemon=True).start()
            return self._json({"status": "started", "count": len(filenames)})

        if path == "/wizard/api/convert-status":
            body = json.loads(self.rfile.read(length)) if length else {}
            vid = body.get("video_id", "")
            state = wizard_state.get(vid, {"status": "idle", "results": []})
            wdir = os.path.join(BASE_DIR, "_wizard_temp", vid, "webtoon")
            done_files = sorted(os.listdir(wdir)) if os.path.isdir(wdir) else []
            return self._json({"status": state["status"], "results": state.get("results", []), "done_files": done_files})

        if path == "/wizard/api/create-project":
            body = json.loads(self.rfile.read(length)) if length else {}
            vid = body.get("video_id", "")
            name = body.get("name", "")
            slug = body.get("slug", "")
            color = body.get("color", "#4A90D9")
            webtoon_files = body.get("webtoon_files", [])
            if not all([vid, name, slug, webtoon_files]):
                return self._json({"error": "필수 필드 누락"}, 400)
            result = wizard_create_project(vid, name, slug, color, webtoon_files)
            return self._json(result)

        # Project endpoints
        parts = path.strip("/").split("/", 1)
        slug = parts[0]
        rest = "/" + parts[1] if len(parts) > 1 else "/"

        if slug not in projects:
            self._json({"error": "project not found"}, 404)
            return

        proj = projects[slug]

        if rest == "/api/generate":
            body = json.loads(self.rfile.read(length)) if length else {}
            filenames = body.get("filenames", [])

            if not filenames:
                return self._json({"error": "no filenames"}, 400)

            for fname in filenames:
                old = proj["_gen_status"].get(fname, "")
                if old.startswith("error") or old.startswith("rate-limit"):
                    proj["_gen_status"].pop(fname, None)

            threading.Thread(target=generate_videos, args=(proj, filenames), daemon=True).start()
            return self._json({"status": "started", "count": len(filenames)})

        else:
            self._json({"error": "not found"}, 404)


# ===== MAIN =====
if __name__ == "__main__":
    print("=" * 50)
    print("  MV Clip Factory — Hub Server")
    print(f"  http://localhost:{PORT}")
    print("=" * 50)

    discover_projects()

    if not API_KEY:
        print("\n  [WARN] GOOGLE_API_KEY 미설정. 영상 생성 불가.")
        print("  export GOOGLE_API_KEY='your-key' 로 설정하세요.")

    print(f"\n  서버 시작...")
    HTTPServer(("", PORT), HubHandler).serve_forever()

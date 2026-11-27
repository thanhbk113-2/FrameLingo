#!/usr/bin/env python3
"""
Local web app for translating speech-bubble text in videos.

Requires Python 3.9+, FFmpeg/FFprobe, and an image-capable Anthropic-compatible
model configured through .claude/settings.json or environment variables.
"""
import argparse, base64, glob, json, math, mimetypes, os, re, shutil, struct, subprocess, threading, unicodedata, uuid, webbrowser, zlib
import urllib.error, urllib.request
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse

BASE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.join(BASE, "workspace")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Lấy mẫu dày hơn: ~1 khung/giây, tối đa MAX_FRAMES khung (mỗi lô 4 khung = 1 lượt gọi AI)
MAX_FRAMES = 60
MIN_FRAME_INTERVAL = 1.0
# Lấy thêm khung ngay khi chữ/bong bóng mới hiện (để không sót câu ngắn); tổng khung tối đa gửi AI
MAX_TOTAL_FRAMES = 90
CHANGE_FPS = 10            # tần suất quét tìm chữ mới hiện
CHANGE_GRID = 16           # số ô theo cạnh dài của khung
CHANGE_MIN = 6             # chênh lệch tối thiểu của 1 ô (0-255) để coi là có thay đổi
CHANGE_RATIO = 3           # thay đổi phải gấp N lần các khung kề bên (loại chuyển động liên tục)
CHANGE_SETTLE = 0.15       # lấy khung sau thời điểm thay đổi một chút để chữ hiện rõ
# Căn mốc thời gian bằng so sánh điểm ảnh trong vùng chữ (không tốn lượt gọi AI)
REFINE_FPS = 15            # độ phân giải thời gian ≈ 0,07 giây
REFINE_W, REFINE_H = 48, 24
REFINE_DIFF = 14           # chênh lệch xám trung bình (0-255) coi là "chữ đã đổi"
REFINE_MARGIN = 0.08       # đệm thêm hai đầu để chắc chắn che kín chữ gốc
# Đo lại vùng chữ thật (AI hay đoán tọa độ lệch/hẹp)
BOX_GROW_X = 0.8           # được nới tối đa bao nhiêu lần chiều rộng box AI về mỗi bên
BOX_GROW_Y = 0.6
BOX_SCAN_WIDTH = 320
BOX_DIFF = 40              # điểm ảnh chênh hơn mức này giữa có chữ / không chữ = chữ gốc
BOX_MAX_CHANGE = 0.30      # >30% vùng quét thay đổi = chuyển cảnh/chuyển động -> không đo
BOX_STRIP_DENSITY = 0.02   # mật độ nét tối thiểu của dải bên cạnh để nới box
BOX_MAX_SCALE = 3.5        # box mới tối đa gấp 3,5 lần box AI mỗi chiều
BOX_MAX_FRAME = 0.9        # và không quá 90% chiều ngang khung hình
BOX_MAX_FRAME_H = 0.4      # không quá 40% chiều cao khung hình
BOX_FALLBACK_X = 0.20      # khi không đo được: nới lời thoại thêm 20% mỗi bên ngang
BOX_FALLBACK_Y = 0.15      # và 15% mỗi bên dọc
# Hệ số chiều cao dòng dùng chung cho cả tính toán bố cục lẫn drawtext (line_spacing=0)
LINE_HEIGHT = 1.35
# Giới hạn số mục trong bảng thuật ngữ gửi kèm mỗi lô để prompt không phình quá to
GLOSSARY_LIMIT = 60

# mã ngôn ngữ, tên hiển thị, tên tiếng Anh, mã Google Dịch
LANGS = [
    ("vi", "Tiếng Việt", "Vietnamese", "vi"),
    ("zh", "Tiếng Trung", "Chinese", "zh-CN"),
    ("en", "Tiếng Anh", "English", "en"),
    ("ja", "Tiếng Nhật", "Japanese", "ja"),
    ("ko", "Tiếng Hàn", "Korean", "ko"),
    ("th", "Tiếng Thái", "Thai", "th"),
    ("id", "Tiếng Indonesia", "Indonesian", "id"),
    ("fr", "Tiếng Pháp", "French", "fr"),
    ("es", "Tiếng Tây Ban Nha", "Spanish", "es"),
    ("pt", "Tiếng Bồ Đào Nha", "Portuguese", "pt"),
    ("de", "Tiếng Đức", "German", "de"),
    ("ru", "Tiếng Nga", "Russian", "ru"),
    ("hi", "Tiếng Hindi", "Hindi", "hi"),
    ("ar", "Tiếng Ả Rập", "Arabic", "ar"),
]
LANG = {l[0]: l for l in LANGS}

# Nhãn "người nói không rõ" theo ngôn ngữ đích (dùng cho SRT)
UNKNOWN_SPEAKER = {
    "vi": "Người nói không rõ", "zh": "未知说话人", "en": "Unknown speaker", "ja": "不明な話者",
    "ko": "알 수 없는 화자", "th": "ไม่ทราบผู้พูด", "id": "Pembicara tidak diketahui",
    "fr": "Locuteur inconnu", "es": "Hablante desconocido", "pt": "Falante desconhecido",
    "de": "Unbekannter Sprecher", "ru": "Неизвестный говорящий", "hi": "अज्ञात वक्ता",
    "ar": "متحدث غير معروف",
}

FILES = {}          # id -> thông tin file đã upload
AUDIO_FILES = {}    # id -> MP3 đã upload
JOBS = {}           # id -> Job


class Cancelled(Exception):
    pass


class Job:
    def __init__(self, kind):
        self.id = uuid.uuid4().hex[:12]
        self.kind = kind
        self.status = "running"      # running | done | error | cancelled
        self.progress = 0.0
        self.stage = "Đang bắt đầu…"
        self.result = None
        self.error = None
        self.cancel = False
        self.proc = None
        self.dir = os.path.join(WORK, "jobs", self.id)
        os.makedirs(self.dir, exist_ok=True)
        JOBS[self.id] = self

    def set(self, p=None, stage=None):
        if self.cancel:
            raise Cancelled()
        if p is not None:
            self.progress = max(self.progress, min(1.0, p))
        if stage:
            self.stage = stage

    def json(self):
        return dict(id=self.id, kind=self.kind, status=self.status, progress=self.progress,
                    stage=self.stage, result=self.result, error=self.error)


def start_job(kind, fn, payload):
    job = Job(kind)

    def run():
        try:
            fn(job, payload)
            if job.status == "running":
                job.progress, job.status = 1.0, "done"
        except Cancelled:
            job.status, job.stage = "cancelled", "Đã hủy"
        except Exception as e:  # noqa
            job.status, job.error = "error", str(e) or e.__class__.__name__

    threading.Thread(target=run, daemon=True).start()
    return job


def configure_ffmpeg_path():
    if shutil.which("ffmpeg") and shutil.which("ffprobe"):
        return
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        return
    package_root = os.path.join(local_app_data, "Microsoft", "WinGet", "Packages")
    bin_dirs = glob.glob(os.path.join(package_root, "Gyan.FFmpeg_*", "ffmpeg-*-full_build", "bin"))
    for bin_dir in sorted(bin_dirs, reverse=True):
        if os.path.isfile(os.path.join(bin_dir, "ffmpeg.exe")) and os.path.isfile(os.path.join(bin_dir, "ffprobe.exe")):
            os.environ["PATH"] = bin_dir + os.pathsep + os.environ.get("PATH", "")
            return


# --------------------------------------------------------------------------- ffprobe
def probe(path):
    out = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type,width,height",
         "-of", "json", path], creationflags=NO_WINDOW)
    j = json.loads(out)
    streams = j.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    return dict(duration=float(j["format"]["duration"]),
                has_audio=any(s.get("codec_type") == "audio" for s in streams),
                has_video=v is not None, width=(v or {}).get("width", 0), height=(v or {}).get("height", 0))


def probe_audio_codec(path):
    output = subprocess.check_output(
        ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=codec_name",
         "-of", "default=noprint_wrappers=1:nokey=1", path],
        creationflags=NO_WINDOW)
    return output.decode("ascii", "replace").strip()


# --------------------------------------------------------------------------- cấu hình AI (OmniRoute)
def load_llm_config():
    env, source = {}, "chưa cấu hình"
    cands = [os.path.join(BASE, ".claude", "settings.local.json"), os.path.join(BASE, ".claude", "settings.json"),
             os.path.join(os.getcwd(), ".claude", "settings.local.json"), os.path.join(os.getcwd(), ".claude", "settings.json"),
             os.path.join(os.path.expanduser("~"), ".claude", "settings.json")]
    for p in cands:
        try:
            e = json.load(open(p, encoding="utf-8")).get("env", {})
        except Exception:
            continue
        for k in ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_MODEL"):
            if k in e and k not in env:
                env[k] = e[k]
                source = ".claude/settings.json"
    for k in ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_MODEL"):
        if k not in env and os.environ.get(k):
            env[k] = os.environ[k]
            source = source if source != "chưa cấu hình" else "biến môi trường"
    return dict(base_url=env.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com"),
                token=env.get("ANTHROPIC_AUTH_TOKEN") or env.get("ANTHROPIC_API_KEY") or "",
                model=env.get("ANTHROPIC_MODEL", ""), source=source)


def llm_vision_call(cfg, content):
    if not cfg["model"]:
        raise RuntimeError("Chưa có tên model. Điền vào ô Model trong phần Cấu hình AI.")
    url = cfg["base_url"].rstrip("/") + "/v1/messages"
    body = json.dumps({"model": cfg["model"], "max_tokens": 4096,
                       "messages": [{"role": "user", "content": content}]}).encode()
    headers = {"content-type": "application/json", "anthropic-version": "2023-06-01"}
    if cfg["token"]:
        headers["x-api-key"] = cfg["token"]
        headers["authorization"] = "Bearer " + cfg["token"]
    try:
        with urllib.request.urlopen(urllib.request.Request(url, body, headers), timeout=180) as r:
            data = json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Cổng AI trả lỗi {e.code}: {e.read().decode('utf-8', 'replace')[:300]}")
    except urllib.error.URLError as e:
        raise RuntimeError(f"Không kết nối được {cfg['base_url']} (đã bật OmniRoute chưa?): {e.reason}")
    if isinstance(data.get("content"), list):
        return "".join(b.get("text", "") for b in data["content"] if b.get("type") == "text")
    if data.get("choices"):
        return data["choices"][0]["message"]["content"]
    raise RuntimeError("Phản hồi của cổng AI không đúng định dạng")


def parse_json_object(raw):
    raw = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.M).strip()
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end < 0:
        return None
    try:
        value = json.loads(raw[start:end + 1])
        return value if isinstance(value, dict) else None
    except json.JSONDecodeError:
        return None


# --------------------------------------------------------------------------- dịch chữ và hội thoại trong video
def norm_text(text):
    """Chuẩn hoá chữ gốc để so khớp giữa các khung (bỏ khoảng trắng, NFKC, không phân biệt hoa thường)."""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text)).casefold()


def frame_bubble_prompt(frame_ids, source, target, glossary=None, speakers=None):
    source_name = "any language (detect it)" if source == "auto" else LANG[source][2]
    prompt = (
        f"Translate visible on-screen text in these video frames from {source_name} to {LANG[target][2]}.\n"
        "Extract ONLY these kinds of text:\n"
        "- title: prominent headline, top banner, or large text overlay;\n"
        "- dialogue: text inside speech bubbles or dialogue captions;\n"
        "- character_label: short name labels next to people or characters.\n"
        "Ignore watermarks, channel handles, @usernames, platform logos/UI, timestamps and incidental "
        "background signs. Skip text you cannot read clearly; never invent text.\n\n"
        "For every item return:\n"
        "- kind: title | dialogue | character_label;\n"
        "- source: the exact original text as seen;\n"
        "- translation: natural and concise (casual, spoken style for dialogue), short enough to fit the "
        "original area; aim for no longer than about 1.3x the length of the original meaning. "
        "Never include the speaker name inside the translation;\n"
        "- speaker (dialogue only): the translated name of the character who says it, determined from the "
        "bubble pointer, character position and visible character labels. It must match that character's "
        "character_label translation exactly. Use \"\" if the speaker is unknown;\n"
        "- box: [left, top, right, bottom] as integers 0-1000 relative to the full frame. It is the smallest "
        "rectangle containing ALL original glyphs of the item, including outlines and shadows, plus about "
        "2% extra margin on every side. For dialogue, box covers the text only, not the whole bubble shape;\n"
        "- fill: dominant background color directly behind the text, #RRGGBB;\n"
        "- text_color: color of the original text, #RRGGBB.\n\n"
        "Consistency rules: the same source text appearing in several frames must have identical source, "
        "translation and speaker every time. Return every expected frame_id exactly once, using the frame_id "
        "printed immediately before each image; use \"items\": [] for a frame with no relevant text.\n\n"
        "Return ONLY JSON, no markdown, in this shape: "
        '{"frames":[{"frame_id":"f000000","items":[{"kind":"dialogue","source":"...","translation":"...",'
        '"speaker":"...","box":[100,200,500,450],"fill":"#ffffff","text_color":"#111111"}]}]}\n'
        f"Expected frame ids: {', '.join(frame_ids)}."
    )
    if glossary:
        prompt += ("\nTranslations already used earlier in this video. When the same source text appears, "
                   "reuse its translation EXACTLY: " + json.dumps(glossary, ensure_ascii=False))
    if speakers:
        prompt += ("\nSpeaker names already used (reuse exactly for the same character): "
                   + json.dumps(sorted(speakers), ensure_ascii=False))
    return prompt


def detect_text_changes(video_path, duration, width, height):
    """Tìm các thời điểm chữ/bong bóng vừa HIỆN RA: chia khung thành lưới ô, ô nào đổi đột ngột
    trong 1 khung rồi đứng yên (khác với chuyển động liên tục) thì coi là chữ mới xuất hiện.
    FFmpeg tự tính chênh lệch từng ô (tblend + scale area) nên rất nhẹ, không cần numpy."""
    if not width or not height:
        return []
    cols = max(2, round(CHANGE_GRID * min(1.0, width / height)))
    rows = max(2, round(CHANGE_GRID * min(1.0, height / width)))
    fps = CHANGE_FPS if duration <= 180 else CHANGE_FPS / 2
    command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", video_path, "-vf",
               f"fps={fps},scale=320:320:force_original_aspect_ratio=decrease,format=gray,"
               f"tblend=all_mode=difference,scale={cols}:{rows}:flags=area",
               "-f", "rawvideo", "-pix_fmt", "gray", "-"]
    result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=NO_WINDOW)
    if result.returncode:
        return []
    size = cols * rows
    diffs = [result.stdout[offset:offset + size] for offset in range(0, len(result.stdout) - size + 1, size)]
    candidates = []
    for index in range(1, len(diffs) - 1):
        for cell in range(size):
            value = diffs[index][cell]
            calm = max(diffs[index - 1][cell], diffs[index + 1][cell], 1)
            if value >= CHANGE_MIN and value >= CHANGE_RATIO * calm:
                # diffs[index] = khác biệt giữa khung index và index+1 -> chữ có từ khung index+1
                candidates.append((index + 1) / fps + CHANGE_SETTLE)
                break
    merged = []
    for timestamp in candidates:
        if timestamp < duration and (not merged or timestamp - merged[-1] > 0.4):
            merged.append(timestamp)
    return merged


def extract_sample_frames(video_path, output_dir, duration, width=0, height=0):
    """Lấy khung đều đặn (~1 khung/giây) CỘNG thêm khung ngay sau mỗi lần chữ/bong bóng mới hiện,
    để câu thoại ngắn hơn khoảng lấy mẫu không bị bỏ sót. Trả về [(path, thời_điểm)] và
    khoảng cách lớn nhất giữa hai khung liên tiếp (dùng làm ngưỡng gộp track)."""
    interval = max(MIN_FRAME_INTERVAL, duration / MAX_FRAMES)
    scale = "scale=960:960:force_original_aspect_ratio=decrease"
    command = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", video_path,
        "-vf", f"fps={1 / interval:.6f},{scale}",
        "-frames:v", str(MAX_FRAMES), "-q:v", "4", os.path.join(output_dir, "frame_%04d.jpg"),
    ]
    result = subprocess.run(command, cwd=output_dir, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
    if result.returncode:
        raise RuntimeError("Không lấy được khung hình video: " + result.stderr[-500:])
    paths = sorted(glob.glob(os.path.join(output_dir, "frame_*.jpg")))
    if not paths:
        raise RuntimeError("Video không có khung hình để phân tích.")
    frames = [(path, index * interval) for index, path in enumerate(paths)]
    regular_times = [timestamp for _, timestamp in frames]
    extra_budget = max(0, MAX_TOTAL_FRAMES - len(frames))
    extra_times = [timestamp for timestamp in detect_text_changes(video_path, duration, width, height)
                   # bỏ qua nếu đã có khung đều đặn ngay sau thời điểm này
                   if not any(timestamp - 0.05 <= regular <= timestamp + 0.3 for regular in regular_times)]
    if len(extra_times) > extra_budget:
        step = len(extra_times) / max(1, extra_budget)
        extra_times = [extra_times[int(index * step)] for index in range(extra_budget)]
    for index, timestamp in enumerate(extra_times):
        path = os.path.join(output_dir, f"extra_{index:04d}.jpg")
        subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{timestamp:.3f}",
                        "-i", video_path, "-frames:v", "1", "-vf", scale, "-q:v", "4", path],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=NO_WINDOW)
        if os.path.isfile(path):
            frames.append((path, timestamp))
    frames.sort(key=lambda item: item[1])
    gaps = [b[1] - a[1] for a, b in zip(frames, frames[1:])]
    return frames, max([interval] + gaps)


# --------------------------------------------------------------------------- căn thời gian chính xác
def read_region_frames(video_path, start, end, box, fps=REFINE_FPS):
    """Đọc vùng `box` của video trong [start, end] ở `fps` khung/giây, thu nhỏ thành ảnh xám
    REFINE_W x REFINE_H. Trả về [(thời_điểm, bytes)]."""
    start, end = max(0.0, start), max(start, end)
    if end - start < 1 / fps:
        return []
    left, top, right, bottom = box
    width, height = max(2, right - left), max(2, bottom - top)
    command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", f"{start:.3f}", "-t", f"{end - start:.3f}",
               "-i", video_path, "-vf",
               f"fps={fps},crop={width}:{height}:{left}:{top},scale={REFINE_W}:{REFINE_H},format=gray",
               "-f", "rawvideo", "-"]
    result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=NO_WINDOW)
    if result.returncode:
        return []
    size = REFINE_W * REFINE_H
    data = result.stdout
    return [(start + index / fps, data[offset:offset + size])
            for index, offset in enumerate(range(0, len(data) - size + 1, size))]


def region_diff(a, b, block=8):
    """Chênh lệch lớn nhất giữa các ô 8x8 trong vùng — nhạy cả khi chữ ngắn chỉ chiếm một góc."""
    worst = 0.0
    for block_top in range(0, REFINE_H, block):
        for block_left in range(0, REFINE_W, block):
            total = count = 0
            for y in range(block_top, min(REFINE_H, block_top + block)):
                row = y * REFINE_W
                for x in range(block_left, min(REFINE_W, block_left + block)):
                    total += abs(a[row + x] - b[row + x])
                    count += 1
            worst = max(worst, total / max(1, count))
    return worst


def read_gray_crop(video_path, timestamp, region, scale_width):
    left, top, right, bottom = region
    width, height = right - left, bottom - top
    scale_height = max(2, round(height * scale_width / max(1, width)))
    command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", f"{max(0.0, timestamp):.3f}",
               "-i", video_path, "-frames:v", "1", "-vf",
               f"crop={width}:{height}:{left}:{top},scale={scale_width}:{scale_height},format=gray",
               "-f", "rawvideo", "-"]
    result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=NO_WINDOW)
    if result.returncode or len(result.stdout) < scale_width * scale_height:
        return None, scale_height
    return result.stdout[:scale_width * scale_height], scale_height


def widen_unmeasured(event, width, height):
    """Không đo được vùng chữ thật (chữ hiện suốt video / chuyển cảnh) -> nới box lời thoại AI đoán
    thêm một khoảng dự phòng, vì AI hay đoán hẹp. Chỉ áp dụng một lần."""
    if event.get("kind") != "dialogue" or event.get("widened"):
        return event
    left, top, right, bottom = event["box"]
    grow_x, grow_y = round((right - left) * BOX_FALLBACK_X), round((bottom - top) * BOX_FALLBACK_Y)
    event["box"] = [max(0, left - grow_x), max(0, top - grow_y), min(width, right + grow_x), min(height, bottom + grow_y)]
    event["widened"] = True
    return event


def refine_event_box(video_path, event, width, height, duration, _depth=0):
    """AI đoán tọa độ thường lệch/hẹp. So khung CÓ chữ với khung CHƯA có (hoặc ĐÃ HẾT) chữ:
    những điểm ảnh khác nhau chính là chữ gốc. Nới box từ vùng AI đoán ra cho tới khi phủ hết
    các điểm đó. Chỉ nới rộng, không bao giờ thu hẹp box của AI."""
    original_box = event.setdefault("ai_box", list(event["box"]))   # box AI đoán ban đầu
    reference_times = []
    if event["start"] > 0.25:
        reference_times.append(event["start"] - 0.2)
    if event["end"] < duration - 0.25:
        reference_times.append(event["end"] + 0.2)
    if not reference_times:
        return widen_unmeasured(event, width, height)   # chữ hiện suốt video -> không có khung đối chiếu
    left, top, right, bottom = event["box"]
    box_w, box_h = right - left, bottom - top
    grow_x, grow_y = max(round(box_w * BOX_GROW_X), round(width * 0.10)), max(round(box_h * BOX_GROW_Y), round(height * 0.05))
    region = [max(0, left - grow_x), max(0, top - grow_y), min(width, right + grow_x), min(height, bottom + grow_y)]
    region_w = region[2] - region[0]
    if region_w < 4 or region[3] - region[1] < 4:
        return event
    scale_w = min(BOX_SCAN_WIDTH, region_w)
    with_text, scale_h = read_gray_crop(video_path, event["first_seen"], region, scale_w)
    if with_text is None:
        return event
    # Chọn khung đối chiếu CÙNG CẢNH (ít điểm ảnh thay đổi nhất). Nếu cả trước lẫn sau đều đổi
    # quá nhiều (chuyển cảnh, nhân vật chạy ngang) thì không đo được -> giữ box AI.
    mask = None
    for reference_time in reference_times:
        without_text, _ = read_gray_crop(video_path, reference_time, region, scale_w)
        if without_text is None:
            continue
        candidate = [abs(a - b) > BOX_DIFF for a, b in zip(with_text, without_text)]
        ratio = sum(candidate) / max(1, len(candidate))
        if ratio <= BOX_MAX_CHANGE and (mask is None or ratio < sum(mask) / len(mask)):
            mask = candidate
    if mask is None:
        return widen_unmeasured(event, width, height)
    factor = region_w / scale_w

    def count(x0, y0, x1, y1):
        return sum(mask[y * scale_w + x] for y in range(max(0, y0), min(scale_h, y1))
                   for x in range(max(0, x0), min(scale_w, x1)))

    def has_text(x0, y0, x1, y1):
        # dải bên cạnh phải có đủ mật độ nét chữ, không chỉ vài điểm nhiễu nén
        area = max(1, (min(scale_w, x1) - max(0, x0)) * (min(scale_h, y1) - max(0, y0)))
        return count(x0, y0, x1, y1) >= max(3, BOX_STRIP_DENSITY * area)

    # box AI đoán, quy về tọa độ ảnh quét
    bx0 = int((left - region[0]) / factor)
    by0 = int((top - region[1]) / factor)
    bx1 = min(scale_w, math.ceil((right - region[0]) / factor))
    by1 = min(scale_h, math.ceil((bottom - region[1]) / factor))
    if count(bx0, by0, bx1, by1) < 4:
        return event    # trong box không thấy chữ thay đổi -> không đủ tin cậy để nới
    gap = max(3, round(scale_w * 0.04))     # cho phép khoảng trống giữa các chữ/từ
    changed = True
    while changed:
        changed = False
        if bx0 > 0 and has_text(bx0 - gap, by0, bx0, by1):
            bx0, changed = max(0, bx0 - gap), True
        if bx1 < scale_w and has_text(bx1, by0, bx1 + gap, by1):
            bx1, changed = min(scale_w, bx1 + gap), True
        if by0 > 0 and has_text(bx0, by0 - gap, bx1, by0):
            by0, changed = max(0, by0 - gap), True
        if by1 < scale_h and has_text(bx0, by1, bx1, by1 + gap):
            by1, changed = min(scale_h, by1 + gap), True
    new_box = [min(left, region[0] + int(bx0 * factor)), min(top, region[1] + int(by0 * factor)),
               max(right, region[0] + math.ceil(bx1 * factor)), max(bottom, region[1] + math.ceil(by1 * factor))]
    # Chốt an toàn: box mới không được vượt quá một vùng giới hạn quanh box AI đoán
    # (tránh nới tràn màn hình khi có chuyển động); phần vượt bị cắt bỏ.
    ai_w, ai_h = original_box[2] - original_box[0], original_box[3] - original_box[1]
    extra_w = (min(width * BOX_MAX_FRAME, max(ai_w * BOX_MAX_SCALE, ai_w + width * 0.30)) - ai_w) / 2
    extra_h = (min(max(ai_h, height * BOX_MAX_FRAME_H), max(ai_h * BOX_MAX_SCALE, ai_h + height * 0.15)) - ai_h) / 2
    # cho phép lệch hẳn về một phía (AI hay đoán lệch), nhưng tổng kích thước vẫn bị giới hạn
    limit = [original_box[0] - 2 * extra_w, original_box[1] - 2 * extra_h,
             original_box[2] + 2 * extra_w, original_box[3] + 2 * extra_h]
    new_box = [max(new_box[0], limit[0]), max(new_box[1], limit[1]),
               min(new_box[2], limit[2]), min(new_box[3], limit[3])]
    if new_box[2] - new_box[0] > ai_w + 2 * extra_w:      # vẫn quá rộng -> giữ phía gần box AI
        new_box[0] = max(new_box[0], original_box[2] - ai_w - 2 * extra_w) if new_box[0] < original_box[0] else new_box[0]
        new_box[2] = min(new_box[2], new_box[0] + ai_w + 2 * extra_w)
    if new_box[3] - new_box[1] > ai_h + 2 * extra_h:
        new_box[1] = max(new_box[1], original_box[3] - ai_h - 2 * extra_h) if new_box[1] < original_box[1] else new_box[1]
        new_box[3] = min(new_box[3], new_box[1] + ai_h + 2 * extra_h)
    event["box"] = [int(new_box[0]), int(new_box[1]), math.ceil(new_box[2]), math.ceil(new_box[3])]
    # chữ vẫn chạm mép vùng quét (mà chưa tới mép khung hình) -> quét tiếp với vùng rộng hơn
    touches = ((bx0 == 0 and region[0] > 0) or (by0 == 0 and region[1] > 0)
               or (bx1 >= scale_w and region[2] < width) or (by1 >= scale_h and region[3] < height))
    if touches and _depth < 2:
        return refine_event_box(video_path, event, width, height, duration, _depth + 1)
    return event


def refine_event_timing(video_path, event, interval, duration):
    """Tìm đúng khoảnh khắc chữ gốc xuất hiện / biến mất trong vùng box bằng cách so điểm ảnh
    (không tốn lượt gọi AI). Khi không chắc (vùng có chuyển động mạnh), giữ mốc rộng cũ —
    thà bong bóng hiện sớm một chút còn hơn để lộ chữ gốc."""
    first, last = event["first_seen"], event["last_seen"]
    # --- mốc bắt đầu: lùi từ lúc thấy chữ lần đầu cho tới khi vùng chữ khác đi
    frames = read_region_frames(video_path, first - interval, first + 0.5 / REFINE_FPS, event["box"])
    if len(frames) >= 2:
        reference = frames[-1][1]
        start = frames[-1][0]
        for timestamp, pixels in reversed(frames[:-1]):
            if region_diff(pixels, reference) > REFINE_DIFF:
                break
            start = timestamp
        else:
            start = frames[0][0]    # không thấy thay đổi -> che từ đầu cửa sổ cho chắc
        if start < first:
            event["start"] = round(max(0.0, start - REFINE_MARGIN), 3)
    # --- mốc kết thúc: tiến từ lúc thấy chữ lần cuối cho tới khi vùng chữ khác đi
    frames = read_region_frames(video_path, last, min(duration, last + interval), event["box"])
    if len(frames) >= 2:
        reference = frames[0][1]
        end = frames[0][0]
        for timestamp, pixels in frames[1:]:
            if region_diff(pixels, reference) > REFINE_DIFF:
                break
            end = timestamp
        else:
            end = frames[-1][0]     # không thấy thay đổi -> che tới cuối cửa sổ cho chắc
        if end > last:
            event["end"] = round(min(duration, end + 1 / REFINE_FPS + REFINE_MARGIN), 3)
    if event["end"] <= event["start"]:
        event["end"] = round(min(duration, event["start"] + 1 / REFINE_FPS), 3)
    return event


def normalize_box(raw, width, height):
    if not isinstance(raw, list) or len(raw) != 4:
        return None
    try:
        values = [float(value) for value in raw]
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(value) for value in values):
        return None
    left, top, right, bottom = [max(0.0, min(1000.0, value)) for value in values]
    if right <= left or bottom <= top:
        return None
    return [round(left * width / 1000), round(top * height / 1000),
            round(right * width / 1000), round(bottom * height / 1000)]


def box_iou(a, b):
    left, top = max(a[0], b[0]), max(a[1], b[1])
    right, bottom = min(a[2], b[2]), min(a[3], b[3])
    intersection = max(0, right - left) * max(0, bottom - top)
    area_a = max(0, a[2] - a[0]) * max(0, a[3] - a[1])
    area_b = max(0, b[2] - b[0]) * max(0, b[3] - b[1])
    return intersection / max(1, area_a + area_b - intersection)


def most_common(values, default=""):
    values = [value for value in values if value]
    return Counter(values).most_common(1)[0][0] if values else default


def track_text_events(detections, interval, duration):
    """Gộp các lần phát hiện thành sự kiện theo chữ GỐC (không theo bản dịch),
    rồi chọn bản dịch / người nói / màu xuất hiện nhiều nhất trong track."""
    tracks = []
    for detection in sorted(detections, key=lambda item: item["time"]):
        best, best_score = None, 0.15
        key = norm_text(detection["source"])
        for track in tracks:
            previous = track[-1]
            if (norm_text(previous["source"]) == key
                    and previous["kind"] == detection["kind"]
                    and previous["time"] < detection["time"]
                    and detection["time"] - previous["time"] <= interval * 1.6):
                score = box_iou(previous["box"], detection["box"])
                if score > best_score:
                    best, best_score = track, score
        if best is None:
            tracks.append([detection])
        else:
            best.append(detection)
    events = []
    for track in tracks:
        boxes = [item["box"] for item in track]
        box = [min(value[0] for value in boxes), min(value[1] for value in boxes),
               max(value[2] for value in boxes), max(value[3] for value in boxes)]
        start = max(0.0, track[0]["time"] - interval / 2)
        end = min(duration, track[-1]["time"] + interval / 2)
        if end > start:
            events.append(dict(start=round(start, 3), end=round(end, 3), box=box,
                               first_seen=track[0]["time"], last_seen=track[-1]["time"],
                               kind=track[0]["kind"], source=track[0]["source"],
                               translation=most_common([item["translation"] for item in track]),
                               speaker=most_common([item["speaker"] for item in track]),
                               speaker_box=None,
                               fill=most_common([item["fill"] for item in track], "#ffffff"),
                               text_color=most_common([item["text_color"] for item in track], "#111111")))
    return sorted(events, key=lambda item: (item["start"], item["box"][1], item["box"][0]))


def srt_timestamp(seconds):
    milliseconds = max(0, round(seconds * 1000))
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    whole_seconds, milliseconds = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{whole_seconds:02d},{milliseconds:03d}"


def write_dialogue_srt(events, path, unknown_speaker="Unknown speaker"):
    with open(path, "w", encoding="utf-8-sig") as subtitle_file:
        for index, event in enumerate(events, 1):
            speaker = event["speaker"] or unknown_speaker
            subtitle_file.write(
                f"{index}\n{srt_timestamp(event['start'])} --> {srt_timestamp(event['end'])}\n"
                f"[{speaker}] {event['translation']}\n\n")


def job_bubbles(job, payload):
    video = FILES[payload["video_id"]]
    source, target = payload.get("src", "auto"), payload.get("tgt", "en")
    if source != "auto" and source not in LANG:
        raise RuntimeError("Ngôn ngữ nguồn không hợp lệ.")
    if target not in LANG:
        raise RuntimeError("Ngôn ngữ đích không hợp lệ.")
    unknown_speaker = UNKNOWN_SPEAKER.get(target, "Unknown speaker")
    cfg = load_llm_config()
    for key in ("base_url", "model", "token"):
        if payload.get("llm", {}).get(key):
            cfg[key] = payload["llm"][key]
    if not cfg["model"]:
        raise RuntimeError("Chưa cấu hình tên model AI. Mở phần Cấu hình AI và nhập model có hỗ trợ ảnh.")
    frames_dir = os.path.join(job.dir, "frames")
    os.makedirs(frames_dir, exist_ok=True)
    job.set(0.01, "Đang quét video tìm thời điểm chữ xuất hiện…")
    frames, interval = extract_sample_frames(video["path"], frames_dir, video["duration"],
                                             video["width"], video["height"])
    job.set(0.03, f"Đã lấy {len(frames)} khung hình; đang đọc tiêu đề, lời thoại và nhân vật…")
    detections = []
    glossary = {}        # norm(source) -> (source, translation) — bản dịch đầu tiên được giữ cố định
    speakers = set()
    pending_batches = [(offset, frames[offset:offset + 4]) for offset in range(0, len(frames), 4)]
    completed_frames = 0
    while pending_batches:
        job.set()
        offset, batch = pending_batches.pop(0)
        frame_ids = [f"f{offset + index:06d}" for index in range(len(batch))]
        recent_glossary = dict(list(glossary.values())[-GLOSSARY_LIMIT:])
        content = [{"type": "text", "text": frame_bubble_prompt(frame_ids, source, target,
                                                                recent_glossary, speakers)}]
        for frame_id, (path, timestamp) in zip(frame_ids, batch):
            with open(path, "rb") as frame:
                encoded = base64.b64encode(frame.read()).decode("ascii")
            content.append({"type": "text", "text": f"Frame id {frame_id}, sampled at {timestamp:.2f} seconds."})
            content.append({"type": "image", "source": {
                "type": "base64", "media_type": "image/jpeg", "data": encoded}})
        response = parse_json_object(llm_vision_call(cfg, content))
        if response is None or not isinstance(response.get("frames"), list):
            if len(batch) > 1:
                midpoint = len(batch) // 2
                pending_batches[0:0] = [
                    (offset, batch[:midpoint]),
                    (offset + midpoint, batch[midpoint:]),
                ]
                job.set(stage=f"AI trả JSON không hợp lệ; đang thử lại khung hình {offset + 1}–"
                               f"{offset + len(batch)} theo lô nhỏ hơn…")
                continue
            raise RuntimeError(
                f"AI vision trả về JSON không hợp lệ cho khung hình {offset + 1}. "
                "Có thể model trả lời bị cắt hoặc không theo định dạng yêu cầu; thử lại hoặc kiểm tra model/endpoint."
            )
        frame_times = {frame_id: timestamp for frame_id, (_, timestamp) in zip(frame_ids, batch)}
        for frame_result in response["frames"]:
            if not isinstance(frame_result, dict):
                continue
            timestamp = frame_times.get(frame_result.get("frame_id"))
            if timestamp is None or not isinstance(frame_result.get("items"), list):
                continue
            for item in frame_result["items"]:
                if not isinstance(item, dict):
                    continue
                kind = str(item.get("kind", ""))
                text = str(item.get("source", "")).strip()
                translation = str(item.get("translation", "")).strip()
                box = normalize_box(item.get("box"), video["width"], video["height"])
                if kind not in ("title", "dialogue", "character_label") or not text or not translation or not box:
                    continue
                fill = str(item.get("fill", "#ffffff"))
                text_color = str(item.get("text_color", "#111111"))
                if not re.fullmatch(r"#[0-9a-fA-F]{6}", fill):
                    fill = "#ffffff"
                if not re.fullmatch(r"#[0-9a-fA-F]{6}", text_color):
                    text_color = "#111111"
                speaker = str(item.get("speaker", "")).strip() if kind == "dialogue" else ""
                if speaker in UNKNOWN_SPEAKER.values():
                    speaker = ""
                glossary.setdefault(norm_text(text), (text, translation))
                if speaker:
                    speakers.add(speaker)
                detections.append(dict(time=timestamp, kind=kind, source=text, translation=translation,
                                       speaker=speaker, box=box, fill=fill.lower(),
                                       text_color=text_color.lower()))
        completed_frames += len(batch)
        job.set(0.03 + 0.92 * min(1, completed_frames / len(frames)),
                f"Đang phân tích khung hình {completed_frames}/{len(frames)}…")
    events = track_text_events(detections, interval, video["duration"])
    if not events:
        raise RuntimeError("Không tìm thấy tiêu đề, lời thoại hoặc nhãn nhân vật. Kiểm tra model có hỗ trợ ảnh hoặc thử video rõ hơn.")
    for index, event in enumerate(events):
        job.set(0.95 + 0.04 * index / len(events),
                f"Đang căn chính xác thời gian hiện/tắt chữ {index + 1}/{len(events)}…")
        try:
            refine_event_timing(video["path"], event, interval, video["duration"])
            refine_event_box(video["path"], event, video["width"], video["height"], video["duration"])
            # box rộng ra -> căn lại thời gian trên vùng mới cho chính xác
            refine_event_timing(video["path"], event, interval, video["duration"])
        except Cancelled:
            raise
        except Exception:   # noqa — lỗi căn chỉnh thì giữ mốc cũ
            pass
    events.sort(key=lambda item: (item["start"], item["box"][1], item["box"][0]))
    for event in events:
        if event["kind"] == "dialogue" and not event["speaker"]:
            event["speaker"] = unknown_speaker
    dialogues = [event for event in events if event["kind"] == "dialogue"]
    srt_name = os.path.splitext(video["name"])[0] + ".srt" if dialogues else None
    srt_path = os.path.join(job.dir, "translated.srt")
    if dialogues:
        write_dialogue_srt(dialogues, srt_path, unknown_speaker)
    job.result = dict(events=events, count=len(events), dialogue_count=len(dialogues),
                      srt_url=f"/api/download/{job.id}/srt" if dialogues else None, srt_name=srt_name)


def wrap_text(text, width, height, line_height_factor=LINE_HEIGHT):
    cjk = any(unicodedata.east_asian_width(char) in ("W", "F") for char in text)
    words = list(text) if cjk else text.split()
    width_factor = 1.0 if cjk else 0.64
    line_h_factor = line_height_factor
    fallback_lines = []
    for font_size in range(min(38, max(10, height // 2)), 7, -1):
        max_units = max(1, width / (font_size * width_factor))
        lines, current = [], ""
        for word in words:
            candidate = current + (" " if current and not cjk else "") + word
            if current and len(candidate) > max_units:
                lines.append(current)
                current = word
            else:
                current = candidate
        if current:
            lines.append(current)
        if not cjk and len(lines) > 1:
            previous_words, last_words = lines[-2].split(), lines[-1].split()
            if len(last_words) == 1 and len(previous_words) > 2:
                balanced_last = previous_words[-1] + " " + lines[-1]
                if len(balanced_last) <= max_units:
                    lines[-2] = " ".join(previous_words[:-1])
                    lines[-1] = balanced_last
        fallback_lines = lines
        if len(lines) * font_size * line_h_factor <= height and max(map(len, lines), default=0) <= max_units:
            return "\n".join(lines), font_size
    return "\n".join(fallback_lines) if fallback_lines else text, 8


def layout_bubble_text(text, source_box, width, height, max_width_ratio, max_height_ratio):
    left, top, right, bottom = source_box
    source_width, source_height = right - left, bottom - top
    line_height_factor = LINE_HEIGHT
    pad_x, pad_y = max(12, round(width * 0.02)), max(12, round(height * 0.035))
    max_width = min(width, max(round(width * max_width_ratio), source_width + 2 * pad_x))
    max_height = min(height, max(round(height * max_height_ratio), source_height + 2 * pad_y))
    wrapped, font_size = wrap_text(text, max(1, max_width - 2 * pad_x),
                                   max(1, max_height - 2 * pad_y), line_height_factor)
    cjk = any(unicodedata.east_asian_width(char) in ("W", "F") for char in text)
    longest_line = max((len(line) for line in wrapped.splitlines()), default=1)
    content_width = round(longest_line * font_size * (1 if cjk else 0.64))
    bubble_width = min(max_width, max(source_width + 2 * pad_x, content_width + 2 * pad_x))
    wrapped, font_size = wrap_text(text, max(1, bubble_width - 2 * pad_x),
                                   max(1, max_height - 2 * pad_y), line_height_factor)
    line_count = max(1, len(wrapped.splitlines()))
    content_height = math.ceil(line_count * font_size * line_height_factor)
    bubble_height = min(max_height, max(source_height + 2 * pad_y, content_height + 2 * pad_y))
    for _ in range(2):
        wrapped, font_size = wrap_text(text, max(1, bubble_width - 2 * pad_x),
                                       max(1, bubble_height - 2 * pad_y), line_height_factor)
        line_count = max(1, len(wrapped.splitlines()))
        content_height = math.ceil(line_count * font_size * line_height_factor)
        fitted_height = min(max_height, max(source_height + 2 * pad_y, content_height + 2 * pad_y))
        if fitted_height == bubble_height:
            break
        bubble_height = fitted_height
    center_x, center_y = (left + right) / 2, (top + bottom) / 2
    x = max(0, min(width - bubble_width, round(center_x - bubble_width / 2)))
    y = max(0, min(height - bubble_height, round(center_y - bubble_height / 2)))
    return [x, y, x + bubble_width, y + bubble_height], wrapped, font_size, pad_x, pad_y


def color_luminance(color):
    red, green, blue = (int(color[index:index + 2], 16) / 255 for index in (1, 3, 5))
    return 0.299 * red + 0.587 * green + 0.114 * blue


def readable_text_color(fill, text_color):
    """Giữ màu chữ gốc nếu đủ tương phản với nền; nếu không thì dùng đen/trắng."""
    if abs(color_luminance(fill) - color_luminance(text_color)) >= 0.4:
        return text_color
    return "#111111" if color_luminance(fill) > 0.5 else "#ffffff"


def png_chunk(kind, data):
    return (struct.pack(">I", len(data)) + kind + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff))


def write_round_rect_png(path, width, height, color):
    red, green, blue = (int(color[index:index + 2], 16) for index in (1, 3, 5))
    fill = bytes((red, green, blue, 255))
    transparent = b"\x00\x00\x00\x00"
    radius = min(12, max(3, min(width, height) // 6))
    rows = []
    for y in range(height):
        if y < radius:
            dy = radius - y - 0.5
            inset = max(0, math.ceil(radius - math.sqrt(max(0, radius * radius - dy * dy))))
        elif y >= height - radius:
            dy = y - (height - radius) + 0.5
            inset = max(0, math.ceil(radius - math.sqrt(max(0, radius * radius - dy * dy))))
        else:
            inset = 0
        inset = min(inset, width // 2)
        row = transparent * inset + fill * (width - 2 * inset) + transparent * inset
        rows.append(b"\x00" + row)
    image = (b"\x89PNG\r\n\x1a\n"
             + png_chunk(b"IHDR", struct.pack(">2I5B", width, height, 8, 6, 0, 0, 0))
             + png_chunk(b"IDAT", zlib.compress(b"".join(rows)))
             + png_chunk(b"IEND", b""))
    with open(path, "wb") as png_file:
        png_file.write(image)


def drawtext_font_option(text):
    font_dir = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
    cjk = any(unicodedata.east_asian_width(char) in ("W", "F") for char in text)
    preferred = ["msyhbd.ttc", "segoeuib.ttf", "segoeui.ttf", "arial.ttf"] if cjk else [
        "segoeuib.ttf", "segoeui.ttf", "msyhbd.ttc", "arial.ttf"]
    for filename in preferred:
        fontfile = os.path.join(font_dir, filename)
        if os.path.isfile(fontfile):
            return "fontfile='" + fontfile.replace("\\", "/").replace(":", r"\:") + "'"
    return "font='Arial'"


# --------------------------------------------------------------------------- bong bóng kiểu CapCut
LINE_H = 1.22          # chiều cao dòng so với cỡ chữ (dùng cho cả tính bố cục lẫn vẽ)
CHAR_W = 0.60          # độ rộng trung bình 1 ký tự Latin so với cỡ chữ (Segoe UI Bold)
CJK_W = 1.0

STYLE = {
    #            font min/max theo chiều cao khung, bề rộng tối đa, chiều cao tối đa, nền, chữ
    "dialogue":        dict(f_min=0.026, f_max=0.040, w=0.46, h=0.17, fill="#ffffff", ink="#111111", padx=0.60, pady=0.38),
    "title":           dict(f_min=0.030, f_max=0.046, w=0.94, h=0.14, fill="#ffd60a", ink="#111111", padx=0.70, pady=0.38),
    "character_label": dict(f_min=0.024, f_max=0.034, w=0.40, h=0.09, fill="#ffd60a", ink="#111111", padx=0.60, pady=0.32),
}


def is_cjk(text):
    return any(unicodedata.east_asian_width(c) in ("W", "F") for c in text)


def text_width(line, size):
    return sum(size * (CJK_W if unicodedata.east_asian_width(c) in ("W", "F") else CHAR_W) for c in line)


def wrap_lines(text, size, max_w):
    """Ngắt dòng theo từ (hoặc theo ký tự với CJK), cân bằng để dòng cuối không lẻ loi."""
    words = list(text) if is_cjk(text) else text.split()
    sep = "" if is_cjk(text) else " "
    lines, cur = [], ""
    for w in words:
        cand = cur + (sep if cur else "") + w
        if cur and text_width(cand, size) > max_w:
            lines.append(cur)
            cur = w
        else:
            cur = cand
    if cur:
        lines.append(cur)
    # cân bằng: thử đẩy từ cuối của dòng trên xuống dòng cuối nếu dòng cuối quá ngắn
    if sep and len(lines) > 1:
        a, b = lines[-2].split(), lines[-1].split()
        while len(a) > 2 and text_width(lines[-1], size) < text_width(lines[-2], size) * 0.45:
            cand = a[-1] + " " + lines[-1]
            if text_width(cand, size) > max_w:
                break
            lines[-1] = cand
            a = a[:-1]
            lines[-2] = " ".join(a)
    return lines


def layout_event(kind, text, src_box, W, H):
    """Trả về dict: box (khung bong bóng), lines, font, line_h.

    src_box là vùng chữ gốc cần che. Bong bóng luôn che kín src_box (có lề nhỏ)
    nhưng không phình to hơn mức cần cho bản dịch.
    """
    st = STYLE[kind]
    left, top, right, bottom = src_box
    sw, sh = right - left, bottom - top
    pad_x_k, pad_y_k = st["padx"], st["pady"]
    max_w = min(W * st["w"], W - 16)
    max_h = H * st["h"]

    # cỡ chữ khởi điểm theo chiều cao chữ gốc, kẹp theo khung hình
    font = max(H * st["f_min"], min(H * st["f_max"], sh * 0.72))
    font = int(round(font))
    while True:
        inner_w = max_w - 2 * pad_x_k * font
        lines = wrap_lines(text, font, inner_w)
        tw = max(text_width(l, font) for l in lines)
        th = len(lines) * font * LINE_H
        bw = tw + 2 * pad_x_k * font
        bh = th + 2 * pad_y_k * font
        if bh <= max_h or font <= 12:
            break
        font -= 1
    bw, bh = math.ceil(bw), math.ceil(bh)

    # che kín chữ gốc: lề ~2% chiều cao khung
    margin = max(4, round(H * 0.008))
    need_w, need_h = sw + 2 * margin, sh + 2 * margin
    bw, bh = max(bw, need_w), max(bh, need_h)
    bw, bh = min(bw, W), min(bh, H)

    cx, cy = (left + right) / 2, (top + bottom) / 2
    x = round(cx - bw / 2)
    y = round(cy - bh / 2)
    x = max(0, min(W - bw, x))
    y = max(0, min(H - bh, y))
    return dict(box=[x, y, x + bw, y + bh], lines=lines, font=font, line_h=font * LINE_H)


# --------------------------------------------------------------------------- PNG bo tròn có khử răng cưa
def _chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff)


def write_pill_png(path, w, h, color, radius=None):
    r8, g8, b8 = (int(color[i:i + 2], 16) for i in (1, 3, 5))
    radius = radius if radius is not None else min(h * 0.32, 26)
    radius = max(2.0, min(radius, w / 2, h / 2))
    rows = []
    for y in range(h):
        row = bytearray()
        dy = 0.0
        if y + 0.5 < radius:
            dy = radius - (y + 0.5)
        elif y + 0.5 > h - radius:
            dy = (y + 0.5) - (h - radius)
        for x in range(w):
            dx = 0.0
            if dy and x + 0.5 < radius:
                dx = radius - (x + 0.5)
            elif dy and x + 0.5 > w - radius:
                dx = (x + 0.5) - (w - radius)
            a = 255
            if dx and dy:
                a = int(max(0.0, min(1.0, radius - math.hypot(dx, dy) + 0.5)) * 255)
            row += bytes((r8, g8, b8, a))
        rows.append(b"\x00" + bytes(row))
    png = (b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", struct.pack(">2I5B", w, h, 8, 6, 0, 0, 0))
           + _chunk(b"IDAT", zlib.compress(b"".join(rows), 6)) + _chunk(b"IEND", b""))
    with open(path, "wb") as f:
        f.write(png)


def font_option(text):
    fd = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
    pref = ["segoeuib.ttf", "arialbd.ttf", "arial.ttf"] if not is_cjk(text) else ["msyhbd.ttc", "segoeuib.ttf", "arial.ttf"]
    for name in pref:
        p = os.path.join(fd, name)
        if os.path.isfile(p):
            return "fontfile='" + p.replace("\\", "/").replace(":", r"\:") + "'"
    for p in ("/usr/share/fonts/truetype/google-fonts/Poppins-Bold.ttf",
              "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):  # chỉ để chạy thử trên Linux
        if os.path.isfile(p):
            return "fontfile='" + p + "'"
    return "font='Arial'"


def build_filters(events, work_dir):
    """events: mỗi phần tử cần start, end, kind, translation, layout (kết quả layout_event).
    Trả về (filter_graph, overlay_paths) - cùng giao diện render_filter_graph cũ."""
    filters, overlays, prev = [], [], "[0:v]"
    for i, ev in enumerate(events):
        st = STYLE[ev["kind"]]
        x, y, x2, y2 = ev["layout"]["box"]
        w, h = x2 - x, y2 - y
        png = f"bubble_{i:03d}.png"
        write_pill_png(os.path.join(work_dir, png), w, h, st["fill"])
        overlays.append(png)
        en = f"enable='between(t,{ev['start']:.3f},{ev['end']:.3f})'"
        lab = f"[b{i}]"
        filters.append(f"{prev}[{len(overlays)}:v]overlay=x={x}:y={y}:eof_action=repeat:{en}{lab}")
        prev = lab
        lay = ev["layout"]
        fo = font_option(ev["translation"])
        n = len(lay["lines"])
        block_h = n * lay["line_h"]
        top = y + (h - block_h) / 2
        for k, line in enumerate(lay["lines"]):
            txt = f"bubble_{i:03d}_{k}.txt"
            with open(os.path.join(work_dir, txt), "w", encoding="utf-8") as f:
                f.write(line)
            out = "[vout]" if (i == len(events) - 1 and k == n - 1) else f"[t{i}_{k}]"
            # căn giữa theo chiều ngang bằng text_w thật; chiều dọc căn theo hộp dòng cố định
            ty = top + k * lay["line_h"] + (lay["line_h"] - lay["font"] * 1.0) / 2 - lay["font"] * 0.08
            filters.append(f"{prev}drawtext={fo}:textfile={txt}:expansion=none:fontsize={lay['font']}:"
                           f"fontcolor={st['ink']}:x={x}+({w}-text_w)/2:y={ty:.1f}:{en}{out}")
            prev = out
    return ";\n".join(filters), overlays


def render_filter_graph(events, work_dir):
    return build_filters(events, work_dir)


def clean_text_events(raw, duration, width, height):
    cleaned = []
    for event in raw:
        if (not isinstance(event, dict) or event.get("kind") not in ("title", "dialogue", "character_label")
                or not isinstance(event.get("box"), list) or len(event["box"]) != 4):
            continue
        try:
            start, end = float(event["start"]), float(event["end"])
            box = [int(value) for value in event["box"]]
            translation = str(event["translation"]).strip()
            fill = str(event["fill"])
        except (KeyError, TypeError, ValueError):
            continue
        text_color = str(event.get("text_color", "#111111"))
        speaker = str(event.get("speaker", "")).strip()
        if (not math.isfinite(start) or not math.isfinite(end) or not translation or len(translation) > 500
                or not re.fullmatch(r"#[0-9a-fA-F]{6}", fill)
                or not re.fullmatch(r"#[0-9a-fA-F]{6}", text_color)):
            continue
        left, top, right, bottom = box
        start, end = max(0.0, start), min(duration, end)
        if (end <= start or left < 0 or top < 0 or right > width or bottom > height
                or right - left < 8 or bottom - top < 8):
            continue
        box_width, box_height = right - left, bottom - top
        source_box = [left, top, right, bottom]
        if event["kind"] == "title":
            pad_x, pad_y = max(4, round(box_width * 0.12)), max(3, round(box_height * 0.25))
        elif event["kind"] == "dialogue":
            pad_x, pad_y = max(6, round(box_width * 0.08)), max(5, round(box_height * 0.15))
        else:
            pad_x, pad_y = max(4, round(box_width * 0.10)), max(3, round(box_height * 0.22))
        box = [max(0, left - pad_x), max(0, top - pad_y),
               min(width, right + pad_x), min(height, bottom + pad_y)]
        render_text, render_font_size = None, None
        render_padding_x, render_padding_y = None, None
        speaker_box = event.get("speaker_box")
        if event["kind"] == "dialogue":
            try:
                speaker_box = [int(value) for value in speaker_box]
                if (len(speaker_box) != 4 or speaker_box[0] < 0 or speaker_box[1] < 0
                        or speaker_box[2] > width or speaker_box[3] > height
                        or speaker_box[2] <= speaker_box[0] or speaker_box[3] <= speaker_box[1]):
                    speaker_box = source_box
            except (TypeError, ValueError):
                speaker_box = source_box
        layout = layout_event(event["kind"], translation, source_box, width, height)
        render_box = layout["box"]
        cleaned.append(dict(start=start, end=end, box=box, translation=translation, fill=fill.lower(),
                            text_color=text_color.lower(), kind=event["kind"],
                            speaker=speaker if event["kind"] == "dialogue" else "",
                            speaker_box=speaker_box if event["kind"] == "dialogue" else None,
                            render_box=render_box, layout=layout, render_text=render_text,
                            render_font_size=render_font_size, render_padding_x=render_padding_x,
                            render_padding_y=render_padding_y))
    return cleaned


def job_bubble_render(job, payload):
    video = FILES[payload["video_id"]]
    raw_events = payload.get("events")
    if not isinstance(raw_events, list):
        raise RuntimeError("Chưa có kết quả dịch chữ để xuất video.")
    events = clean_text_events(raw_events, video["duration"], video["width"], video["height"])
    if not events:
        raise RuntimeError("Chưa có kết quả dịch chữ để xuất video.")
    audio_id = payload.get("audio_id")
    audio = AUDIO_FILES.get(audio_id) if audio_id else None
    audio_mode = payload.get("audio_mode", "mix")
    if audio_id and not audio:
        raise RuntimeError("MP3 đã tải lên không còn trong máy chủ. Hãy chọn lại file.")
    if audio and audio_mode not in ("replace", "mix"):
        raise RuntimeError("Chế độ âm thanh không hợp lệ.")
    graph, overlay_paths = render_filter_graph(events, job.dir)
    audio_input_index = 1 + len(overlay_paths)
    if audio:
        duration = f"{video['duration']:.3f}"
        if audio_mode == "replace" or not video["has_audio"]:
            graph += (f";[{audio_input_index}:a:0]atrim=duration={duration},"
                      "asetpts=PTS-STARTPTS[aout]")
        else:
            graph += (f";[0:a:0]atrim=duration={duration},asetpts=PTS-STARTPTS[original_audio];"
                      f"[{audio_input_index}:a:0]atrim=duration={duration},asetpts=PTS-STARTPTS[music_audio];"
                      "[original_audio][music_audio]amix=inputs=2:duration=first:dropout_transition=0[aout]")
    out_path = os.path.join(job.dir, "output.mp4")
    command = [
        "ffmpeg", "-y", "-hide_banner", "-nostats", "-loglevel", "error", "-progress", "pipe:1",
        "-i", video["path"],
    ]
    for overlay_path in overlay_paths:
        command.extend(["-loop", "1", "-framerate", "30", "-i", os.path.join(job.dir, overlay_path)])
    if audio:
        command.extend(["-i", audio["path"]])
    audio_map = ["-map", "[aout]"] if audio else ["-map", "0:a?"]
    command.extend([
        "-filter_complex", graph, "-map", "[vout]", *audio_map,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k", "-t", f"{video['duration']:.3f}", "-movflags", "+faststart", out_path,
    ])
    job.set(0.0, "Đang ghi đè bản dịch lên video…")
    proc = subprocess.Popen(command, cwd=job.dir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
    job.proc = proc
    tail = []
    for line in proc.stdout:
        line = line.strip()
        match = re.match(r"^out_time_(?:us|ms)=(\d+)$", line)
        if match:
            try:
                job.set(int(match.group(1)) / 1e6 / video["duration"] * 0.99,
                        "Đang ghi đè bản dịch lên video…")
            except Cancelled:
                proc.terminate()
                proc.wait()
                raise
        elif not re.match(r"^\w+=", line) and line:
            tail.append(line)
    proc.wait()
    if job.cancel:
        raise Cancelled()
    if proc.returncode != 0 or not os.path.exists(out_path):
        raise RuntimeError("ffmpeg lỗi: " + " | ".join(tail[-6:]))
    base = os.path.splitext(video["name"])[0]
    job.result = dict(video_url=f"/api/download/{job.id}/video",
                      name=base + "_translated.mp4", size=os.path.getsize(out_path))
    job.stage = "Hoàn tất"


# --------------------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def json(self, obj, code=200):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def err(self, msg, code=400):
        self.json({"error": msg}, code)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def send_file(self, path, name=None, download=False, ctype=None):
        size = os.path.getsize(path)
        start, end, status = 0, size - 1, 200
        m = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range") or "")
        if m and (m.group(1) or m.group(2)):
            a, b = m.groups()
            if a == "":
                start = max(0, size - int(b))
            else:
                start = int(a)
                end = int(b) if b else size - 1
            end = min(end, size - 1)
            status = 206
        self.send_response(status)
        self.send_header("Content-Type", ctype or mimetypes.guess_type(path)[0] or "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        if download and name:
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(name)}")
        self.end_headers()
        try:
            with open(path, "rb") as fh:
                fh.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = fh.read(min(1 << 20, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def do_GET(self):
        u = urlparse(self.path)
        parts = [x for x in u.path.split("/") if x]
        if u.path in ("/", "/index.html"):
            return self.send_file(os.path.join(BASE, "index.html"), ctype="text/html; charset=utf-8")
        if u.path == "/api/config":
            cfg = load_llm_config()
            return self.json(dict(
                languages=[dict(code=c, name=n) for c, n, _, _ in LANGS],
                ffmpeg=bool(shutil.which("ffmpeg") and shutil.which("ffprobe")),
                llm=dict(base_url=cfg["base_url"], model=cfg["model"], has_token=bool(cfg["token"]), source=cfg["source"])))
        if len(parts) == 3 and parts[:2] == ["api", "media"]:
            f = FILES.get(parts[2])
            return self.send_file(f["path"]) if f else self.err("Không thấy file", 404)
        if len(parts) == 3 and parts[:2] == ["api", "jobs"]:
            j = JOBS.get(parts[2])
            return self.json(j.json()) if j else self.err("Không thấy tác vụ", 404)
        if len(parts) == 4 and parts[:2] == ["api", "download"]:
            j = JOBS.get(parts[2])
            if not j or j.status != "done":
                return self.err("Chưa có file", 404)
            dl = parse_qs(u.query).get("dl") == ["1"]
            if parts[3] == "video":
                return self.send_file(os.path.join(j.dir, "output.mp4"), j.result["name"], dl, "video/mp4")
            if parts[3] == "srt" and j.kind == "bubbles" and j.result.get("srt_url"):
                return self.send_file(os.path.join(j.dir, "translated.srt"), j.result["srt_name"], True,
                                      "application/x-subrip; charset=utf-8")
        self.err("Không tìm thấy", 404)

    def do_PUT(self):
        u = urlparse(self.path)
        audio_upload = u.path == "/api/audio-upload"
        if u.path not in ("/api/upload", "/api/audio-upload"):
            return self.err("Không tìm thấy", 404)
        q = parse_qs(u.query)
        name = q.get("name", ["file"])[0]
        n = int(self.headers.get("Content-Length") or 0)
        fid = uuid.uuid4().hex[:12]
        os.makedirs(os.path.join(WORK, "uploads"), exist_ok=True)
        prefix = "audio_" if audio_upload else ""
        path = os.path.join(WORK, "uploads", prefix + fid + "_" + re.sub(r"[^\w.\- ]", "_", name)[-80:])
        with open(path, "wb") as fh:
            left = n
            while left > 0:
                chunk = self.rfile.read(min(1 << 20, left))
                if not chunk:
                    break
                fh.write(chunk)
                left -= len(chunk)
        try:
            info = probe(path)
            if audio_upload and (not info["has_audio"] or probe_audio_codec(path) != "mp3"):
                raise ValueError("Hãy chọn file MP3 hợp lệ.")
            if not audio_upload and not info["has_video"]:
                raise ValueError("File này không có hình ảnh, hãy chọn file video.")
        except Exception as e:
            os.remove(path)
            return self.err(str(e) if isinstance(e, ValueError) else "Không đọc được file (ffprobe lỗi hoặc file hỏng).")
        if audio_upload:
            AUDIO_FILES[fid] = dict(id=fid, path=path, name=name, duration=info["duration"])
            return self.json(dict(id=fid, name=name, duration=info["duration"], size=os.path.getsize(path)))
        FILES[fid] = dict(id=fid, path=path, name=name, **info)
        self.json(dict(id=fid, name=name, **info))

    def do_POST(self):
        u = urlparse(self.path)
        parts = [x for x in u.path.split("/") if x]
        try:
            if u.path == "/api/bubbles":
                p = self.body()
                if p.get("video_id") not in FILES:
                    return self.err("Chưa chọn video")
                return self.json(start_job("bubbles", job_bubbles, p).json())
            if u.path == "/api/render":
                p = self.body()
                if p.get("video_id") not in FILES:
                    return self.err("Chưa chọn video")
                return self.json(start_job("render", job_bubble_render, p).json())
            if len(parts) == 3 and parts[:2] == ["api", "cancel"]:
                j = JOBS.get(parts[2])
                if j:
                    j.cancel = True
                    if j.proc and j.proc.poll() is None:
                        j.proc.terminate()
                return self.json({"ok": True})
        except Exception as e:  # noqa
            return self.err(str(e), 500)
        self.err("Không tìm thấy", 404)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args()
    configure_ffmpeg_path()
    os.makedirs(WORK, exist_ok=True)
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        print("! Không thấy ffmpeg/ffprobe. Cài: winget install ffmpeg, rồi dừng và chạy lại ứng dụng.")
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    srv.daemon_threads = True
    url = f"http://127.0.0.1:{a.port}"
    print("Video Bubble Translator running at", url, "(Ctrl+C to stop)")
    if not a.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
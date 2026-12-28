# -*- coding: utf-8 -*-
"""
TELA 画布 —— 本地网页版 tela 引擎出片台
拖入图片/视频 -> 填提示词 -> 点生成 -> 直接调用 tela.exe render 出片
纯标准库；装了 Pillow 时自动用它生成参考图的无损等比例缩略图（/thumb/），没有也能跑，默认 127.0.0.1:8900
"""
import glob, json, mimetypes, os, re, shutil, subprocess, sys, threading, time, traceback, urllib.parse, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime
mimetypes.add_type("image/webp", ".webp")

# ---- 发布版路径约定 ----
# 本目录即项目根：page.html 与 tela_canvas.py 同级，运行时自动创建 media/ thumbs/ jobs/ out/ _sheet/。
# 所有外部依赖路径都可用环境变量覆盖，绝不写死本机盘符。
HERE       = os.path.dirname(os.path.abspath(__file__))
BASE       = os.environ.get("TELA_UI_BASE") or HERE
UI_DIR     = BASE                      # 发布版：前端页面与脚本同目录，无 ui/ 子目录
MEDIA_DIR  = os.path.join(UI_DIR, "media")
THUMB_DIR  = os.path.join(UI_DIR, "thumbs")   # 参考素材缩略图缓存（无损 webp，最短边 THUMB_MIN_SIDE）
THUMB_MIN_SIDE = 480
JOBS_DIR   = os.path.join(UI_DIR, "jobs")
OUT_DIR    = os.environ.get("TELA_OUT") or os.path.join(BASE, "out")
# ---- tela 定位：环境变量 > config.json（首次引导写入）> 自动探测 > 默认相对路径 ----
CONFIG_PATH = os.path.join(BASE, "config.json")

def load_config():
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except Exception:
        return {}

def save_config(d):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)

CFG = load_config()

def probe_tela(root):
    """给一个 tela 根目录，探测 tela.exe 与 models 目录，返回可保存的配置或错误"""
    root = os.path.abspath(os.path.expanduser((root or "").strip()))
    if not root or not os.path.isdir(root):
        return {"ok": False, "err": "目录不存在：" + root}
    exe = ""
    for c in (os.path.join(root, "tela.exe"), os.path.join(root, "bin", "tela.exe"),
              os.path.join(root, "v047", "bin", "tela.exe")):
        if os.path.isfile(c):
            exe = c; break
    # 模型目录探测：tela 官方默认在 ~/.tela/models，也可能在 tela 根目录/models 或随包 ComfyUI/models。
    # 官方包本身不带 models（权重几十 GB 需用户自下），所以按常见位置依次找，找不到也能手动指定。
    home = os.path.expanduser("~")
    model_cands = [
        os.path.join(root, "models"),
        os.path.join(root, "ComfyUI", "models"),
        os.path.join(home, ".tela", "models"),
        os.path.join(home, "ComfyUI", "models"),
    ]
    models = ""
    for c in model_cands:
        if os.path.isdir(c):
            models = c; break
    if not exe:
        return {"ok": False, "err": "该目录下未找到 tela.exe（已查 tela.exe / bin/tela.exe / v047/bin/tela.exe）"}
    return {"ok": True, "root": root, "tela_bin": exe, "models_dir": models or os.path.join(root, "models"),
            "models_found": bool(models), "model_cands": model_cands}

_DOCTOR_CACHE = {"key": "", "t": 0.0, "data": None}

def doctor_probe(exe, models_dir):
    """调用 tela doctor --json 获取官方体检；仅缓存成功结果，失败立即重试不缓存"""
    global _DOCTOR_CACHE
    key = (exe or "") + "|" + (models_dir or "")
    now = time.time()
    if _DOCTOR_CACHE["key"] == key and now - _DOCTOR_CACHE["t"] < 3.0 and _DOCTOR_CACHE["data"]:
        return _DOCTOR_CACHE["data"]
    data = None
    if exe and os.path.isfile(exe):
        cmd = [exe, "doctor", "--json"]
        if models_dir and os.path.isdir(models_dir):
            cmd += ["--models", models_dir]
        for attempt in range(2):                 # 瞬时失败立即重试一次
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=15,
                                   creationflags=0x08000000)
                txt = (r.stdout or "").strip()
                i = txt.find("{")
                if i >= 0:
                    obj = json.loads(txt[i:])
                    if isinstance(obj, dict) and obj.get("gpu"):
                        data = obj
                        break
            except Exception:
                pass
    if data:                                     # 只缓存成功结果，失败不写缓存
        _DOCTOR_CACHE = {"key": key, "t": now, "data": data}
    return data

def _find_ffmpeg(exe):
    """按官方口径找 ffmpeg / ffprobe：PATH（含 FFMPEG 覆盖）与 tela.exe 同目录"""
    def one(name, env_override):
        override = os.environ.get(env_override) or ""
        for c in (override, shutil.which(name),
                  os.path.join(os.path.dirname(exe or ""), name + ".exe")):
            if c and os.path.isfile(c):
                return c
        return ""
    return one("ffmpeg", "FFMPEG"), one("ffprobe", "FFPROBE")

def probe_status(root, models_dir):
    """全项体检（不写配置）：tela 本体 + 官方 doctor 的所有前置，给引导页轮询用"""
    root = os.path.abspath(os.path.expanduser((root or "").strip()))
    root_exists = bool(root and os.path.isdir(root))
    exe = ""
    for c in (os.path.join(root, "tela.exe"), os.path.join(root, "bin", "tela.exe"),
              os.path.join(root, "v047", "bin", "tela.exe")):
        if os.path.isfile(c):
            exe = c; break
    exe_ok = bool(exe)
    # 模型目录：显式填的优先，否则沿用探测逻辑
    md = os.path.abspath(os.path.expanduser((models_dir or "").strip())) if (models_dir or "").strip() else ""
    md_explicit = bool(md)
    if not md:
        r = probe_tela(root)
        md = r.get("models_dir", "") if r.get("ok") else os.path.join(root, "models")
    models_ok = bool(md and os.path.isdir(md))
    # 统计权重文件数（浅层遍历，上限 200 个文件，避免大目录卡顿）
    model_count = 0
    if models_ok:
        for base, _, files in os.walk(md):
            for fn in files:
                if fn.lower().endswith(".safetensors"):
                    model_count += 1
                    if model_count >= 200:
                        break
            if model_count >= 200:
                break
    doc = doctor_probe(exe, md if models_ok else "")
    doc = doc if isinstance(doc, dict) else {}
    doctor_ok = bool(doc.get("gpu"))
    gpu = doc.get("gpu") or {}
    host = doc.get("host") or {}
    build = doc.get("build") or {}
    media = doc.get("media") or {}
    cache = doc.get("cache") or {}
    spill = doc.get("spill") or {}
    assets = doc.get("assets") or {}
    fpaths = _find_ffmpeg(exe)
    gpu_ok = bool(gpu.get("ok") and gpu.get("support") == "supported"
                  and gpu.get("kernel_image_ok", True) and gpu.get("runtime_version", 0) >= 12080)
    ffmpeg_ok = bool(media.get("ffmpeg")) if media else bool(fpaths[0])
    ffprobe_ok = bool(media.get("ffprobe")) if media else bool(fpaths[1])
    checks = [
        {"id": "exe", "label": "tela 引擎本体", "ok": exe_ok, "required": True,
         "detail": (("v%s (abi v%s) · %s" % (doc.get("version", "?"), doc.get("abi_version", "?"), exe)) if doctor_ok else ("已定位 · "+exe+"（体检中…）")) if exe_ok else "未找到 tela.exe（已查 根目录 / bin / v047/bin）",
         "fix": "在上方填写 tela 安装根目录"},
        {"id": "gpu", "label": "NVIDIA 显卡 / 驱动", "ok": gpu_ok, "required": True,
         "detail": ("%s (sm_%s) · 驱动 %d.%d · CUDA %d.%d · %.1f/%.1f GiB" % (
             gpu.get("name", "?"), gpu.get("cc", "?"),
             gpu.get("driver_version", 0) // 1000, (gpu.get("driver_version", 0) % 1000) // 10,
             gpu.get("runtime_version", 0) // 1000, (gpu.get("runtime_version", 0) % 1000) // 10,
             gpu.get("vram_free_mb", 0) / 1024.0, gpu.get("vram_total_mb", 0) / 1024.0)) if gpu else ("体检进程暂未就绪，正在重试…" if exe_ok else "未获取 GPU 信息（需定位 tela.exe）"),
         "fix": "需 NVIDIA 显卡与 CUDA 12.8+ 驱动（R580+）"},
        {"id": "models", "label": "模型权重目录", "ok": models_ok and model_count > 0, "required": True,
         "detail": ("%s · %d 个权重文件" % (md, model_count)) if models_ok else "未找到模型目录",
         "fix": "填写模型目录，或留空自动探测（官方包不带模型）"},
        {"id": "ffmpeg", "label": "ffmpeg + ffprobe", "ok": ffmpeg_ok and ffprobe_ok, "required": True,
         "detail": (media.get("version") or (fpaths[0] or "未找到")) if (ffmpeg_ok and ffprobe_ok) else "未在 PATH 找到（出 MP4 必需）",
         "fix": "安装并加入 PATH：winget install Gyan.FFmpeg"},
        {"id": "cache", "label": "缓存 / 临时目录", "ok": bool(cache.get("writable") and spill.get("writable")), "required": False,
         "detail": ("可写 · %s" % cache.get("dir", "")) if (cache.get("writable") and spill.get("writable")) else "不可写或未获取",
         "fix": "检查磁盘权限与剩余空间"},
        {"id": "assets", "label": "预设资源", "ok": bool(assets.get("presets")), "required": False,
         "detail": ("%d 个预设 · %s" % (len(assets.get("presets") or []), assets.get("default_preset", ""))) if assets.get("presets") else "未获取",
         "fix": "检查 tela 安装目录下的 presets/"},
        {"id": "host", "label": "主机内存", "ok": bool(host and host.get("allow_pin", True)), "required": False,
         "detail": ("%.1f / %.1f GiB 可用" % (host.get("ram_avail_mb", 0) / 1024.0, host.get("ram_total_mb", 0) / 1024.0)) if host else "未获取",
         "fix": "内存不足时可调小 --vram-budget / --ram-budget"},
        {"id": "build", "label": "引擎构建", "ok": bool(build.get("cuda_architectures")), "required": False,
         "detail": ("CUDA %s · 架构 %s" % (build.get("cuda_toolkit", "?"), build.get("cuda_architectures", "?"))) if build else "未获取",
         "fix": ""},
    ]
    required_ok = doctor_ok and all(c["ok"] for c in checks if c["required"])
    return {
        "root": root, "root_exists": root_exists, "doctor_ok": doctor_ok,
        "exe": exe, "exe_ok": exe_ok, "version": doc.get("version", ""),
        "models_dir": md, "models_ok": models_ok, "models_explicit": md_explicit,
        "model_count": model_count,
        "ffmpeg": fpaths[0], "ffprobe": fpaths[1],
        "ffmpeg_ok": ffmpeg_ok, "ffprobe_ok": ffprobe_ok,
        "checks": checks, "required_ok": required_ok,
        "usable": required_ok,
    }


def auto_detect_tela():
    """按常见位置自动探测 tela 根目录，返回第一个可用配置"""
    cands = []
    for drv in ("C:", "D:", "E:", "F:", "H:"):
        cands += [os.path.join(drv + os.sep, "tela"), os.path.join(drv + os.sep, "telaUI", "tela")]
    cands += [BASE, os.path.join(BASE, "tela"), os.path.dirname(BASE)]
    seen = set()
    for c in cands:
        c = os.path.abspath(c)
        if c in seen or not os.path.isdir(c):
            continue
        seen.add(c)
        r = probe_tela(c)
        if r.get("ok"):
            return r
    return None

_detected = auto_detect_tela()
TELA_EXE   = os.environ.get("TELA_BIN") or CFG.get("tela_bin") or (_detected or {}).get("tela_bin") or os.path.join(BASE, "bin", "tela.exe")
MODELS_DIR = os.environ.get("TELA_MODELS") or CFG.get("models_dir") or (_detected or {}).get("models_dir") or os.path.join(BASE, "models")
COMFY_URL  = os.environ.get("COMFY_URL") or "http://127.0.0.1:8188"
FFMPEG     = os.environ.get("FFMPEG") or "ffmpeg"                                   # 默认从 PATH 找 ffmpeg
HOST = os.environ.get("TELA_UI_HOST") or "127.0.0.1"
PORT = int(os.environ.get("TELA_UI_PORT") or 8900)

CKPT_DEFAULT = "minimax-h3-ref2va-int4.safetensors"
CKPT_INT8    = "minimax_h3_hybrid_fl2va_ref2va_b25-49-int8.safetensors"
LORA_MYSTIC  = "MysticXXX_MMH3-V1.safetensors"
LORA_TURBO   = "minimax_h3_turbo_v4_step600_ema_pruned_comfyui.safetensors"
LORA_PIKA    = "pika_h3_flex_ref2va_v1_bf16.safetensors"   # 参考替换专用 6 步 LoRA，脸更贴参考图
JOBS_INDEX   = os.path.join(JOBS_DIR, "index.json")
SHEET_DIR    = os.path.join(BASE, "_sheet")
SHEET_PROMPT = os.path.join(SHEET_DIR, "prompt_sheet_4view_v2.txt")   # 四视图设定片提示词模板（缺省）

for d in (MEDIA_DIR, THUMB_DIR, JOBS_DIR, OUT_DIR):
    os.makedirs(d, exist_ok=True)


# ---------- 参考素材：读取原图尺寸 + 高质量等比例缩略图（Pillow 可用时；不可用则前端回退显示原图） ----------
def _pil():
    try:
        from PIL import Image, ImageOps
        return Image, ImageOps
    except Exception:
        return None


def img_info(path):
    """返回原图 (w, h)；读不到返回 (None, None)"""
    mod = _pil()
    if not mod:
        return None, None
    Image, ImageOps = mod
    try:
        with Image.open(path) as im:
            im = ImageOps.exif_transpose(im)
            return int(im.size[0]), int(im.size[1])
    except Exception:
        return None, None


# ---------- 抖动噪点：专治 8bit 渐变色阶断层（banding）。仅对出图 PNG 生效，视频不走这里 ----------
_BAYER8 = (
    0, 32, 8, 40, 2, 34, 10, 42,
    48, 16, 56, 24, 50, 18, 58, 26,
    12, 44, 4, 36, 14, 46, 6, 38,
    60, 28, 52, 20, 62, 30, 54, 22,
    3, 35, 11, 43, 1, 33, 9, 41,
    51, 19, 59, 27, 49, 17, 57, 25,
    15, 47, 7, 39, 13, 45, 5, 37,
    63, 31, 55, 23, 61, 29, 53, 21,
)


def apply_dither(path, amount, kind="random"):
    """对 PNG 原地施加极轻抖动：amplitude = amount(1..4)，单位 1/255。
    ordered 用 8x8 Bayer（规则、无随机噪点感，最治 banding）；random 用均匀白噪。
    失败返回 False（不影响主流程），成功返回 True。"""
    try:
        amount = max(0, min(4, int(amount)))
        if amount <= 0:
            return False
        mod = _pil()
        if not mod:
            return False
        Image, _ = mod
        import random as _rnd
        with Image.open(path) as src:
            im = src.convert("RGB")
            w, h = im.size
            px = im.load()
            amp = float(amount)  # 0..4 个 8bit 灰阶
            if kind == "ordered":
                for y in range(h):
                    brow = (y & 7) * 8
                    for x in range(w):
                        t = (_BAYER8[brow + (x & 7)] / 63.0 - 0.5) * amp
                        r, g, b = px[x, y]
                        px[x, y] = (
                            0 if r + t < 0 else 255 if r + t > 255 else int(r + t + 0.5),
                            0 if g + t < 0 else 255 if g + t > 255 else int(g + t + 0.5),
                            0 if b + t < 0 else 255 if b + t > 255 else int(b + t + 0.5),
                        )
            else:
                for y in range(h):
                    for x in range(w):
                        t = (_rnd.random() - 0.5) * amp
                        r, g, b = px[x, y]
                        px[x, y] = (
                            0 if r + t < 0 else 255 if r + t > 255 else int(r + t + 0.5),
                            0 if g + t < 0 else 255 if g + t > 255 else int(g + t + 0.5),
                            0 if b + t < 0 else 255 if b + t > 255 else int(b + t + 0.5),
                        )
            tmp = path + ".tmp"
            im.save(tmp)
        os.replace(tmp, path)
        return True
    except Exception:
        return False


def thumb_path_of(fn):
    base = os.path.splitext(os.path.basename(fn))[0]
    return os.path.join(THUMB_DIR, base + ".webp")


def make_thumb(fn):
    """为 media/<fn> 生成等比例缩略图：最短边缩到 THUMB_MIN_SIDE（不放大），Lanczos 重采样 + 无损 webp，
    避免二次压缩糊化；已是最新则直接复用。失败返回 None（调用方回退原图）。"""
    src = os.path.join(MEDIA_DIR, os.path.basename(fn))
    if not os.path.isfile(src):
        return None
    dst = thumb_path_of(fn)
    try:
        if os.path.exists(dst) and os.path.getmtime(dst) >= os.path.getmtime(src):
            return dst
    except Exception:
        pass
    mod = _pil()
    if not mod:
        return None
    Image, ImageOps = mod
    try:
        with Image.open(src) as im:
            try:
                if getattr(im, "n_frames", 1) > 1:
                    im.seek(0)
            except Exception:
                pass
            im = ImageOps.exif_transpose(im)
            w, h = im.size
            if w <= 0 or h <= 0:
                return None
            scale = THUMB_MIN_SIDE / float(min(w, h))
            if scale < 1.0:
                im = im.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.Resampling.LANCZOS)
            has_alpha = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)
            im = im.convert("RGBA" if has_alpha else "RGB")
            os.makedirs(THUMB_DIR, exist_ok=True)
            tmp = dst + ".tmp"
            im.save(tmp, "WEBP", lossless=True, quality=80, method=4)
        os.replace(tmp, dst)
        return dst
    except Exception:
        return None

JOB = {
    "id": None, "status": "idle", "cmd": "", "started": None, "ended": None,
    "out": None, "code": None, "logfile": None, "lines": [], "media": [],
    "frames": None, "size": None, "mp": None, "label": "", "upscale": True, "sheet": False,
}
LOCK = threading.Lock()


def ts():
    return datetime.now().strftime("%H:%M:%S")


def logline(s, to_file=True):
    with LOCK:
        JOB["lines"].append(s)
        if len(JOB["lines"]) > 4000:
            JOB["lines"] = JOB["lines"][-2500:]
        lf = JOB.get("logfile")
        if lf and to_file:
            try:
                with open(lf, "a", encoding="utf-8", errors="replace") as f:
                    f.write(s + "\n")
            except Exception:
                pass


# ---------------- 任务索引 ----------------
def load_index():
    try:
        with open(JOBS_INDEX, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def save_index(items):
    try:
        seen = {}
        for it in items:
            k = it.get("id")
            if k:
                seen[k] = it
        with open(JOBS_INDEX, "w", encoding="utf-8") as f:
            json.dump(sorted(seen.values(), key=lambda x: x.get("started") or 0)[-60:], f, ensure_ascii=False, indent=1)
    except Exception:
        pass


def index_upsert(rec):
    items = load_index()
    for i, it in enumerate(items):
        if it.get("id") == rec.get("id"):
            items[i] = rec
            save_index(items)
            return
    items.append(rec)
    save_index(items)


def index_update(jid, **kw):
    items = load_index()
    changed = False
    for it in items:
        if it.get("id") == jid:
            it.update(kw)
            changed = True
            break
    if changed:
        save_index(items)
    # 同步内存里的当前任务，否则进度卡会一直往上涨（ended 一直为空）
    with LOCK:
        if JOB.get("id") == jid:
            for k in ("status", "ended", "code", "out"):
                if k in kw:
                    JOB[k] = kw[k]


def find_output_for_log(fp, tag, txt=None):
    """按日志中的成片路径 + 输出目录通配，找回这条任务实际生成的 png/mp4（兼容批次 _rN 命名）"""
    if txt is None:
        try:
            with open(fp, "r", encoding="utf-8", errors="replace") as f:
                txt = f.read()
        except Exception:
            txt = ""
    for pat in (r"成片已生成[:：]\s*([^\r\n(]+?\.(?:png|mp4))", r"\bout=([^\s]+\.(?:png|mp4))"):
        m = re.search(pat, txt or "")
        if m:
            p = m.group(1).strip()
            if os.path.isfile(p):
                return p
    try:
        for ext in ("png", "mp4"):
            hits = sorted(glob.glob(os.path.join(OUT_DIR, "ui_" + tag + "*_r*." + ext)) +
                          glob.glob(os.path.join(OUT_DIR, "ui_" + tag + "." + ext)),
                          key=os.path.getmtime)
            if hits:
                return hits[-1]
    except Exception:
        pass
    return None


def repair_error_outputs(items):
    """旧版按 ui_<tag>.mp4 判完成，把批次 PNG 全误标 error；按实际成片回填修复"""
    changed = False
    for it in items:
        if it.get("status") != "error" or it.get("out"):
            continue
        fp = it.get("log") or ""
        if not fp or not os.path.isfile(fp):
            continue
        jid = os.path.basename(fp)[:-4]
        m = re.match(r"(\d{8}_\d{6})(?:_\d+)?$", jid)
        tag = m.group(1) if m else jid
        outp = find_output_for_log(fp, tag)
        if outp:
            it.update(status="done", out=outp, code=0, ended=os.path.getmtime(outp))
            changed = True
    return changed


def reconcile_index(items):
    """把早就死掉、却还挂着的 loading 旧任务标成中断，别一直显示装载中"""
    now = time.time()
    tela = tela_running()
    with LOCK:
        tracked = JOB.get("id")
        active = JOB.get("status") in ("loading", "running")
    changed = repair_error_outputs(items)
    for it in items:
        if it.get("status") not in ("loading", "running"):
            continue
        if active and tracked and it.get("id") == tracked:
            continue
        outp = it.get("out") or ""
        if outp and os.path.exists(outp):
            it.update(status="done", ended=os.path.getmtime(outp), code=it.get("code") or 0)
            changed = True
            continue
        logf = it.get("log") or ""
        lm = os.path.getmtime(logf) if logf and os.path.exists(logf) else 0
        idle_for = now - (lm or now)
        # tela 还在跑、日志刚动过：可能正是这条在跑，先不动
        if tela and idle_for < 900:
            continue
        it.update(status="error", ended=lm or now, note="进程中断，没有成片")
        changed = True
    if changed:
        save_index(items)
    return items


_TELA_RUN = {"t": 0.0, "v": False}


def tela_running():
    """是否还有 tela.exe 在跑（含被遗弃的旧进程）；1 秒内复用上次结果，避免每次轮询都起 tasklist"""
    now = time.time()
    if now - _TELA_RUN["t"] < 1.0:
        return _TELA_RUN["v"]
    try:
        r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq tela.exe", "/NH"],
                           capture_output=True, text=True, errors="replace", creationflags=0x08000000)
        res = "tela.exe" in (r.stdout or "")
    except Exception:
        res = False
    _TELA_RUN["t"] = time.time()
    _TELA_RUN["v"] = res
    return res


def sync_index_from_disk():
    """把磁盘上已有的任务日志补进任务列表（服务重启/被别人跑过的任务也能看到）"""
    items = load_index()
    # 自愈旧版重复追加造成的同 id 污染（旧版拿带 .log 的文件名比无后缀 id，永远比不中）
    seen = {}
    for it in items:
        k = it.get("id")
        if k:
            seen[k] = it
    changed = len(seen) != len(items)
    items = list(seen.values())
    known = set(seen)
    try:
        # 只补最近 60 条日志，且按文件名倒序稳定扫描；避免 60 条上限反复丢弃/回补造成列表抖动
        logs = sorted((fn for fn in os.listdir(JOBS_DIR) if fn.endswith(".log")), reverse=True)[:60]
        for fn in logs:
            jid = fn[:-4]
            if jid in known:
                continue
            fp = os.path.join(JOBS_DIR, fn)
            st = os.stat(fp)
            m = re.match(r"(\d{8}_\d{6})(?:_\d+)?$", jid)
            tag = m.group(1) if m else jid
            frames, mp, sec = None, None, None
            txt = ""
            try:
                with open(fp, "r", encoding="utf-8", errors="replace") as f:
                    txt = f.read()
                r2 = re.search(r"([\d.]+)\s*s at ([\d.]+) MP[^\n]*?·\s*([\d.]+)\s*s", txt)
                if r2:
                    frames = max(1, round(float(r2.group(1)) * 24))
                    mp = float(r2.group(2))
                    sec = float(r2.group(3))
            except Exception:
                pass
            outp = find_output_for_log(fp, tag, txt)
            done = bool(outp)
            label = ""
            if frames:
                label = "%d 帧 · %.2fMP" % (frames, mp)
            items.append({"id": jid, "started": st.st_ctime, "ended": st.st_mtime,
                          "status": "done" if done else "error",
                          "label": (label + " · 历史记录").strip(" ·") or "历史任务",
                          "frames": frames, "mp": mp, "out": outp,
                          "log": fp, "code": 0 if done else None, "sec": sec})
            changed = True
    except Exception:
        pass
    if changed:
        items.sort(key=lambda x: x.get("started") or 0)
        save_index(items)
    return items


# ---------------- 历史耗时参考 ----------------
_HIST_CACHE = {"t": 0.0, "v": []}


def history_stats():
    """扫描 BASE 目录下日志，抓 'X s at Y MP ... · Z s' 汇总成参考表（结果缓存 30 秒，别每秒读一遍日志）"""
    now = time.time()
    if _HIST_CACHE["v"] and now - _HIST_CACHE["t"] < 30.0:
        return _HIST_CACHE["v"]
    recs = []
    try:
        for fn in os.listdir(JOBS_DIR):
            if not fn.lower().endswith(".log"):
                continue
            fp = os.path.join(JOBS_DIR, fn)
            if not os.path.isfile(fp):
                continue
            try:
                with open(fp, "r", encoding="utf-8", errors="replace") as f:
                    txt = f.read()
            except Exception:
                continue
            for m in re.finditer(r"(?:([\d.]+)\s*s\s*)?at\s*([\d.]+)\s*MP[^\n]*?·\s*([\d.]+)\s*s", txt):
                dur = float(m.group(1)) if m.group(1) else 0.0
                mp = float(m.group(2))
                sec = float(m.group(3))
                if 5 < sec < 3000 and 0.05 < mp < 30:
                    recs.append({"frames": max(1, round(dur * 24)), "mp": mp, "sec": sec})
    except Exception:
        pass
    if recs:
        _HIST_CACHE["t"] = time.time()
        _HIST_CACHE["v"] = recs
    return recs


PHASE_NAMES = ("加载模型", "编码", "正在生成", "VAE 解码", "后处理")

def parse_phase(lines, status, elapsed, est):
    """从 tela 日志解析阶段：加载模型 → 编码 → 正在生成 → VAE 解码 → 完成。
    返回 {idx, name, detail, pct}；没有逐 step 日志，DiT 阶段按历史时长估算推进进度条。"""
    if status == "done":
        return {"idx": 4, "name": "完成", "detail": "成片已就绪", "pct": 100}
    if status == "error":
        return {"idx": -1, "name": "失败", "detail": "见日志", "pct": 100}
    idx, detail = -1, ""
    saw_dit = saw_decode = saw_out = False
    MODEL_CN = {"checkpoint": "主权重", "text_encoder": "文本编码器", "video_vae_decode": "视频 VAE",
                "image_vae": "图像 VAE", "audio_vae": "音频 VAE", "lora": "LoRA"}
    for raw in (lines or []):
        s = str(raw).strip()
        low = s.lower()
        if not s:
            continue
        # 加载模型：逐行点名 checkpoint / text_encoder / vae / lora（只留中文名 + 模型文件名，不贴日志原文）
        if low.startswith("model "):
            idx = max(idx, 0)
            key = s.split("=", 1)[0][6:].strip()
            val = os.path.basename(s.split("=", 1)[1].split(" [")[0]) if "=" in s else ""
            detail = ("加载 " + MODEL_CN.get(key, key) + " " + val) if val else ("加载 " + MODEL_CN.get(key, key))
        elif "ready in" in low or low.startswith("dit_load ") or low.startswith("weights "):
            idx = max(idx, 0)
            if idx == 0:
                detail = "主权重装载完成"
        elif low.startswith(("text_encoder ", "text_weights ", "text_w4a8 ", "codecs released text_encoder",
                             "schedule ", "pdd active config", "pdd loaded PDD head bank",
                             "cache prompt=", "lora_branch ")):
            idx = max(idx, 1)
            if low.startswith("codecs released text_encoder"):
                detail = "提示词编码完成"
            elif low.startswith("lora_branch "):
                detail = "LoRA 分支挂载"
            elif low.startswith("text_weights ") or low.startswith("text_w4a8 "):
                detail = "文本权重映射"
            else:
                detail = "文本编码器介入"
        elif low.startswith(("dit_stream ", "sample ", "step ")) or (low.startswith("render · ") and "still at" in low):
            saw_dit = True
            idx = max(idx, 2)
            detail = "扩散采样中"
        elif low.startswith(("decode ", "image_vae loaded", "video_vae loaded", "audio_vae loaded")):
            # 这是 VAE 权重装载声明，不是解码执行；不能据此跳到 VAE 解码阶段
            idx = max(idx, 0)
            if idx < 2:
                detail = "VAE 就绪"
        elif low.startswith("stages "):
            saw_decode = True
            idx = max(idx, 3)
            detail = "解码与输出"
        elif low.startswith(("clip i=", "成片已生成")):
            saw_out = True
            idx = max(idx, 4)
            detail = "成片输出中"
    # [tela:perf] 等诊断行可在任意阶段出现，绝不作为阶段推进证据；
    # 用真实阶段证据给 idx 设上限，避免刚进入采样就跳去后处理并卡住
    if saw_dit and not (saw_decode or saw_out):
        idx, detail = 2, "扩散采样中"
    elif saw_decode and not saw_out:
        idx = min(idx, 3)
        detail = "解码与输出"
    boot = idx < 0
    if boot:
        idx, detail = 0, "启动引擎"
    # 阶段均分：启动 0 / 加载 17 / 编码 33 / 采样 50→67 / 解码 67 / 后处理 83 / 完成·失败 100
    pct = (17, 33, 50, 67, 83)[idx]
    if boot:
        pct = 0
    if idx == 2:
        # 采样占本阶段自己的 17%：按历史估算时长线性推进 50%→67%
        total = (est[0] if isinstance(est, (list, tuple)) and est else None) or 0
        if total > 0:
            pct = 50 + int(min(1.0, max(0.0, (elapsed or 0) / total)) * 17)
    return {"idx": idx, "name": PHASE_NAMES[idx], "detail": detail, "pct": pct}

def estimate_seconds(frames, mp):
    """按历史同规格估算总时长，返回 (est, lo, hi)"""
    recs = history_stats()
    if not recs:
        return None
    if mp:
        cand = [r for r in recs if abs(r["mp"] - mp) <= 0.12]
    else:
        cand = []
    if not cand:
        cand = sorted(recs, key=lambda r: abs(r["mp"] - (mp or 0.56)))[:6]
    secs = sorted(r["sec"] for r in cand)
    base = secs[len(secs) // 2]
    fref = sorted(r["frames"] for r in cand)[len(cand) // 2]
    factor = 1.0
    if frames and fref:
        factor = 1.0 + max(0.0, (frames - fref) / float(fref)) * 0.9
    return [int(base * factor), int(min(secs) * factor), int(max(secs) * factor)]


# ---------------- 显存 ----------------
_GPU_CACHE = {"t": 0.0, "v": None}
_GPU_LOCK = threading.Lock()


def gpu_stat():
    """读显存/利用率：缓存 1.5 秒 + 单飞，nvidia-smi 在显卡满载时可能慢到几秒，不能让它把页面轮询堵死"""
    now = time.time()
    with _GPU_LOCK:
        if _GPU_CACHE["v"] is not None and now - _GPU_CACHE["t"] < 1.5:
            return dict(_GPU_CACHE["v"])
        try:
            out = subprocess.run(
                ["nvidia-smi", "--query-gpu=memory.used,memory.total,utilization.gpu",
                 "--format=csv,noheader,nounits"],
                capture_output=True, text=True, errors="replace", timeout=4, creationflags=0x08000000)
            line = (out.stdout or "").strip().splitlines()[0]
            u, t, g = [x.strip() for x in line.split(",")]
            res = {"used": int(float(u)), "total": int(float(t)), "util": int(float(g)),
                   "vram_gb": max(0, int(round(float(t) / 1024.0)))}
        except Exception as e:
            res = {"err": str(e)[:120]}
        _GPU_CACHE["t"] = time.time()
        _GPU_CACHE["v"] = res
        return dict(res)


def free_vram():
    msgs = []
    try:
        r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq tela.exe", "/NH"],
                           capture_output=True, text=True, errors="replace", creationflags=0x08000000)
        if "tela.exe" in (r.stdout or ""):
            subprocess.run(["taskkill", "/F", "/T", "/IM", "tela.exe"],
                           capture_output=True, creationflags=0x08000000)
            msgs.append("已结束残留的 tela 进程")
        else:
            msgs.append("没有残留的 tela 进程")
    except Exception as e:
        msgs.append("结束 tela 失败: %s" % type(e).__name__)
    try:
        import urllib.request
        req = urllib.request.Request(
            COMFY_URL + "/free",
            data=json.dumps({"unload_models": True, "free_memory": True}).encode(),
            headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=8).read()
        msgs.append("已让 ComfyUI 卸载模型并释放显存")
    except Exception as e:
        msgs.append("ComfyUI 释放请求未成功（可能没开）: %s" % type(e).__name__)
    time.sleep(1.2)
    return msgs


# ---------------- 命令构造 ----------------
def ascii_path(p):
    """tela 走命令行，中文文件名会变成乱码导致“找不到文件”，这里转成一个 ASCII 副本"""
    if not p or all(ord(c) < 128 for c in p):
        return p
    import hashlib, shutil
    base = os.path.basename(p)
    ext = os.path.splitext(base)[1].lower() or ".bin"
    try:
        with open(p, "rb") as f:
            digest = hashlib.md5(f.read()).hexdigest()[:8]
    except Exception:
        return p
    cp = os.path.join(MEDIA_DIR, "ref_" + digest + ext)
    if not os.path.exists(cp):
        try:
            shutil.copy2(p, cp)
        except Exception:
            return p
    return cp


def build_cmd(req):
    prompt = (req.get("prompt") or "").strip()
    refs   = req.get("refs") or []
    size   = snap_size_token((req.get("size") or "").strip())
    frames = str(req.get("frames") or "").strip()
    seed   = str(req.get("seed") or "42").strip()
    audio  = (req.get("audio") or "none").strip()
    ckpt   = (req.get("ckpt") or CKPT_DEFAULT).strip()
    if not ckpt.endswith(".safetensors"):
        ckpt += ".safetensors"
    # 主权重可以是任意完整路径（引擎按路径直接读），也可以是模型根目录下的裸文件名。
    # 是路径时不能用 ascii_path 复制——权重动辄十几 GB，复制到 media 会撑爆磁盘；
    # Windows subprocess 走 Unicode API，中文路径原样透传即可。
    ckpt_is_path = (("\\" in ckpt) or ("/" in ckpt) or (len(ckpt) > 1 and ckpt[1] == ":"))
    mode = (req.get("mode") or "").strip().lower()
    is_image = (mode == "image")
    if is_image:                      # 图片模式：单张 PNG、无声、绝不挂视频加速 LoRA
        frames, audio = "1", "none"
    lora_mode = (req.get("lora_mode") or "pika").strip().lower()
    if lora_mode not in ("none", "pika", "mystic", "both"):
        lora_mode = "pika"
    if is_image:
        lora_mode = "none"
    mystic = str(req.get("mystic") if req.get("mystic") is not None else 0.35)
    turbo  = str(req.get("turbo") if req.get("turbo") is not None else 1.0)
    extra  = (req.get("extra") or "").strip()

    # INT4 预量化权重（minimax-h3-ref2va-int4）：dit 必须走 w4a8，LoRA 只能 :branch 挂载；
    # 它是纯 Ref2VA 血统，首尾帧（FL2VA）任务自动退回 int8 混合权重。
    # 判断只看文件名，避免路径里带 "int4" 字样被误伤；自定义路径不自动回退（尊重用户选择）。
    ckpt_low = os.path.basename(ckpt).lower()
    is_int4 = "int4" in ckpt_low
    is_low4 = is_int4 or ("w4a8" in ckpt_low)
    _ff = (req.get("first_frame") or "").strip()
    _lf = (req.get("last_frame") or "").strip()
    # 首尾帧回退只针对 int4 纯 Ref2VA 血统；w4a8 是 image 血统，不静默换权重
    if is_int4 and (_ff or _lf) and not ckpt_is_path:
        ckpt = CKPT_INT8
        is_int4 = False
        is_low4 = False
    lora_tail = ":branch" if is_low4 else ""

    tag = datetime.now().strftime("%Y%m%d_%H%M%S")
    jid = tag + "_" + str(int(time.time() * 1000) % 100000)
    prompt_file = os.path.join(JOBS_DIR, jid + "_prompt.txt")
    with open(prompt_file, "w", encoding="utf-8") as f:
        f.write(prompt + "\n")

    # 重复轮次：同一批次的成片带统一 batch 标记 + 轮次号，成片抽屉据此按「任务」分组
    _batch = re.sub(r"[^A-Za-z0-9_-]", "", str(req.get("batch") or ""))[:32]
    try:
        _round = max(1, min(20, int(req.get("round") or 1)))
        _rounds = max(1, min(20, int(req.get("rounds") or 1)))
    except Exception:
        _round, _rounds = 1, 1
    _bsuf = ("_" + _batch + "_r%d" % _round) if (_batch and _rounds > 1) else ""
    outp = os.path.join(OUT_DIR, "ui_" + tag + _bsuf + (".png" if is_image else ".mp4"))

    lora_args = []
    if lora_mode in ("mystic", "both"):
        lora_args += ["--lora", LORA_MYSTIC + ":" + mystic + lora_tail,
                      "--lora", LORA_TURBO + ":" + turbo + lora_tail]
    if lora_mode in ("pika", "both"):
        lora_args = ["--lora", LORA_PIKA + ":1.0" + lora_tail] + lora_args
    # 独立 LoRA 加载器：path:strength。
    # 裸文件名（不带目录）先解析到 models/loras/——引擎 --models 的 LoRA 目录，与 LORA_PIKA 同路；
    # 解析不到就明确报错，绝不静默跳过：静默跳过会让出片悄悄变成"无 LoRA"，
    # 6 步欠去噪、画面泛灰泛紫（2026-12-23 实翻车案例）。
    # int4 权重下所有 LoRA（含用户自己加的加速 LoRA）都必须 :branch 挂载，否则引擎加载失败。
    _missing = []
    for ent in (req.get("loras") or []):
        if not isinstance(ent, dict):
            continue
        lp = str(ent.get("path") or "").strip()
        if not lp:
            continue
        if not (("\\" in lp) or ("/" in lp) or (len(lp) > 1 and lp[1] == ":")):
            cand = os.path.join(MODELS_DIR, "loras", lp)
            if os.path.exists(cand):
                lp = cand
        if not os.path.exists(lp):
            _missing.append(lp)
            continue
        st = str(ent.get("strength") or "1.0").strip()
        spec = ascii_path(lp)
        if st and st.lower() != "none":
            spec += ":" + st
        if lora_tail:
            spec += lora_tail
        lora_args += ["--lora", spec]
    if _missing:
        raise ValueError("LoRA 文件不存在：" + "、".join(_missing) + "（核对路径，或删掉该 LoRA 行再出片）")

    a = [TELA_EXE, "render",
         "--models", MODELS_DIR,
         "--checkpoint", ckpt,
         "--quant", ("dit=w4a8" if is_low4 else "dit=int8"),
         "--quant", "vae-video-dec=int8",
         "--quant", "vae-video-enc=int8",
         "--quant", ("text=w4a8" if is_int4 else "text=int8"),
         "--spark", "on",
         "--preview", "off",
         "--lora", "none"] + lora_args

    # 首尾帧（FL2VA）：与 --ref 图片/视频互斥，音频参考仍然保留
    ff = (req.get("first_frame") or "").strip()
    lf = (req.get("last_frame") or "").strip()
    if ff and not os.path.exists(ff):
        ff = ""
    if lf and not os.path.exists(lf):
        lf = ""
    fl_mode = bool(ff or lf)

    # 换人模式单独走「换人专区」的引导视频 + 人物图，不跟普通素材区混
    adv = (req.get("adv_mode") or "normal").strip().lower()
    guide = (req.get("adv_guide") or "").strip()
    face = (req.get("adv_face") or "").strip()

    audio_refs = []
    for r in refs:
        p = r.get("path") or ""
        if not p or not os.path.exists(p):
            continue
        p = ascii_path(p)
        kind = r.get("kind")
        if adv == "remake" and kind != "audio":
            continue  # 换人只用专区两路，素材区图片/视频不参与
        if kind == "video":
            if fl_mode:
                continue
            a += ["--ref", p]
        elif kind == "audio":
            a += ["--ref", p]
            audio_refs.append(p)
        else:
            if fl_mode:
                continue
            spec = ref_size_spec(p, r.get("size")) or "0.92mp"
            a += ["--ref", p + ":" + spec]

    if ff:
        a += ["--first-frame", ascii_path(ff)]
    if lf:
        a += ["--last-frame", ascii_path(lf)]

    if size and size != "auto":
        a += ["--size", size]
    if frames and frames != "auto":
        a += ["--frames", frames]
    if audio == "ref":
        audio = audio_refs[0] if audio_refs else "generate"
    a += ["--audio", audio, "--seed", seed, "--prompt", "@" + prompt_file, "-o", outp]

    # ---- 0.4.35 进阶能力：换人改编 / 局部重绘 / 小脸修复 / 显存节流 / refmod ----
    # 口径按 0.4.35 实测：
    #   remake 必须有 --ref 视频（引导片），且不能与首尾帧同用
    #   inpaint 的 --canvas 必须是视频，帧数 = 本次出片帧数（单图会报 canvas frames 不足）
    #   --facefix 只能挂在 --canvas 上，且优先于 --mask（引擎日志 inpaint mode=facefix）
    cv = (req.get("canvas") or "").strip()
    mk = (req.get("mask") or "").strip()
    VID_EXT = (".mp4", ".mov", ".webm", ".mkv", ".avi", ".gif")
    _allrefs = req.get("refs") or []
    if adv == "remake":
        # 换人专区优先；专区空时才退回素材区的第一条视频
        if not (guide and os.path.exists(guide)):
            guide = next((r.get("path") for r in _allrefs
                          if isinstance(r, dict) and r.get("kind") == "video"
                          and os.path.exists(r.get("path") or "")), "")
        if not (guide and os.path.exists(guide) and guide.lower().endswith(VID_EXT)):
            raise ValueError("换人改编要一段引导视频：在「换人专区」选原片视频（图片不行，只放素材区也不行）")
        a += ["--ref", ascii_path(guide)]
        if face and os.path.exists(face):
            a += ["--ref", ascii_path(face) + ":0.92mp"]
        preset = (req.get("preset") or "viggle-remake").strip()
        a += ["--preset", preset, "--remake", "on"]
        pins = (req.get("pins") or "").strip()
        if pins:
            a += ["--pins", pins]
        kfu = str(req.get("kf_until") or "").strip()
        if kfu and kfu.lower() not in ("off", "none"):
            a += ["--keyframe-until", kfu]
    elif adv == "inpaint":
        if not (cv and os.path.exists(cv) and cv.lower().endswith(VID_EXT)):
            raise ValueError("局部重绘的源必须是视频（帧数与本次出片一致，先出一版再拿这版当源）；单张图会报 canvas frames 不足")
        a += ["--canvas", ascii_path(cv)]
        if mk and os.path.exists(mk) and not req.get("facefix"):
            spec = ascii_path(mk)
            if str(req.get("mask_invert")).lower() in ("1", "true", "on", "yes"):
                spec += ":invert"
            g = str(req.get("mask_grow") or "").strip()
            f = str(req.get("mask_feather") or "").strip()
            if g:
                spec += ":grow=" + g
            if f:
                spec += ":feather=" + f
            a += ["--mask", spec]
        dn = str(req.get("denoise") or "").strip()
        if dn:
            a += ["--denoise", dn]
    # facefix 必须挂在 canvas 上；无 canvas 时静默忽略，避免加载 30s 后才报错
    if req.get("facefix") and cv and os.path.exists(cv):
        a += ["--facefix"]
    gl = str(req.get("gpu_limit") or "").strip()
    if gl and gl.lower() != "off":
        a += ["--gpu-limit", gl if gl.endswith("%") else gl + "%"]
    rm = (req.get("refmod") or "").strip()
    if rm:
        a += ["--refmod", rm]

    if extra:
        for tok in re.findall(r'"[^"]*"|\S+', extra):
            a.append(tok.strip('"'))

    return a, jid, outp, prompt_file


def snap_size_token(size):
    """自定义尺寸：宽高就近取 32 的倍数（恰好一半时进位），非 WxH 原样返回"""
    s = str(size or "").strip().replace("×", "x").lower()
    m = re.fullmatch(r"(\d+)\s*x\s*(\d+)", s)
    if not m:
        return s
    w, h = int(m.group(1)), int(m.group(2))
    w = max(32, int(w / 32.0 + 0.5) * 32)
    h = max(32, int(h / 32.0 + 0.5) * 32)
    return "%dx%d" % (w, h)

def ref_size_spec(path, spec):
    """orig=按原图像素送入：优先用前端算好的 WxH，后端兜底读图；读不到由调用方回落到 0.92mp"""
    s = str(spec or "").strip()
    if s != "orig":
        return s
    try:
        from PIL import Image as PILImage
        with PILImage.open(path) as im:
            return "%dx%d" % (im.size[0], im.size[1])
    except Exception:
        return ""

def parse_mp(size):
    m = re.match(r"(\d+)x(\d+)", size or "")
    if not m:
        return None
    return int(m.group(1)) * int(m.group(2)) / (1024.0 * 1024.0)
def _frame_obj(p):
    """首帧/尾帧存进索引用的结构（供画布一键导回）"""
    p = (p or "").strip()
    if not p or not os.path.exists(p):
        return None
    fn = os.path.basename(p)
    return {"path": p, "name": fn, "url": "/media/" + urllib.parse.quote(fn)}


# ---------------- 复用参数（把老任务的参数导回画板） ----------------
def collect_params(req, prompt_file):
    """把一次提交的完整参数打包存进索引，供以后一键导回"""
    refs = []
    for r in (req.get("refs") or []):
        p = r.get("path") or ""
        if not p:
            continue
        refs.append({"path": p, "name": os.path.basename(p),
                     "kind": (r.get("kind") or "image"),
                     "size": (r.get("size") or "0.92mp").strip()})
    return {
        "mode": (req.get("mode") or "video").strip().lower(),
        "loras": [x for x in (req.get("loras") or []) if isinstance(x, dict)],
        "size": snap_size_token((req.get("size") or "").strip()),
        "frames": str(req.get("frames") or "").strip(),
        "seed": str(req.get("seed") or "42"),
        "audio": (req.get("audio") or "none").strip(),
        "refsize": (req.get("refsize") or "").strip(),
        "ckpt": (req.get("ckpt") or CKPT_DEFAULT).strip(),
        "lora_mode": (req.get("lora_mode") or "pika").strip(),
        "mystic": str(req.get("mystic") if req.get("mystic") is not None else 0.35),
        "turbo": str(req.get("turbo") if req.get("turbo") is not None else 1.0),
        "extra": (req.get("extra") or "").strip(),
        "upscale": bool(req.get("upscale", True)),
        "adv_mode": (req.get("adv_mode") or "normal").strip(),
        "adv_guide": (req.get("adv_guide") or "").strip(),
        "adv_face": (req.get("adv_face") or "").strip(),
        "preset": (req.get("preset") or "").strip(),
        "pins": (req.get("pins") or "").strip(),
        "kf_until": str(req.get("kf_until") or "").strip(),
        "canvas": (req.get("canvas") or "").strip(),
        "mask": (req.get("mask") or "").strip(),
        "mask_grow": str(req.get("mask_grow") or "").strip(),
        "mask_feather": str(req.get("mask_feather") or "").strip(),
        "mask_invert": bool(req.get("mask_invert")),
        "denoise": str(req.get("denoise") or "").strip(),
        "facefix": bool(req.get("facefix")),
        "gpu_limit": str(req.get("gpu_limit") or "").strip(),
        "refmod": (req.get("refmod") or "").strip(),
        "prompt_file": prompt_file,
        "first_frame": _frame_obj(req.get("first_frame")),
        "last_frame": _frame_obj(req.get("last_frame")),
        "refs": refs,
    }


def _guess_refs_from_media(jid):
    """老任务没有存素材路径：按上传文件名里的 HHMMSS 猜同批素材"""
    m = re.match(r"(\d{8})_(\d{6})", jid or "")
    if not m:
        return []
    jsec = int(m.group(2)[:2]) * 3600 + int(m.group(2)[2:4]) * 60 + int(m.group(2)[4:6])
    cands = []
    try:
        for fn in os.listdir(MEDIA_DIR):
            mm = re.match(r"(\d{6})_", fn)
            if not mm:
                continue
            t = mm.group(1)
            fsec = int(t[:2]) * 3600 + int(t[2:4]) * 60 + int(t[4:6])
            d = jsec - fsec
            if -10 <= d <= 1800:
                cands.append((fsec, fn))
    except Exception:
        return []
    if not cands:
        return []
    newest = max(cands)[0]
    out = []
    for fsec, fn in sorted(cands, reverse=True):
        if newest - fsec > 240:
            continue
        fp = os.path.join(MEDIA_DIR, fn)
        low = fn.lower()
        if low.endswith((".mp4", ".mov", ".webm", ".mkv", ".avi")):
            kind = "video"
        elif low.endswith((".mp3", ".wav", ".m4a", ".flac", ".ogg", ".opus", ".aac", ".wma")):
            kind = "audio"
        else:
            kind = "image"
        out.append({"path": fp, "name": fn, "kind": kind,
                    "size": "0.92mp", "url": "/media/" + urllib.parse.quote(fn)})
    return out


def _read_text(path, limit=40000):
    try:
        if path and os.path.exists(path):
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                return f.read()[:limit]
    except Exception:
        pass
    return ""


def recall_job(jid):
    """返回一条任务可复用的参数与素材；新任务走索引，老任务从日志+素材名推断"""
    items = load_index()
    it = next((x for x in items if x.get("id") == jid), None)
    logf = (it or {}).get("log") or os.path.join(JOBS_DIR, jid + ".log")
    if logf and not os.path.exists(logf) and not (it or {}).get("out"):
        return {"err": "找不到这条任务的记录"}

    params = dict((it or {}).get("params") or {})
    guess = False
    txt = _read_text(logf, 200000)

    if not params:
        guess = True
        label = (it or {}).get("label") or ""
        size = (it or {}).get("size") or ""
        frames = str((it or {}).get("frames") or "")
        seed = "42"
        m = re.search(r"(\d+|auto)\s*帧\s*·\s*(\d+x\d+|auto)\s*·\s*seed\s*(\d+)", label)
        if m:
            frames, size, seed = m.group(1), m.group(2), m.group(3)
        ck = re.search(r"weights\s+([^\s|]+)\s*\|", txt)
        myst = re.search(r"MysticXXX_MMH3-V1\s+([\d.]+)", txt)
        turb = re.search(r"minimax_h3_turbo_v4_step600_ema_pruned_comfyui\s+([\d.]+)", txt)
        snd = re.search(r"sound_ms=([\d.]+)", txt)
        params = {
            "size": "" if size in ("", "auto") else size,
            "frames": "" if frames in ("", "auto") else frames,
            "seed": seed,
            "audio": "generate" if (snd and float(snd.group(1)) > 0) else "none",
            "refsize": "0.92mp",
            "ckpt": ck.group(1) if ck else CKPT_DEFAULT,
            "lora_mode": ("both" if ("pika_h3_flex_ref2va" in txt and "MysticXXX" in txt)
                          else "pika" if "pika_h3_flex_ref2va" in txt else "mystic"),
            "mystic": myst.group(1) if myst else "0.35",
            "turbo": turb.group(1) if turb else "1.0",
            "extra": "",
            "upscale": bool((it or {}).get("upscale", True)),
            "prompt_file": os.path.join(JOBS_DIR, jid + "_prompt.txt"),
            "refs": [],
        }

    pfile = params.get("prompt_file") or os.path.join(JOBS_DIR, jid + "_prompt.txt")
    prompt = _read_text(pfile)

    refs = params.get("refs") or []
    if not refs:
        refs = _guess_refs_from_media(jid)
        if refs:
            guess = True

    for r in refs:
        if not r.get("url"):
            r["url"] = "/media/" + urllib.parse.quote(os.path.basename(r.get("path") or r.get("name") or ""))

    return {
        "id": jid,
        "prompt": prompt,
        "mode": params.get("mode") or "video",
        "loras": params.get("loras") or [],
        "size": params.get("size", ""),
        "frames": params.get("frames", ""),
        "seed": params.get("seed", "42"),
        "audio": params.get("audio", "none"),
        "refsize": params.get("refsize", "0.92mp"),
        "ckpt": params.get("ckpt", CKPT_DEFAULT),
        "lora_mode": params.get("lora_mode") or "mystic",
        "mystic": params.get("mystic", "0.35"),
        "turbo": params.get("turbo", "1.0"),
        "extra": params.get("extra", ""),
        "upscale": bool(params.get("upscale", True)),
        "adv_mode": params.get("adv_mode") or "normal",
        "adv_guide": _frame_obj(params.get("adv_guide")),
        "adv_face": _frame_obj(params.get("adv_face")),
        "preset": params.get("preset") or "",
        "pins": params.get("pins") or "",
        "kf_until": params.get("kf_until") or "",
        "canvas": _frame_obj(params.get("canvas")),
        "mask": _frame_obj(params.get("mask")),
        "mask_grow": params.get("mask_grow") or "",
        "mask_feather": params.get("mask_feather") or "",
        "mask_invert": bool(params.get("mask_invert")),
        "denoise": params.get("denoise") or "",
        "facefix": bool(params.get("facefix")),
        "gpu_limit": params.get("gpu_limit") or "",
        "refmod": params.get("refmod") or "",
        "first_frame": params.get("first_frame") or None,
        "last_frame": params.get("last_frame") or None,
        "refs": refs,
        "guess": guess,
    }


def sheet_prompt_path():
    """最新一版四视图模板：prompt_sheet_4view_v<N>.txt 里 N 最大的那个"""
    try:
        best, bn = None, -1
        for f in os.listdir(SHEET_DIR):
            m = re.match(r"prompt_sheet_4view_v(\d+)\.txt$", f)
            if m and int(m.group(1)) > bn:
                bn, best = int(m.group(1)), os.path.join(SHEET_DIR, f)
        if best:
            return best
    except Exception:
        pass
    return SHEET_PROMPT


def make_sheet(mp4, out_png):
    """四视图设定片 -> 抽四镜中间帧 -> 2x2 拼成人物设定表"""
    _ffdir = os.path.dirname(FFMPEG)
    _ffprobe = "ffprobe.exe" if os.name == "nt" else "ffprobe"
    fp = os.path.join(_ffdir, _ffprobe) if _ffdir else _ffprobe
    try:
        r = subprocess.run([fp, "-v", "error", "-show_entries", "format=duration",
                            "-of", "default=nw=1:nk=1", mp4],
                           capture_output=True, creationflags=0x08000000)
        dur = float((r.stdout or b"0").decode().strip() or 0)
    except Exception:
        dur = 0
    if dur <= 0:
        return None
    frames = []
    for i in range(4):
        t = dur * (2 * i + 1) / 8.0
        f = os.path.splitext(out_png)[0] + "_f%d.png" % i
        r = subprocess.run([FFMPEG, "-y", "-v", "error", "-ss", "%.3f" % t, "-i", mp4,
                            "-frames:v", "1", f], capture_output=True, creationflags=0x08000000)
        if r.returncode != 0 or not os.path.exists(f):
            return None
        frames.append(f)
    r = subprocess.run([FFMPEG, "-y", "-v", "error",
                        "-i", frames[0], "-i", frames[1], "-i", frames[2], "-i", frames[3],
                        "-filter_complex",
                        "[0:v][1:v]hstack=inputs=2[a];[2:v][3:v]hstack=inputs=2[b];[a][b]vstack=inputs=2",
                        out_png], capture_output=True, creationflags=0x08000000)
    return out_png if (r.returncode == 0 and os.path.exists(out_png)) else None


def run_job(cmd, jid, outp):
    logf = JOB.get("logfile") or os.path.join(JOBS_DIR, jid + ".log")
    JOB.update(status="loading", started=JOB.get("started") or time.time(),
               cmd=" ".join(cmd), out=outp)
    logline("[%s] 启动 tela render，任务 %s" % (ts(), jid), to_file=False)
    logline("[%s] 输出目标: %s" % (ts(), outp), to_file=False)
    try:
        # 输出直接写日志文件：画布服务重启也不影响正在跑的任务
        lf = open(logf, "w", encoding="utf-8", errors="replace")
        p = subprocess.Popen(cmd, stdout=lf, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL, cwd=BASE, creationflags=0x08000000)
    except Exception as e:
        logline("[%s] 启动失败: %r" % (ts(), e))
        JOB.update(status="error", code=-1, ended=time.time())
        index_update(jid, status="error", ended=time.time(), code=-1)
        return

    with LOCK:
        JOB["pid"] = p.pid

    def tail():
        pos = 0
        rest = b""
        while True:
            alive = p.poll() is None
            data = b""
            try:
                with open(logf, "rb") as f:
                    f.seek(pos)
                    data = f.read()
                    pos += len(data)
            except Exception:
                pass
            rest += data
            if b"\n" in rest:
                parts = rest.split(b"\n")
                rest = parts.pop()
                for raw in parts:
                    s = raw.decode("utf-8", "replace").rstrip()
                    if not s:
                        continue
                    logline(s, to_file=False)
                    low = s.lower()
                    if ("dit_stream" in low or "stages prompt_ms" in low or "sample" in low) and JOB["status"] == "loading":
                        JOB["status"] = "running"
            if not alive and not data:
                break
            time.sleep(0.4)

        if rest:
            for raw in rest.split(b"\n"):
                s = raw.decode("utf-8", "replace").rstrip()
                if s:
                    logline(s, to_file=False)

        try:
            lf.flush()
            lf.close()
        except Exception:
            pass
        code = p.wait()
        with LOCK:
            JOB.update(code=code, ended=time.time())
            JOB.pop("pid", None)
        logline("[%s] 进程结束，返回码 %s" % (ts(), code))
        if code != 0:
            with LOCK:
                JOB["status"] = "error"
            index_update(jid, status="error", ended=time.time(), code=code)
        if os.path.exists(outp):
            # 图生图抖动后处理：仅 PNG + 有 dither 参数时原地施加，视频/无开关不受影响
            if outp.lower().endswith(".png"):
                _d = JOB.get("dither")
                if isinstance(_d, dict) and _d.get("amount"):
                    _amt = _d.get("amount")
                    _kind = str(_d.get("kind") or "random")
                    if apply_dither(outp, _amt, _kind):
                        logline("[%s] 抖动噪点已施加: amount=%s kind=%s" % (ts(), _amt, _kind), to_file=False)
            sz = os.path.getsize(outp)
            with LOCK:
                JOB["media"] = [{"url": "/out/" + urllib.parse.quote(os.path.basename(outp)),
                                 "name": os.path.basename(outp), "size": sz}]
                JOB["status"] = "done"
            index_update(jid, status="done", ended=time.time(), code=code)
            logline("[%s] 成片已生成: %s (%.1f MB)" % (ts(), outp, sz / 1048576.0))
            if JOB.get("upscale") and not outp.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
                up = os.path.splitext(outp)[0] + "_2x.mp4"
                logline("[%s] 2x 超分中（lanczos 纯插值）…" % ts(), to_file=False)
                try:
                    r2 = subprocess.run([FFMPEG, "-y", "-i", outp,
                                         "-vf", "scale=iw*2:ih*2:flags=lanczos",
                                         "-c:v", "libx264", "-crf", "16", "-preset", "medium",
                                         "-pix_fmt", "yuv420p", "-movflags", "+faststart", up],
                                        capture_output=True, creationflags=0x08000000)
                    if r2.returncode == 0 and os.path.exists(up):
                        uz = os.path.getsize(up)
                        with LOCK:
                            JOB["media"].append({"url": "/out/" + urllib.parse.quote(os.path.basename(up)),
                                                 "name": os.path.basename(up), "size": uz})
                        logline("[%s] 2x 成片: %s (%.1f MB)" % (ts(), up, uz / 1048576.0), to_file=False)
                        index_update(jid, out2x=up)
                    else:
                        tail = (r2.stderr or b"").decode("utf-8", "replace").strip().splitlines()[-3:]
                        logline("[%s] 2x 超分失败: %s" % (ts(), " / ".join(tail)), to_file=False)
                except Exception as e:
                    logline("[%s] 2x 超分异常: %r" % (ts(), e), to_file=False)
            if JOB.get("sheet") and not outp.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
                sp = os.path.join(OUT_DIR, os.path.basename(outp)[:-4] + "_sheet.png")
                logline("[%s] 拼四视图：抽四镜中间帧 → 2x2 …" % ts(), to_file=False)
                got = make_sheet(outp, sp)
                if got:
                    sz2 = os.path.getsize(got)
                    with LOCK:
                        JOB["media"].append({"url": "/out/" + urllib.parse.quote(os.path.basename(got)),
                                             "name": os.path.basename(got), "size": sz2})
                    logline("[%s] 四视图: %s (%.1f MB)" % (ts(), got, sz2 / 1048576.0), to_file=False)
                    index_update(jid, sheet=got)
                else:
                    logline("[%s] 四视图拼图失败" % ts(), to_file=False)
        else:
            logline("[%s] 未找到输出文件，见上方报错" % ts())
            if code == 0:
                with LOCK:
                    JOB["status"] = "done"
                index_update(jid, status="done", ended=time.time(), code=code)

    threading.Thread(target=tail, daemon=True).start()


def cancel_job():
    with LOCK:
        pid = JOB.get("pid")
    if pid:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                       capture_output=True, creationflags=0x08000000)
        logline("[%s] 已发送中断命令 (PID %s)" % (ts(), pid))
        return "已中断（PID %s）" % pid
    if tela_running():
        subprocess.run(["taskkill", "/F", "/T", "/IM", "tela.exe"],
                       capture_output=True, creationflags=0x08000000)
        logline("[%s] 已结束外部 tela 进程" % ts())
        return "已结束外部 tela 进程"
    return "没有正在运行的任务"


PAGE_PATH = os.path.join(UI_DIR, "page.html")


def html_ver():
    """page.html 版本号（mtime 毫秒-大小）：前端发现变了就自动刷新页面（热更新）"""
    try:
        st = os.stat(PAGE_PATH)
        return "%d-%d" % (int(st.st_mtime * 1000), st.st_size)
    except Exception:
        return ""


PICK_LOCK = threading.Lock()   # 文件对话框串行化，避免并发弹多个


def pick_model_file():
    """弹系统文件对话框选权重文件，返回完整路径；取消返回空串。django/tkinter 需桌面会话。"""
    with PICK_LOCK:
        try:
            import tkinter as tk
            from tkinter import filedialog
            root = tk.Tk()
            root.withdraw()                      # 不显示主窗口
            root.attributes("-topmost", True)    # 对话框置顶，防止被 cmd/浏览器挡住
            try:
                path = filedialog.askopenfilename(
                    title="选择主权重文件（.safetensors）",
                    filetypes=[("模型权重", "*.safetensors *.bin *.ckpt"),
                               ("safetensors", "*.safetensors"), ("所有文件", "*.*")],
                    initialdir=MODELS_DIR if os.path.isdir(MODELS_DIR) else None,
                )
            finally:
                root.destroy()
            return os.path.normpath(path) if path else ""
        except Exception as e:
            return "__ERROR__" + str(e)
DRAFT_PATH = os.path.join(UI_DIR, "draft.json")  # 画布草稿（提示词 / 参考素材 / 参数），关页面重启后恢复


def list_model_files():
    """列出默认模型目录里的模型文件（根目录 + 两层子目录），供前端下拉的「默认文件夹」区域使用。"""
    exts = (".safetensors", ".bin", ".ckpt", ".gguf")
    out = []
    root = MODELS_DIR
    if not os.path.isdir(root):
        return {"dir": root, "files": []}
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            rel = os.path.relpath(dirpath, root)
            depth = 0 if rel == "." else rel.count(os.sep) + 1
            if depth > 2:
                dirnames[:] = []
                continue
            for fn2 in filenames:
                if fn2.lower().endswith(exts):
                    full = os.path.join(dirpath, fn2)
                    r2 = os.path.relpath(full, root)
                    out.append({"path": os.path.normpath(full), "name": fn2,
                                "dir": os.path.dirname(r2) or ""})
    except Exception:
        pass
    out.sort(key=lambda x: (x["dir"].lower(), x["name"].lower()))
    return {"dir": root, "files": out[:400]}


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _file(self, path):
        if not os.path.exists(path):
            return self._send(404, json.dumps({"err": "not found"}))
        ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
        total = os.path.getsize(path)
        start, end, code = 0, total - 1, 200
        rng = self.headers.get("Range")
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if m:
                if m.group(1):
                    start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), total - 1)
                code = 206
        ln = end - start + 1
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(ln))
        self.send_header("Accept-Ranges", "bytes")
        if code == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, total))
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            left = ln
            while left > 0:
                chunk = f.read(min(262144, left))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except Exception:
                    return
                left -= len(chunk)

    def do_GET(self):
        try:
            u = urllib.parse.urlparse(self.path)
            p, q = u.path, urllib.parse.parse_qs(u.query)
            if p == "/":
                with open(PAGE_PATH, "r", encoding="utf-8") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            if p == "/api/probe":
                # 轻量实时探测（不写配置）：给引导页轮询显示路径是否可用
                root = (q.get("root") or [""])[0]
                md = (q.get("models_dir") or [""])[0]
                return self._send(200, json.dumps(probe_status(root, md), ensure_ascii=False))
            if p == "/api/setup":
                # 是否已配置好 tela；未配置时前端弹出定位引导页
                ready = os.path.isfile(TELA_EXE)
                return self._send(200, json.dumps({
                    "ready": ready, "tela_bin": TELA_EXE, "models_dir": MODELS_DIR,
                    "root": CFG.get("root", ""),
                    "models_found": (_detected or {}).get("models_found", False),
                    "detected": (_detected or {}).get("root", ""),
                    "env_locked": bool(os.environ.get("TELA_BIN")),
                }, ensure_ascii=False))
            if p == "/api/status":
                with LOCK:
                    d = dict(JOB)
                    d["lines"] = JOB["lines"][-260:]
                    d["elapsed"] = ((JOB.get("ended") or time.time()) - JOB["started"]) if JOB.get("started") else 0
                    d.pop("pid", None)
                d["est"] = estimate_seconds(JOB.get("frames"), JOB.get("mp"))
                d["phase"] = parse_phase(d["lines"], d["status"], d["elapsed"], d["est"])
                d["html_ver"] = html_ver()
                d["image_mode"] = True
                if d["status"] == "idle" and tela_running():
                    d["status"] = "running"
                    d["label"] = "检测到 tela.exe 在跑（本页未跟踪的任务）"
                    d["external"] = True
                return self._send(200, json.dumps(d, ensure_ascii=False))
            if p == "/api/gpu":
                return self._send(200, json.dumps(gpu_stat(), ensure_ascii=False))
            if p == "/api/models":
                return self._send(200, json.dumps(list_model_files(), ensure_ascii=False))
            if p == "/api/pick-model":
                path = pick_model_file()
                if path.startswith("__ERROR__"):
                    return self._send(200, json.dumps({"err": path[9:]}, ensure_ascii=False))
                return self._send(200, json.dumps({"path": path}, ensure_ascii=False))
            if p == "/api/sheetprompt":
                txt = ""
                src = sheet_prompt_path()
                if os.path.exists(src):
                    with open(src, "r", encoding="utf-8", errors="replace") as f:
                        txt = f.read()
                return self._send(200, json.dumps({"prompt": txt, "file": src,
                                                   "frames": "56", "size": "736x1312"},
                                                  ensure_ascii=False))
            if p == "/api/jobs":
                items = reconcile_index(sync_index_from_disk())
                return self._send(200, json.dumps({"items": list(reversed(items))}, ensure_ascii=False))
            if p == "/api/draft":
                d = None
                try:
                    if os.path.exists(DRAFT_PATH):
                        with open(DRAFT_PATH, "r", encoding="utf-8") as f:
                            d = json.load(f)
                except Exception:
                    d = None
                if isinstance(d, dict):
                    # 只保留还在 media 目录里的参考素材，避免恢复出坏图（含三种模式各自的素材）
                    try:
                        mdir = os.path.abspath(MEDIA_DIR)
                        def _keep_media(arr):
                            keep = []
                            for m in (arr or []):
                                if not isinstance(m, dict):
                                    continue
                                fp = m.get("path") or ""
                                if fp and os.path.dirname(os.path.abspath(fp)) == mdir and os.path.isfile(fp):
                                    keep.append(m)
                            return keep
                        d["media"] = _keep_media(d.get("media"))
                        modes = d.get("modes")
                        if isinstance(modes, dict):
                            for md in modes.values():
                                if isinstance(md, dict):
                                    md["media"] = _keep_media(md.get("media"))
                    except Exception:
                        pass
                return self._send(200, json.dumps({"draft": d}, ensure_ascii=False))
            if p == "/api/recall":
                jid = (q.get("id") or [""])[0]
                if not jid:
                    return self._send(400, json.dumps({"err": "缺少任务 id"}, ensure_ascii=False))
                return self._send(200, json.dumps(recall_job(jid), ensure_ascii=False))
            if p == "/api/log":
                jid = (q.get("id") or [""])[0]
                fp = os.path.join(JOBS_DIR, jid + ".log")
                txt = ""
                if os.path.exists(fp):
                    with open(fp, "r", encoding="utf-8", errors="replace") as f:
                        txt = f.read()[-400000:]
                return self._send(200, json.dumps({"log": txt}, ensure_ascii=False))
            if p == "/api/outputs":
                items = []
                cand = []
                with LOCK:
                    busy = (os.path.normcase(os.path.abspath(JOB["out"]))
                            if (JOB.get("out") and JOB.get("status") not in ("idle", "done")) else "")
                for root, dirs, files in os.walk(OUT_DIR):
                    dirs[:] = [d for d in dirs if d != "_archive"]
                    for f in files:
                        if f.lower().endswith((".mp4", ".png")):
                            fp = os.path.join(root, f)
                            if busy and os.path.normcase(os.path.abspath(fp)) == busy:
                                continue   # 单个生成（含抖动后处理）真正完成前不对外暴露
                            cand.append((os.path.getmtime(fp), fp, f))
                cand.sort(key=lambda t: -t[0])
                for mt, fp, f in cand:
                    rel = os.path.relpath(fp, OUT_DIR).replace("\\", "/")
                    m = re.match(r"^ui_(\d{8}_\d{6})_([A-Za-z0-9_-]+)_r(\d+)\.(png|mp4)$", f, re.I)
                    items.append({"name": rel, "url": "/out/" + urllib.parse.quote(rel),
                                  "kind": ("image" if f.lower().endswith(".png") else "video"),
                                  "size": os.path.getsize(fp), "mtime": mt,
                                  "batch": (m.group(2) if m else ""),
                                  "round": (int(m.group(3)) if m else 1)})
                    if len(items) >= 80:
                        break
                return self._send(200, json.dumps({"items": items}, ensure_ascii=False))
            if p.startswith("/thumb/"):
                fn = os.path.basename(urllib.parse.unquote(p[7:]))
                if not re.fullmatch(r"[\w.\-]+", fn):
                    return self._send(404, json.dumps({"err": "bad name"}))
                tp = make_thumb(fn)
                if tp:
                    return self._file(tp)
                return self._file(os.path.join(MEDIA_DIR, fn))   # 没有 Pillow / 生成失败 → 原图兜底
            if p.startswith("/media/"):
                return self._file(os.path.join(MEDIA_DIR, os.path.basename(urllib.parse.unquote(p[7:]))))
            if p.startswith("/out/"):
                rel = urllib.parse.unquote(p[5:]).replace("\\", "/")
                if ".." in rel or rel.startswith("/"):
                    return self._send(404, json.dumps({"err": "bad path"}))
                parts = [x for x in rel.split("/") if x]
                return self._file(os.path.join(OUT_DIR, *parts))
            return self._send(404, json.dumps({"err": "no route"}))
        except Exception:
            return self._send(500, json.dumps({"err": traceback.format_exc()}))

    def do_POST(self):
        try:
            u = urllib.parse.urlparse(self.path)
            n = int(self.headers.get("Content-Length") or 0)
            req = json.loads((self.rfile.read(n) if n else b"{}").decode("utf-8") or "{}")

            if u.path == "/api/setup":
                global TELA_EXE, MODELS_DIR
                root = (req.get("root") or "").strip()
                r = probe_tela(root)
                if not r.get("ok"):
                    return self._send(200, json.dumps(r, ensure_ascii=False))
                # 模型目录：前端可显式指定（别人模型放在非标准位置时用），否则用探测结果
                want_models = (req.get("models_dir") or "").strip()
                if want_models:
                    want_models = os.path.abspath(os.path.expanduser(want_models))
                    final_models = want_models
                else:
                    final_models = r["models_dir"]
                cfg = load_config()
                cfg.update({"tela_bin": r["tela_bin"], "models_dir": final_models, "root": r["root"]})
                save_config(cfg)
                if not os.environ.get("TELA_BIN"):
                    TELA_EXE = r["tela_bin"]
                if not os.environ.get("TELA_MODELS"):
                    MODELS_DIR = final_models
                return self._send(200, json.dumps({"ok": True, "tela_bin": TELA_EXE, "models_dir": MODELS_DIR}, ensure_ascii=False))
            if u.path == "/api/upload":
                import base64
                name = os.path.basename(req.get("name") or "ref.bin")
                safe = re.sub(r"[^\w.\-]+", "_", name)
                data = base64.b64decode(req.get("data") or "")
                ext = os.path.splitext(safe)[1].lower()
                if not re.fullmatch(r"\.[a-z0-9]{1,6}", ext):
                    ext = ".bin"
                # 磁盘文件名只用 ASCII：tela 传中文路径会找不到文件
                import hashlib
                fn = datetime.now().strftime("%H%M%S_") + hashlib.md5(data).hexdigest()[:8] + ext
                fp = os.path.join(MEDIA_DIR, fn)
                with open(fp, "wb") as f:
                    f.write(data)
                low = safe.lower()
                if low.endswith((".mp4", ".mov", ".webm", ".mkv", ".avi", ".gif")):
                    kind = "video"
                elif low.endswith((".mp3", ".wav", ".m4a", ".flac", ".ogg", ".opus", ".aac", ".wma")):
                    kind = "audio"
                else:
                    kind = "image"
                out = {"path": fp, "name": safe, "kind": kind,
                       "url": "/media/" + urllib.parse.quote(fn),
                       "size": os.path.getsize(fp)}
                if kind == "image":
                    w, h = img_info(fp)
                    if w and h:
                        out["w"], out["h"] = w, h
                    if make_thumb(fn):
                        out["thumb"] = "/thumb/" + urllib.parse.quote(fn) + "?v=" + str(int(os.path.getmtime(fp)))
                return self._send(200, json.dumps(out, ensure_ascii=False))

            if u.path == "/api/run":
                with LOCK:
                    busy = JOB["status"] in ("loading", "running")
                if busy or tela_running():
                    return self._send(409, json.dumps({"err": "已有任务在跑（GPU 被占用），先停止或等它结束"}, ensure_ascii=False))
                if not (req.get("prompt") or "").strip():
                    return self._send(400, json.dumps({"err": "提示词不能为空"}, ensure_ascii=False))
                cmd, jid, outp, pf = build_cmd(req)
                size = snap_size_token((req.get("size") or "").strip())
                frames = (req.get("frames") or "").strip()
                is_image = (req.get("mode") or "").strip().lower() == "image"
                mp = parse_mp(size) if size and size != "auto" else None
                _lm = (req.get("lora_mode") or "pika").strip().lower()
                _ltag = {"none": "无 LoRA", "pika": "pika", "mystic": "Mystic", "both": "pika+Mystic"}.get(_lm, "pika")
                _nl = len([x for x in (req.get("loras") or []) if isinstance(x, dict) and str(x.get("path") or "").strip()])
                if _nl:   # 显式 LoRA 行也要进 label，别再谎报"无 LoRA"
                    _ltag = ("LoRA×%d" % _nl) if _lm == "none" else (_ltag + " + LoRA×%d" % _nl)
                if is_image:
                    _ltag = "H3 Image" + (" + LoRA×%d" % _nl if _nl else "")
                label = ("单张 · %s · seed %s · %s" % (size or "auto", req.get("seed") or 42, _ltag)) if is_image else ("%s 帧 · %s · seed %s · %s" % (frames or "auto", size or "auto", req.get("seed") or 42, _ltag))
                logf = os.path.join(JOBS_DIR, jid + ".log")
                with LOCK:
                    JOB.clear()
                    JOB.update(id=jid, status="loading", started=time.time(), ended=None, out=outp,
                               code=None, logfile=logf, lines=[], media=[],
                               frames=int(frames) if frames.isdigit() else None,
                               size=size, mp=mp, label=label,
                               upscale=bool(req.get("upscale", True)),
                               sheet=bool(req.get("sheet", False)),
                               dither=(req.get("dither") if is_image and isinstance(req.get("dither"), dict) else None))
                    jframes, jmp = JOB["frames"], JOB["mp"]
                index_upsert({"id": jid, "started": time.time(), "ended": None, "status": "loading",
                              "label": label, "frames": jframes, "size": size, "mp": jmp,
                              "out": outp, "log": logf, "code": None,
                              "refs": len(req.get("refs") or []),
                              "upscale": bool(req.get("upscale", True)),
                              "sheet": bool(req.get("sheet", False)),
                              "params": collect_params(req, pf)})
                threading.Thread(target=run_job, args=(cmd, jid, outp), daemon=True).start()
                return self._send(200, json.dumps({"ok": True, "job": jid, "cmd": " ".join(cmd),
                                                   "est": estimate_seconds(jframes, jmp)},
                                                  ensure_ascii=False))

            if u.path == "/api/cancel":
                return self._send(200, json.dumps({"msg": cancel_job()}, ensure_ascii=False))

            if u.path == "/api/draft":
                if req.get("clear"):
                    try:
                        if os.path.exists(DRAFT_PATH):
                            os.remove(DRAFT_PATH)
                    except Exception:
                        pass
                    return self._send(200, json.dumps({"ok": True, "cleared": True}, ensure_ascii=False))
                if len(json.dumps(req, ensure_ascii=False)) > 2_000_000:
                    return self._send(413, json.dumps({"err": "草稿太大"}, ensure_ascii=False))
                tmp = DRAFT_PATH + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(req, f, ensure_ascii=False)
                os.replace(tmp, DRAFT_PATH)
                return self._send(200, json.dumps({"ok": True, "saved": req.get("saved")}, ensure_ascii=False))

            if u.path == "/api/freevram":
                return self._send(200, json.dumps({"msgs": free_vram(), "gpu": gpu_stat()}, ensure_ascii=False))

            return self._send(404, json.dumps({"err": "no route"}))
        except ValueError as e:
            return self._send(400, json.dumps({"err": str(e)}, ensure_ascii=False))
        except Exception:
            return self._send(500, json.dumps({"err": traceback.format_exc()}, ensure_ascii=False))


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    try:
        sync_index_from_disk()
    except Exception:
        pass
    print("TELA 画布: http://%s:%d" % (HOST, PORT))
    class _Srv(ThreadingHTTPServer):
        daemon_threads = True
        request_queue_size = 64       # 默认 5：慢请求多时容易排满，放大
    srv = _Srv((HOST, PORT), H)
    threading.Timer(1.2, lambda: webbrowser.open("http://%s:%d" % (HOST, PORT))).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

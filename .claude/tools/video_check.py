#!/usr/bin/env python3
"""대사 점검 + 화면 점검 도구 (AI 회사 '대사 점검' 담당용)

사용법:
  python3 video_check.py 영상.mp4 --script 대본.txt --out 결과폴더 [--asr-model small]

하는 일 (한 번에):
  1. 영상 정보: 길이, 해상도, 소리 유무, 음량(LUFS), 최고 음량
  2. 장면 바뀌는 시각 찾기 -> 대본 장면 수·시간과 비교
  3. 1초마다 한 장씩 뽑아 시간표가 찍힌 모아보기 그림(contact sheet) 만들기
  4. 소리 모양(파형) 그림 만들기
  5. 장면마다 화면 글자 읽기(OCR, 한국어) -> 대본 자막·숫자와 비교
  6. 받아쓰기 모델이 있으면 소리를 글자로 바꿔 대본 대사와 한 줄씩 비교
     (모델이 없으면 이 단계만 건너뛰고 나머지는 그대로 함)

대본 파일: 줄마다 "S1 (0~4초) 또박이: "대사" / 티끌이: "대사" / 자막: 자막글" 형식.
S, L, T 로 시작하는 장면 줄만 읽어요. 다른 줄은 무시해요.

결과: 결과폴더/report.md, sheet_*.png, waveform.png, frames/, asr.json(받아쓰기 했을 때)
외부 프로그램: ffmpeg, ffprobe, tesseract(kor). 받아쓰기는 faster-whisper(선택).
"""
import argparse
import difflib
import json
import os
import re
import shutil
import subprocess
import sys

# ---------------------------------------------------------------- 숫자 읽기

KDIGIT = {"영": 0, "공": 0, "일": 1, "이": 2, "삼": 3, "사": 4, "오": 5,
          "육": 6, "륙": 6, "칠": 7, "팔": 8, "구": 9}
KSMALL = {"십": 10, "백": 100, "천": 1000}
KBIG = {"만": 10 ** 4, "억": 10 ** 8, "조": 10 ** 12}


def korean_to_int(s):
    """'이백삼십팔만' -> 2380000, '천사백만' -> 14000000. 실패하면 None."""
    total, section, num = 0, 0, 0
    seen = False
    for ch in s:
        if ch in KDIGIT:
            num = KDIGIT[ch]
            seen = True
        elif ch in KSMALL:
            section += (num or 1) * KSMALL[ch]
            num = 0
            seen = True
        elif ch in KBIG:
            section += num
            total += (section or 1) * KBIG[ch]
            section, num = 0, 0
            seen = True
        else:
            return None
    return total + section + num if seen else None


NUM_RE = re.compile(
    r"(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*(조|억|천만|백만|십만|만|천)?\s*(원|%|퍼센트|년|월|일|초|분|살|세)?")
KNUM_RE = re.compile(
    r"(?<![\d,.])([영공일이삼사오육륙칠팔구십백천만억조]{1,12})\s*(원|퍼센트|프로|년)")
UNIT_MULT = {"조": 10 ** 12, "억": 10 ** 8, "천만": 10 ** 7, "백만": 10 ** 6,
             "십만": 10 ** 5, "만": 10 ** 4, "천": 1000}


def extract_numbers(text):
    """글 속 숫자를 (값, 단위) 모음으로. '238만 원' 과 '2,380,000원' 은 같은 값."""
    out = []
    t = text.replace("만 원", "만원")
    for m in NUM_RE.finditer(t):
        raw, mult, unit = m.group(1), m.group(2), m.group(3) or ""
        try:
            v = float(raw.replace(",", ""))
        except ValueError:
            continue
        if mult:
            v *= UNIT_MULT[mult]
            unit = unit or "원"
        unit = {"퍼센트": "%"}.get(unit, unit)
        if unit not in ("%", "년"):
            if v < 1000:
                continue  # 1년, 3단계 같은 작은 수는 빼고 금액·%·연도만 봐요
            unit = "원"  # 3,000,000 처럼 '원'이 없어도 금액으로 봐요
        if unit == "년" and v < 1900:
            continue
        out.append((int(v) if v == int(v) else v, unit))
    for m in KNUM_RE.finditer(t):
        if not re.search(r"[영공일이삼사오육륙칠팔구십백천]", m.group(1)):
            continue  # '만원'처럼 단위만 있는 말은 숫자가 아님
        v = korean_to_int(m.group(1))
        if v is None or v == 0:
            continue
        unit = {"퍼센트": "%", "프로": "%"}.get(m.group(2), m.group(2))
        if unit == "원" and v < 1000 or unit == "년" and v < 1900:
            continue
        out.append((v, unit))
    return out


def _canon(m, korean):
    if korean:
        if not re.search(r"[영공일이삼사오육륙칠팔구십백천]", m.group(1)):
            return None
        v = korean_to_int(m.group(1))
        unit = {"퍼센트": "%", "프로": "%"}.get(m.group(2), m.group(2))
    else:
        try:
            v = float(m.group(1).replace(",", ""))
        except ValueError:
            return None
        if m.group(2):
            v *= UNIT_MULT[m.group(2)]
        unit = {"퍼센트": "%"}.get(m.group(3) or "", m.group(3) or "")
        if m.group(2) and not unit:
            unit = "원"
    if v is None:
        return None
    v = int(v) if v == int(v) else v
    return f"{v}{unit}"


def normalize_numbers(text, times=None):
    """숫자 말을 같은 꼴로: '238만 원'·'이백삼십팔만 원' -> '2380000원'. times 는 글자마다 시각."""
    if times is None:
        times = [0.0] * len(text)
    for rx, korean in ((KNUM_RE, True), (NUM_RE, False)):
        out, tout, pos = [], [], 0
        for m in rx.finditer(text):
            rep = _canon(m, korean)
            if rep is None or not m.group(0).strip():
                continue
            out.append(text[pos:m.start()]); tout += times[pos:m.start()]
            out.append(rep); tout += [times[m.start()]] * len(rep)
            pos = m.end()
        out.append(text[pos:]); tout += times[pos:]
        text, times = "".join(out), tout
    return text, times


def fmt_num(n):
    v, u = n
    if isinstance(v, int) and v >= 1000 and u in ("원", ""):
        return f"{v:,}{u}"
    return f"{v}{u}"


# ---------------------------------------------------------------- 대본 읽기

SCENE_RE = re.compile(r"^\s*([SLT]\d+)\s*\(([\d.]+)\s*[~\-]\s*([\d.]+)\s*초\)\s*(.*)$")
SAY_RE = re.compile(r"([가-힣A-Za-z]+)\s*:\s*\"([^\"]+)\"")
CAP_RE = re.compile(r"자막\s*:\s*(.+)$")


def read_script(path):
    scenes = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            m = SCENE_RE.match(line.strip())
            if not m:
                continue
            sid, a, b, rest = m.groups()
            lines = [(who, said) for who, said in SAY_RE.findall(rest)]
            cap = CAP_RE.search(rest)
            scenes.append({"id": sid, "start": float(a), "end": float(b),
                           "lines": lines, "caption": cap.group(1).strip() if cap else ""})
    return scenes


# ---------------------------------------------------------------- ffmpeg 도우미

def run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True)


def probe(video):
    r = run(["ffprobe", "-v", "error", "-show_entries",
             "format=duration:stream=codec_type,codec_name,width,height,r_frame_rate,sample_rate,channels",
             "-of", "json", video])
    return json.loads(r.stdout or "{}")


def loudness(video):
    r = run(["ffmpeg", "-hide_banner", "-nostats", "-i", video,
             "-af", "ebur128=peak=true", "-f", "null", "-"])
    txt = r.stderr.split("Summary:")[-1]
    i = re.search(r"I:\s*(-?[\d.]+) LUFS", txt)
    p = re.search(r"Peak:\s*(-?[\d.]+) dBFS", txt)
    return (float(i.group(1)) if i else None, float(p.group(1)) if p else None)


def scene_cuts(video, thresh=0.06, min_gap=1.0):
    r = run(["ffmpeg", "-hide_banner", "-nostats", "-i", video, "-vf",
             f"select='gt(scene,{thresh})',showinfo", "-f", "null", "-"])
    times = [float(x) for x in re.findall(r"pts_time:([\d.]+)", r.stderr)]
    cuts = []
    for t in times:
        if not cuts or t - cuts[-1] >= min_gap:
            cuts.append(t)
    return cuts


def silences(video, noise="-35dB", d=0.25):
    r = run(["ffmpeg", "-hide_banner", "-nostats", "-i", video, "-af",
             f"silencedetect=noise={noise}:d={d}", "-f", "null", "-"])
    st = [float(x) for x in re.findall(r"silence_start: ([\d.]+)", r.stderr)]
    en = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", r.stderr)]
    return list(zip(st, en + [None] * (len(st) - len(en))))


def find_font():
    for p in ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
              "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
        if os.path.exists(p):
            return p
    return None


def contact_sheets(video, out, duration, w, h, fps=1.0, cols=10, rows=3):
    """1초마다 한 장, 각 칸 위에 시간(초) 표시."""
    tile_w = 216 if h >= w else 384
    tile_h = int(tile_w * h / w) if w else 384
    font = find_font()
    label = ""
    if font:
        label = (f",drawtext=fontfile={font}:text='%{{eif\\:t\\:d}}s':x=6:y=6:"
                 "fontsize=28:fontcolor=white:box=1:boxcolor=black@0.7:boxborderw=6")
    per = cols * rows
    n = int(duration * fps) + 1
    paths = []
    for k in range((n + per - 1) // per):
        start = k * per / fps
        p = os.path.join(out, f"sheet_{k + 1:02d}.png")
        run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", str(start), "-i", video,
             "-vf", f"fps={fps},scale={tile_w}:{tile_h}{label},tile={cols}x{rows}:padding=4",
             "-frames:v", "1", p])
        if os.path.exists(p):
            paths.append(p)
    return paths


def waveform(video, out, duration, cuts=()):
    """소리 크기 그래프: 1초마다 눈금, 장면 바뀐 곳은 빨간 선. 대사 덩어리와 장면을 같이 봐요."""
    import array
    import math
    r = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", video, "-ac", "1",
                        "-ar", "8000", "-f", "s16le", "-"], capture_output=True)
    pcm = array.array("h", r.stdout)
    if not pcm:
        return None
    step = 400  # 0.05초
    db = []
    for i in range(0, len(pcm), step):
        chunk = pcm[i:i + step]
        rms = math.sqrt(sum(x * x for x in chunk) / len(chunk)) / 32768 if chunk else 0
        db.append(max(-45.0, 20 * math.log10(rms)) if rms > 0 else -45.0)
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return None
    pps = 60  # 1초 = 60px
    W, H = max(600, int(duration * pps) + 40), 260
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)
    font_path = find_font()
    font = ImageFont.truetype(font_path, 14) if font_path else None
    top, bot = 20, 220
    for sec in range(int(duration) + 1):
        x = 20 + sec * pps
        d.line([(x, top), (x, bot)], fill="#ddd")
        d.text((x - 4, bot + 8), str(sec), fill="black", font=font)
    for k, v in enumerate(db):
        x = 20 + k * 0.05 * pps
        h = (v + 45) / 45 * (bot - top)
        d.line([(x, bot), (x, bot - h)], fill="#2a9d8f", width=3)
    for c in cuts:
        x = 20 + c * pps
        d.line([(x, top - 10), (x, bot)], fill="red", width=2)
    p = os.path.join(out, "waveform.png")
    img.save(p)
    return p


def grab(video, t, path, crop=None):
    vf = []
    if crop:  # (y0, y1) 비율
        vf.append(f"crop=iw:ih*{crop[1] - crop[0]}:0:ih*{crop[0]}")
        vf.append("scale=iw*2:ih*2")
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{t:.2f}", "-i", video,
           "-frames:v", "1"]
    if vf:
        cmd += ["-vf", ",".join(vf)]
    run(cmd + [path])
    return os.path.exists(path)


def ocr(path, psm=11):
    if not shutil.which("tesseract"):
        return ""
    r = run(["tesseract", path, "-", "-l", "kor+eng", "--psm", str(psm)])
    return re.sub(r"\s+", " ", r.stdout).strip()


def squash(s):
    return re.sub(r"[^0-9가-힣a-zA-Z%]", "", s)


def coverage(want, text):
    """대본 글(want)의 글자 중 화면 글(text)에서 순서대로 찾은 비율. 화면 배치와 상관없음."""
    a, b = squash(want), squash(text)
    if not a:
        return 1.0
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    return sum(x.size for x in sm.get_matching_blocks()) / len(a)


# ---------------------------------------------------------------- 받아쓰기

def transcribe(video, model_name, model_dir):
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        return None, "faster-whisper 가 설치돼 있지 않아요"
    try:
        model = WhisperModel(model_name, device="cpu", compute_type="int8",
                             download_root=model_dir)
    except Exception as e:  # 모델을 못 받으면 여기서 멈춤
        return None, f"받아쓰기 모델을 불러오지 못했어요: {str(e).splitlines()[-1][:160]}"
    segs, _ = model.transcribe(video, language="ko", word_timestamps=True,
                               vad_filter=True, beam_size=5)
    words = []
    for s in segs:
        for w in (s.words or []):
            words.append({"start": round(w.start, 2), "end": round(w.end, 2), "text": w.word})
    return words, None


def align(scenes, words):
    """대본 대사와 받아쓴 글을 글자 단위로 맞춰, 줄마다 들린 말·시각·일치율을 구함."""
    raw, raw_t = [], []
    for w in words:
        raw.append(w["text"]); raw_t += [w["start"]] * len(w["text"])
    text, times = normalize_numbers("".join(raw).replace("만 원", "만원"), raw_t)
    heard_chars, heard_time = [], []
    for ch, t in zip(text, times):
        if squash(ch):
            heard_chars.append(ch)
            heard_time.append(t)
    heard = "".join(heard_chars)
    lines, script_chars, owner = [], [], []
    for sc in scenes:
        for who, said in sc["lines"]:
            idx = len(lines)
            lines.append({"scene": sc["id"], "who": who, "text": said,
                          "plan": f"{sc['start']:g}~{sc['end']:g}초"})
            for ch in squash(normalize_numbers(said.replace("만 원", "만원"))[0]):
                script_chars.append(ch)
                owner.append(idx)
    sm = difflib.SequenceMatcher(None, "".join(script_chars), heard, autojunk=False)
    hits = [[] for _ in lines]
    for a, b, size in sm.get_matching_blocks():
        for k in range(size):
            hits[owner[a + k]].append(b + k)
    for i, ln in enumerate(lines):
        n = len(squash(normalize_numbers(ln["text"].replace("만 원", "만원"))[0])) or 1
        hb = hits[i]
        ln["match"] = round(len(hb) / n, 2)
        if hb:
            lo, hi = min(hb), max(hb)
            ln["heard"] = heard[lo:hi + 1]
            ln["at"] = f"{heard_time[lo]:.1f}초"
        else:
            ln["heard"], ln["at"] = "", "-"
        want = sorted(set(extract_numbers(ln["text"])), key=str)
        got = set(extract_numbers(ln["heard"]))
        ln["num_missing"] = [fmt_num(x) for x in want if x not in got]
    return lines


# ---------------------------------------------------------------- 보고서

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("video")
    ap.add_argument("--script", help="대본 파일(장면 줄 S1 (0~4초) ...)")
    ap.add_argument("--out", default="video_check_out")
    ap.add_argument("--fps", type=float, default=1.0)
    ap.add_argument("--asr-model", default="small", help="tiny/base/small/medium 또는 모델 폴더 경로, none=건너뛰기")
    ap.add_argument("--model-dir", default=os.path.expanduser("~/whisper-models"))
    ap.add_argument("--caption-box", default="0.68,0.95", help="자막 상자 세로 위치 비율 (위,아래)")
    args = ap.parse_args()

    v = args.video
    os.makedirs(os.path.join(args.out, "frames"), exist_ok=True)
    info = probe(v)
    dur = float(info.get("format", {}).get("duration", 0) or 0)
    vs = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), {})
    au = next((s for s in info.get("streams", []) if s.get("codec_type") == "audio"), None)
    W, H = int(vs.get("width", 0) or 0), int(vs.get("height", 0) or 0)
    lufs, peak = loudness(v) if au else (None, None)
    cuts = [c for c in scene_cuts(v) if c < dur - 0.3]
    bounds = [0.0] + cuts + [dur]
    shots = [(bounds[i], bounds[i + 1]) for i in range(len(bounds) - 1)]
    scenes = read_script(args.script) if args.script else []
    sheets = contact_sheets(v, args.out, dur, W, H, fps=args.fps)
    cy = tuple(float(x) for x in args.caption_box.split(","))
    wave = waveform(v, args.out, dur, cuts) if au else None

    R = []
    name = os.path.basename(v)
    R.append(f"# 점검 보고서: {name}\n")
    R.append("## 1. 영상 정보")
    R.append(f"- 길이: {dur:.1f}초" + (f" (대본 예상 {scenes[-1]['end']:g}초)" if scenes else ""))
    R.append(f"- 화면: {W}x{H}, {vs.get('r_frame_rate', '?')} fps"
             + (" (세로 9:16)" if H and abs(H / W - 16 / 9) < 0.01 else
                " (가로 16:9)" if W and abs(W / H - 16 / 9) < 0.01 else ""))
    if au:
        R.append(f"- 소리: 있음 ({au.get('codec_name')}, {au.get('channels')}채널)")
        if lufs is not None:
            note = "적당" if -18 <= lufs <= -12 else ("작음" if lufs < -18 else "큼")
            R.append(f"- 음량: {lufs} LUFS ({note}, 유튜브 기준 약 -14)"
                     + (f", 최고 {peak} dBFS" + (" ⚠ 찢어질 수 있음" if peak > -1 else "") if peak is not None else ""))
        sil = silences(v)
        if sil and sil[0][0] < 0.3:
            R.append(f"- 시작 무음 {sil[0][1] or 0:.1f}초")
        tail = [s for s in sil if s[1] is None or s[1] >= dur - 0.1]
        if not tail:
            R.append("- ⚠ 끝까지 소리가 이어져요. 마지막 대사가 잘렸는지 들어 보세요.")
    else:
        R.append("- ⚠ 소리 트랙이 없어요")

    R.append("\n## 2. 장면 (화면이 바뀐 시각)")
    R.append(f"- 찾은 장면 {len(shots)}개" + (f" / 대본 장면 {len(scenes)}개" if scenes else ""))
    if scenes and len(shots) != len(scenes):
        R.append("- ⚠ 장면 수가 대본과 달라요. 모아보기 그림으로 확인하세요.")
    R.append("\n| 장면 | 영상 시각 | 대본 시각 | 자막 일치 | 대본 숫자 중 화면에 없는 것 |")
    R.append("|---|---|---|---|---|")
    ocr_dump = []
    for i, (a, b) in enumerate(shots):
        mid = a + (b - a) * 0.6
        full = os.path.join(args.out, "frames", f"scene{i + 1:02d}.png")
        capf = os.path.join(args.out, "frames", f"scene{i + 1:02d}_caption.png")
        grab(v, mid, full)
        grab(v, mid, capf, crop=cy)
        t_full, t_cap = ocr(full), ocr(capf, psm=6)
        ocr_dump.append((i + 1, a, b, t_cap, t_full))
        sc = scenes[i] if i < len(scenes) else None
        if sc:
            ratio = max(coverage(sc["caption"], t_cap), coverage(sc["caption"], t_full))
            want = set(extract_numbers(sc["caption"] + " " + " ".join(s for _, s in sc["lines"])))
            got = set(extract_numbers(t_full + " " + t_cap))
            miss = [fmt_num(x) for x in sorted(want, key=str) if x not in got]
            R.append(f"| {sc['id']} | {a:.1f}~{b:.1f}초 | {sc['start']:g}~{sc['end']:g}초 | "
                     f"{ratio:.0%} | {', '.join(miss) or '없음'} |")
        else:
            R.append(f"| ({i + 1}) | {a:.1f}~{b:.1f}초 | - | - | - |")
    R.append("\n자막 일치는 글자 읽기(OCR) 기준이라 80% 이상이면 대체로 같아요. 낮으면 화면을 직접 보세요."
             " 숫자 칸은 대사·자막 숫자 중 화면 글자에서 못 찾은 것이에요(읽기 실수일 수 있음).")

    R.append("\n## 3. 대사 (받아쓰기)")
    words, err = (None, "건너뜀(--asr-model none)") if args.asr_model == "none" else \
        transcribe(v, args.asr_model, args.model_dir)
    if words is None:
        R.append(f"- 받아쓰기 못 함: {err}")
        R.append("- 대사는 사람이 직접 들어서 확인하세요. 대본 숫자 읽기 목록:")
        for sc in scenes:
            for who, said in sc["lines"]:
                nums = extract_numbers(said)
                if nums:
                    R.append(f"  - {sc['id']} {who}: \"{said}\" → 숫자 {', '.join(fmt_num(n) for n in nums)}")
    else:
        with open(os.path.join(args.out, "asr.json"), "w", encoding="utf-8") as f:
            json.dump(words, f, ensure_ascii=False, indent=1)
        heard_all = "".join(w["text"] for w in words).strip()
        R.append(f"- 들린 말 전체: {heard_all}")
        if scenes:
            R.append("\n| 장면 | 누구 | 대본 대사 | 들린 말 | 시각 | 일치 | 빠진 숫자 |")
            R.append("|---|---|---|---|---|---|---|")
            for ln in align(scenes, words):
                flag = "⚠ " if ln["match"] < 0.8 or ln["num_missing"] else ""
                R.append(f"| {ln['scene']} | {ln['who']} | {ln['text']} | {ln['heard']} | {ln['at']} | "
                         f"{flag}{ln['match']:.0%} | {', '.join(ln['num_missing']) or '없음'} |")
            R.append("\n일치 80% 미만이거나 숫자가 빠진 줄(⚠)만 직접 들어 보면 돼요."
                     " 받아쓰기는 목소리 톤, 자연스러운 발음, 캐릭터별 목소리 구분은 판단하지 못해요.")

    R.append("\n## 4. 직접 볼 그림")
    for p in sheets:
        R.append(f"- 모아보기: {os.path.basename(p)} (칸마다 왼쪽 위 숫자 = 초)")
    if wave:
        R.append("- 소리 크기 그래프: waveform.png (아래 숫자 = 초, 빨간 선 = 장면 바뀜, 초록 덩어리 = 소리)")
    R.append("- 장면별 원본 화면: frames/")

    R.append("\n## 부록: 장면별 화면 글자(OCR 원문)")
    for i, a, b, tc, tf in ocr_dump:
        R.append(f"- ({i}) {a:.1f}~{b:.1f}초 자막칸: {tc[:200]}")
    with open(os.path.join(args.out, "report.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(R) + "\n")
    print("\n".join(R))


if __name__ == "__main__":
    sys.exit(main())

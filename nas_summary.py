"""NAS 情景总结生成（docs/NAS_AUTO_IMPORT.md §十三）。

对同一天的照片，调用 OpenAI 兼容视觉网关，生成温暖幽默、<30 字的短总结，
作为日记条目正文草稿。总结失败不阻塞导入（调用方回落模板文案）。

后端（NAS_SUMMARY_BACKEND）：
  - cloud：云网关（默认 aigw.telecomjs.com，OpenAI 兼容）
  - local：本地 Ollama（http://localhost:11434/v1，同为 OpenAI 兼容）

仅用标准库 + Pillow（app/worker 已有），不新增依赖。
"""
import base64
import io
import json
import os
import urllib.error
import urllib.request

from PIL import Image, ImageOps

# ---- configuration (docs §13) ----
SUMMARY_ENABLED = os.environ.get('NAS_SUMMARY_ENABLED', '0') == '1'
SUMMARY_BACKEND = os.environ.get('NAS_SUMMARY_BACKEND', 'cloud')
SUMMARY_MAX_PHOTOS = int(os.environ.get('NAS_SUMMARY_MAX_PHOTOS', '6'))
SUMMARY_TIMEOUT = int(os.environ.get('NAS_SUMMARY_TIMEOUT', '120'))

# cloud 后端（已实测 2026-12-15，见 docs §13.3）
CLOUD_API_BASE = os.environ.get('NAS_SUMMARY_API_BASE', 'https://aigw.telecomjs.com/v1')
CLOUD_API_KEY = os.environ.get('NAS_SUMMARY_API_KEY', '')
CLOUD_MODEL = os.environ.get('NAS_SUMMARY_MODEL', 'qwen3.8-omni-flash')
# local 后端（Ollama OpenAI 兼容端点）
LOCAL_API_BASE = os.environ.get('NAS_SUMMARY_LOCAL_BASE', 'http://localhost:11434/v1')
LOCAL_MODEL = os.environ.get('NAS_SUMMARY_LOCAL_MODEL', 'qwen2.5vl:7b')

SUMMARY_PROMPT = os.environ.get(
    'NAS_SUMMARY_PROMPT',
    '你是孩子的家长，正在记录孩子的成长日记。请根据这些照片（可能来自同一天的不同时刻）为这一天写日记。'
    '严格按两行输出，不要其他任何文字：\n'
    '第一行：标题（5~12 字，概括当天情景，不加引号）\n'
    '第二行：正文（少于 30 字，温暖幽默、可带表情符号、只描述照片里可见的内容、不虚构没看到的细节）\n'
    '直接输出这两行，不要加序号、引号或解释。',
)

# ---- GPS 地点线 (docs §13.1/13.2) ----
GEO_USER_AGENT = os.environ.get('NAS_GEO_USER_AGENT',
                                'child-diary/1.0 (private family diary)')
GEO_ZOOM = int(os.environ.get('NAS_GEO_ZOOM', '14'))
GEO_TIMEOUT = int(os.environ.get('NAS_GEO_TIMEOUT', '10'))


def _backend_config(backend=None):
    backend = backend or SUMMARY_BACKEND
    if backend == 'local':
        return LOCAL_API_BASE, '', LOCAL_MODEL
    return CLOUD_API_BASE, CLOUD_API_KEY, CLOUD_MODEL


def _image_data_url(path, max_edge=1024):
    """压缩图片到长边 max_edge，返回 data URL（base64 JPEG）。"""
    img = Image.open(path)
    img = ImageOps.exif_transpose(img).convert('RGB')
    w, h = img.size
    if max(w, h) > max_edge:
        ratio = max_edge / max(w, h)
        img = img.resize((int(w * ratio), int(h * ratio)), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, 'JPEG', quality=82)
    return 'data:image/jpeg;base64,' + base64.b64encode(buf.getvalue()).decode()


def _pick_spread(paths, k):
    """均匀抽样 k 张代表照（覆盖一天内不同时段）。"""
    if len(paths) <= k:
        return list(paths)
    if k <= 1:
        return [paths[len(paths) // 2]]
    idxs = sorted({round(i * (len(paths) - 1) / (k - 1)) for i in range(k)})
    return [paths[i] for i in idxs]


def generate_summary(image_paths, date, place='', backend=None,
                     api_base=None, api_key=None, model=None, timeout=None):
    """生成一天照片的标题+正文总结。成功返回 (title, content)，失败返回 None。

    image_paths: 该天照片的本地路径列表（按拍摄时间排序为佳）。
    date: 'YYYY-MM-DD'，仅作提示词上下文。
    place: 可选地名（M2 地点线）。
    """
    image_paths = [p for p in image_paths if p and os.path.exists(p)]
    if not image_paths:
        return None
    if SUMMARY_MAX_PHOTOS > 0:
        image_paths = _pick_spread(image_paths, SUMMARY_MAX_PHOTOS)

    base, key, mdl = (api_base, api_key, model) if api_base else _backend_config(backend)
    timeout = timeout or SUMMARY_TIMEOUT
    if not base:
        return None

    parts = [{'type': 'text', 'text': _build_prompt(date, place)}]
    for p in image_paths:
        try:
            parts.append({'type': 'image_url',
                          'image_url': {'url': _image_data_url(p)}})
        except Exception:
            continue
    if len(parts) == 1:
        return None  # no usable images

    payload = json.dumps({
        'model': mdl,
        'messages': [{'role': 'user', 'content': parts}],
        'max_tokens': 150,
        'temperature': 0.7,
    }).encode()
    url = base.rstrip('/') + '/chat/completions'
    headers = {'Content-Type': 'application/json'}
    if key:
        headers['Authorization'] = f'Bearer {key}'
    req = urllib.request.Request(url, data=payload, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode())
    except (urllib.error.URLError, OSError, ValueError):
        # 返回 None 让调用方回落模板文案，不阻塞导入
        return None
    try:
        text = data['choices'][0]['message']['content'].strip()
    except (KeyError, IndexError, TypeError):
        return None
    title, content = _parse_title_content(text)
    if not content:
        return None
    return title, content


def _parse_title_content(text):
    """解析模型两行输出。返回 (title, content)；容错单行输出。"""
    text = (text or '').strip().strip('"\'“”‘’')
    lines = [ln.strip().strip('"\'“”‘’') for ln in text.split('\n') if ln.strip()]
    if not lines:
        return '', ''

    def _strip_tag(s):
        s = s.strip()
        low = s.lower()
        for tag in ('标题', '正文', '内容', 'title', 'content'):
            for sep in ('：', ':'):
                if low.startswith(tag + sep):
                    return s[len(tag) + 1:].strip()
        return s

    title = _strip_tag(lines[0])
    if len(lines) >= 2:
        content = ' '.join(_strip_tag(ln) for ln in lines[1:]).strip()
    else:
        content = title
        title = title[:12]
    if not title:
        title = (content or '日记')[:12]
    if not content:
        content = title
    return title.strip(), content.strip()


def _build_prompt(date, place=''):
    ctx = f'照片拍摄日期：{date}。'
    if place:
        ctx += f'地点：{place}。'
    return ctx + '\n' + SUMMARY_PROMPT


# ---- GPS 提取 / 逆地理编码 ----

def _dms_to_deg(v):
    """EXIF 度分秒 tuple -> 十进制度。"""
    try:
        return float(v[0]) + float(v[1]) / 60 + float(v[2]) / 3600
    except (TypeError, ValueError, IndexError):
        return None


def extract_gps(path):
    """从 JPEG/HEIC EXIF 提取 GPS，返回 (lat, lon) 或 None。"""
    try:
        img = Image.open(path)
        gps = img.getexif().get_ifd(0x8825)
        if not gps:
            return None
        lat = _dms_to_deg(gps.get(2))
        lon = _dms_to_deg(gps.get(4))
        if lat is None or lon is None:
            return None
        if gps.get(1) in ('S', 's'):
            lat = -lat
        if gps.get(3) in ('W', 'w'):
            lon = -lon
        if lat == 0 and lon == 0:
            return None
        return lat, lon
    except Exception:
        return None


def grid_key(lat, lon):
    """坐标按 ~100m 网格取整作缓存 key（docs §13.2）。"""
    return f'{lat:.3f},{lon:.3f}'


def reverse_geocode(lat, lon, timeout=None):
    """nominatim 逆地理编码，返回中文地名 str 或 None（失败不阻塞总结）。"""
    timeout = timeout or GEO_TIMEOUT
    url = (f'https://nominatim.openstreetmap.org/reverse?format=jsonv2'
           f'&lat={lat:.6f}&lon={lon:.6f}&zoom={GEO_ZOOM}&accept-language=zh')
    req = urllib.request.Request(url, headers={'User-Agent': GEO_USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode())
    except (urllib.error.URLError, OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    addr = data.get('address') or {}
    for k in ('city', 'town', 'village', 'suburb', 'district', 'county',
              'road', 'neighbourhood', 'state'):
        v = addr.get(k)
        if v:
            return v
    return data.get('name') or None

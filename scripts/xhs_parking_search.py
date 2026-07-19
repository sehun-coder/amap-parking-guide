"""
amap-parking-guide：小红书停车经验抓取 +（可选）通义/双源融合。

规范见：
- references/xhs-parking-extract.md
- references/tongyi-parking-extract.md
- references/parking-fuse.md

小红书推导链路：
1) 搜索词「{地点}停车攻略」→ 信任平台排序（非自然对话）
2) 复用固定调试端口 Chrome（新标签，尽量不重新登录）
3) 多滚几次扩大卡片池，保留平台搜索顺序
4) 平台结果绝对前 5 篇 = 必读（不因标题跳过，直接点开）
5) 前 5 之外再选 5 篇：点开前检查标题（须含停车意图，并排除明显跑题）
6) 打开正文，DOM 抓取全文 content
7) LLM 理解每篇 content → 结构化停车方案 + 偏好标签（正则仅作兜底）
8) LLM 整合全部笔记 → 最终停车场推荐（场景分流，供偏好筛选）
9) 可选：--fuse-* 与通义普通问答结果做 LLM 融合（裁决不写死）
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from DrissionPage import Chromium, ChromiumOptions
from DrissionPage.errors import BrowserConnectError, PageDisconnectedError

# ---------- 可调参数 ----------
MUST_READ_N = 5  # 平台搜索结果绝对前 N 篇必读
EXTRA_N = 5  # 前 N 之外再选
TOP_N = MUST_READ_N + EXTRA_N  # 10
SCROLL_ROUNDS = 6
BROWSER_PORT = 9333
USER_DATA = Path.home() / ".cache" / "xhs-parking-chrome"
STATE_FILE = USER_DATA / "session_state.json"
USE_LLM = True
LLM_MODEL = os.getenv("XHS_PARKING_LLM_MODEL", "qwen-plus")
LLM_BASE_URL = os.getenv(
    "DASHSCOPE_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1"
)

DRY_GOODS_WORDS = ["避坑", "攻略", "最全", "保姆", "省钱", "免费", "不要停", "秘籍", "实测", "亲测"]
# 标题停车意图（加选点开前检查；尽量覆盖「停哪里/停车场/停车时段」等）
PARKING_TITLE_WORDS = [
    "停车",
    "车位",
    "停车场",
    "停车库",
    "停车费",
    "停车位",
    "停车时段",
    "停车点",
    "泊车",
    "路边停",
    "哪里停",
    "停哪里",
    "停哪",
    "好停",
    "难停",
    "方便停",
    "免费停车",
    "免费停车场",
    "附近停车",
    "附近停车场",
    "停车攻略",
    "避坑点位",
]
# 补充正则：含「停」且像停车语义
PARKING_TITLE_REGEX = re.compile(
    r"(停车|车位|停车场|停车库|泊车|停哪里|哪里停|停哪|好停|难停|免费停|路边停|地下停|机械停)"
)
# 标题里这些很像看病帖；若同时没有停车词，直接丢
MEDICAL_NOISE_WORDS = [
    "挂号",
    "就诊",
    "门诊",
    "住院",
    "手术",
    "拔牙",
    "皮肤科",
    "儿保",
    "产检",
    "心超",
    "排畸",
    "糖耐",
    "心理科",
    "看病",
    "医生",
    "开药",
]


def say(msg: str) -> None:
    print(msg, flush=True)


def activate_chrome() -> None:
    try:
        subprocess.run(
            ["osascript", "-e", 'tell application "Google Chrome" to activate'],
            check=False,
            capture_output=True,
        )
    except Exception:
        pass


def place_aliases(place: str) -> list[str]:
    """地点别名：完整名优先，其次去掉「医院/大学」等后缀的核心名（至少2字）。"""
    aliases = [place]
    for suffix in ("医院", "大学", "学院", "中心", "大厦", "广场"):
        if place.endswith(suffix) and len(place) > len(suffix) + 1:
            core = place[: -len(suffix)]
            if len(core) >= 2:
                aliases.append(core)
    # 去重保序
    seen = set()
    out = []
    for a in aliases:
        if a not in seen:
            seen.add(a)
            out.append(a)
    return out


def title_has_place(title: str, place: str) -> bool:
    return any(a in title for a in place_aliases(place))


def parse_likes(likes_str: str) -> float:
    s = (likes_str or "").strip().replace(",", "")
    if not s:
        return 0.0
    try:
        if "万" in s:
            return float(s.replace("万", "")) * 10000
        up = s.upper()
        if "W" in up:
            return float(up.replace("W", "")) * 10000
        if "K" in up:
            return float(up.replace("K", "")) * 1000
        if s.isdigit():
            return float(s)
    except ValueError:
        return 0.0
    return 0.0


def extract_note_href(item) -> str:
    try:
        a = (
            item.ele("css:a.cover", timeout=0.5)
            or item.ele("css:a[href*='/search_result/']", timeout=0.5)
            or item.ele("css:a[href*='/explore/']", timeout=0.5)
            or item.ele("tag:a", timeout=0.5)
        )
        if not a:
            return ""
        href = (a.attr("href") or "").strip()
        if not href:
            return ""
        if href.startswith("//"):
            href = "https:" + href
        elif href.startswith("/"):
            href = "https://www.xiaohongshu.com" + href
        return href
    except Exception:
        return ""


def save_state(extra: dict | None = None) -> None:
    USER_DATA.mkdir(parents=True, exist_ok=True)
    data = {"port": BROWSER_PORT, "user_data": str(USER_DATA), "updated_at": time.time()}
    if extra:
        data.update(extra)
    STATE_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def port_is_open(port: int) -> bool:
    try:
        import socket

        with socket.create_connection(("127.0.0.1", port), timeout=0.4):
            return True
    except OSError:
        return False


def open_browser_tab(search_url: str, allow_restart: bool = True):
    """
    固定端口 + 固定用户目录：
    - 若 9333 已在监听 → 用地址直连复用，只 new_tab（保留登录态）
    - 否则冷启动一次（登录态写入 USER_DATA）
    """
    USER_DATA.mkdir(parents=True, exist_ok=True)
    reused = port_is_open(BROWSER_PORT)
    co = ChromiumOptions()
    co.headless(False)

    if reused:
        # 复用时不要再带 user-data-dir 去“启动”，只连已有调试端口
        say(f"🔁 检测到已有 Chrome（127.0.0.1:{BROWSER_PORT}），复用会话并打开新标签…")
        co.set_address(f"127.0.0.1:{BROWSER_PORT}")
    else:
        say(f"🆕 启动专用 Chrome（端口 {BROWSER_PORT}，用户目录可保留登录态）…")
        say(f"🧩 用户目录：{USER_DATA}")
        co.set_local_port(BROWSER_PORT)
        co.set_user_data_path(str(USER_DATA))
        co.set_argument("--disable-blink-features=AutomationControlled")
        co.set_argument("--start-maximized")
        co.set_argument("--no-first-run")
        co.set_argument("--no-default-browser-check")
        co.set_argument("--remote-allow-origins=*")

    try:
        browser = Chromium(co)
    except BrowserConnectError as e:
        say(f"❌ 无法连接/启动浏览器：{e}")
        if reused and allow_restart:
            say("🛠 尝试清理僵死调试端口并冷启动…")
            subprocess.run(
                ["pkill", "-f", f"remote-debugging-port={BROWSER_PORT}"], check=False
            )
            time.sleep(1.5)
            return open_browser_tab(search_url, allow_restart=False)
        raise

    tab = browser.new_tab(search_url)
    save_state({"reused": reused, "last_url": search_url})
    return browser, tab, reused


def wait_for_user_login(page, timeout_sec=300, poll_sec=3) -> bool:
    say("\n" + "=" * 60)
    say("⏸  若未登录：请在该浏览器窗口扫码（同一用户目录下次一般不用重登）")
    say("👉 登录成功并看到搜索结果笔记后，脚本会自动继续")
    say(f"👉 最长等待 {timeout_sec} 秒")
    say("=" * 60 + "\n")
    activate_chrome()

    deadline = time.time() + timeout_sec
    last_tip = 0
    while time.time() < deadline:
        try:
            items = page.eles("css:.note-item", timeout=1) or []
            if len(items) < 3:
                items = page.eles("css:section.note-item", timeout=1) or []
            if len(items) >= 3:
                say(f"✅ 已检测到笔记列表（{len(items)} 条），继续…\n")
                return True
            html = page.html or ""
            blocked = any(
                k in html
                for k in ["扫码登录", "手机号登录", "验证码", "安全验证", "请完成验证"]
            )
            title = ""
            try:
                title = page.title or ""
            except Exception:
                pass
        except PageDisconnectedError:
            say("❌ 浏览器连接断开。")
            return False
        except Exception as e:
            say(f"⏳ 检测异常：{e}")
            blocked = False
            title = ""

        now = time.time()
        if now - last_tip >= 15:
            remain = int(deadline - now)
            state = "登录/验证界面" if blocked else "等待笔记列表"
            say(f"⏳ {state}｜标题「{title[:40]}」｜剩余约 {remain}s")
            activate_chrome()
            last_tip = now
        time.sleep(poll_sec)

    say("❌ 等待登录超时。")
    return False


def close_note_detail(page) -> None:
    try:
        page.actions.key_down("Escape").key_up("Escape")
        time.sleep(0.6)
    except Exception:
        pass


def read_detail_text(page, timeout_sec=8) -> str:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        desc = (
            page.ele("css:#detail-desc", timeout=1)
            or page.ele("css:.desc", timeout=0.5)
            or page.ele("css:[id*='detail'] .note-text", timeout=0.5)
            or page.ele("css:.note-content", timeout=0.5)
        )
        if desc and (desc.text or "").strip():
            return desc.text.strip()
        time.sleep(0.4)
    return ""


# 标题里点名其他医院/地标 → 直接排除（避免九院/红房子等）
OTHER_PLACE_BLOCKLIST = [
    "九院",
    "十院",
    "瑞金",
    "华山",
    "仁济",
    "红房子",
    "儿科医院",
    "儿童医院",
    "安福路",
    "中山医院",
    "六院",
    "市一",
    "市六",
    "第六人民",
    "浙二",
    "长海",
    "长征",
    "一妇婴",
    "肿瘤医院",
]


def parking_intent_in_title(title: str) -> tuple[bool, list[str]]:
    """标题是否表达停车意图。"""
    hit = [w for w in PARKING_TITLE_WORDS if w in title]
    if not hit and PARKING_TITLE_REGEX.search(title):
        hit = [PARKING_TITLE_REGEX.search(title).group(0)]
    return bool(hit), hit


def is_parking_title(title: str, place: str = "") -> tuple[bool, str]:
    """
    加选点开前硬门槛（只看标题）：
    1) 必须有停车意图（停哪里/停车场/停车时段…）
    2) 优先：标题含目标地点（如「新华医院控江路附近停车场」）
    3) 其次：泛医院停车合集，正文再验地点
    """
    if not title:
        return False, "空标题"
    if any(bad in title for bad in ("提车", "车友会", "试驾", "买车")):
        return False, "疑似买车/提车广告"

    ok_intent, hit = parking_intent_in_title(title)
    if not ok_intent:
        med = [w for w in MEDICAL_NOISE_WORDS if w in title]
        if med:
            return False, f"标题像看病帖{med}且无停车词"
        return False, "标题无停车意图词"

    if place and title_has_place(title, place):
        return True, f"停车词{hit}+含地点"

    if place:
        blocked = [b for b in OTHER_PLACE_BLOCKLIST if b in title and b not in place]
        if blocked:
            return False, f"标题指向其他地点{blocked}"
        generic_hospital = ("部分医院", "几家医院", "热门医院", "市区医院", "医院停车", "医院周边")
        other_hospital = []
        for h in re.findall(r"([\u4e00-\u9fff]{1,8}医院)", title):
            if place in h:
                continue
            if any(g in h or h in g for g in generic_hospital):
                continue
            if h in ("的医院", "家医院", "了医院"):
                continue
            other_hospital.append(h)
        if other_hospital:
            return False, f"标题含其他医院{other_hospital}"
        if "医院" in title and any(k in title for k in ("汇总", "合集", "分享", "指南")):
            return True, f"停车词{hit}+医院合集(正文验地点)"
        return False, f"有停车词但标题未含「{place}」"

    return True, f"标题停车词{hit}"


def score_extra_candidate(title: str, likes: float, place: str, platform_rank: int) -> tuple[float, list[str]]:
    """仅用于「必读之外」的加选排序；不再用高额地名分把看病帖顶上来。"""
    reasons = []
    score = likes
    reasons.append(f"点赞={likes:g}")
    # 越靠前的平台结果略加权（仍排在必读之后）
    score += max(0, 80 - platform_rank) * 2
    reasons.append(f"平台序#{platform_rank}位置加权")

    if place in title:
        score += 400
        reasons.append("标题含完整地点 +400")
    elif title_has_place(title, place):
        score += 150
        reasons.append("标题含地点别名 +150")

    hit_parking = [w for w in PARKING_TITLE_WORDS if w in title]
    score += 200 * len(hit_parking)
    reasons.append(f"停车词×{len(hit_parking)} +{200 * len(hit_parking)}")

    hit_dry = [w for w in DRY_GOODS_WORDS if w in title]
    if hit_dry:
        score += 120 * len(hit_dry)
        reasons.append(f"干货词{hit_dry} +{120 * len(hit_dry)}")

    return score, reasons


def structured_extract(content: str, place: str) -> dict:
    """从正文结构化抽取：地点/价格/时段。"""
    prices = re.findall(
        r"(\d+\s*元\s*/\s*(?:小时|时|h|H|次)|首小时免费|前\d+小时免费|\d+\s*元封顶|免费停(?:车)?|免费)",
        content,
    )
    prices = [re.sub(r"\s+", "", p) for p in prices]

    places = []
    for pat in (
        r"导航[:：]?\s*([^\s，。；;\n]{4,40})",
        r"地址[:：]?\s*([^\s，。；;\n]{4,40})",
        r"([\u4e00-\u9fffA-Za-z0-9]{2,20}(?:路|街|弄)\d{1,5}号?(?:弄)?)",
        r"([\u4e00-\u9fff]{2,16}(?:停车场|停车库|广场|大厦|商场|中心|小区|医院))",
    ):
        places.extend(re.findall(pat, content))

    # 去噪
    bad = {"停车场", "停车库", "医院", place}
    cleaned_places = []
    seen = set()
    for p in places:
        p = p.strip("：:，,。；; ")
        if len(p) < 4 or p in bad or p in seen:
            continue
        seen.add(p)
        cleaned_places.append(p)

    times = re.findall(
        r"(\d{1,2}\s*[点:：时]\s*\d{0,2}\s*(?:以前|以后|前后|起|后|前)?(?:[^，。\n]{0,12}(?:停|贴单|禁停|开放|关门))?|"
        r"(?:工作日|周末|节假日|白天|晚上|早高峰|晚高峰)[^，。\n]{0,16}|"
        r"\d{1,2}:\d{2}\s*[-~～到至]\s*\d{1,2}:\d{2})",
        content,
    )
    times = [re.sub(r"\s+", "", t) for t in times if t and len(t) >= 2]

    tips = []
    for kw in ("机械车位", "不要停", "别停", "超高", "限高", "充电", "步行", "过马路", "排队"):
        if kw in content:
            tips.append(kw)

    return {
        "prices": list(dict.fromkeys(prices))[:12],
        "places": cleaned_places[:12],
        "times": list(dict.fromkeys(times))[:12],
        "tips": tips,
    }


def load_dashscope_api_key() -> str:
    key = (os.environ.get("DASHSCOPE_API_KEY") or os.environ.get("BAILIAN_API_KEY") or "").strip()
    if key:
        return key
    cfg = Path.home() / ".bailian" / "config.json"
    if cfg.exists():
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
            return (data.get("api_key") or "").strip()
        except Exception:
            return ""
    return ""


def _extract_json_object(text: str) -> dict | None:
    if not text:
        return None
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        m = re.search(r"\{[\s\S]*\}", text)
        if not m:
            return None
        try:
            obj = json.loads(m.group(0))
            return obj if isinstance(obj, dict) else None
        except json.JSONDecodeError:
            return None


def llm_understand_note(
    title: str,
    content: str,
    place: str,
    model: str = LLM_MODEL,
) -> dict | None:
    """
    用 LLM 读全文，产出结构化停车信息 + 偏好标签（供后续筛选）。
    失败返回 None，由调用方回退正则结果。
    """
    api_key = load_dashscope_api_key()
    if not api_key:
        say("⚠ 未找到 DashScope/百炼 API Key（环境变量或 ~/.bailian/config.json）")
        return None

    body_text = (content or "").strip()
    if len(body_text) < 8:
        body_text = f"（正文过短或为图文）标题：{title}"

    system = (
        "你是停车攻略信息抽取助手。只根据给定笔记正文作答，不要编造。"
        "输出必须是单个 JSON 对象，不要 Markdown，不要解释。"
        "Reply in 简体中文 for all string values."
    )
    user = {
        "task": f"理解并抽取与「{place}」相关的停车攻略信息",
        "target_place": place,
        "note_title": title,
        "note_content": body_text[:6000],
        "output_schema": {
            "summary": "2-4句中文摘要，保留对停车决策有用的信息",
            "parking_options": [
                {
                    "name": "停车场/路段名",
                    "price": "价格描述，未知则空串",
                    "time_tips": "时段/高峰/限停，未知则空串",
                    "walk_or_access": "步行/出入口/去哪个科室更近",
                    "pros": ["优点"],
                    "cons": ["缺点"],
                }
            ],
            "prices": ["价格短句列表"],
            "places": ["地点短句列表"],
            "times": ["时段短句列表"],
            "tips": ["避坑/实用提示"],
            "preference_tags": [
                "可选标签示例：儿科友好/成人门诊友好/急诊/便宜/免费或低价/需预约/机械车位多/"
                "平面车位/早到/周边商场/路边临停/步行近/适合大车/不推荐院内"
            ],
            "audience": ["适用人群，如带小孩/成人门诊/急诊/久停"],
            "relevance_to_place": "0-10整数，与目标地点停车相关度",
            "is_target_campus": "是否明确指目标地点本院区（true/false）",
            "useful_for_preference_filter": "true/false，信息是否足以做偏好筛选",
        },
    }
    payload = {
        "model": model,
        "temperature": 0.2,
        "messages": [
            {"role": "system", "content": system},
            {
                "role": "user",
                "content": json.dumps(user, ensure_ascii=False),
            },
        ],
    }
    req = urllib.request.Request(
        f"{LLM_BASE_URL.rstrip('/')}/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        text = raw["choices"][0]["message"]["content"]
        parsed = _extract_json_object(text)
        if not parsed:
            say("⚠ LLM 返回无法解析为 JSON")
            return None
        # 规范化关键字段
        parsed.setdefault("summary", "")
        parsed.setdefault("parking_options", [])
        parsed.setdefault("prices", [])
        parsed.setdefault("places", [])
        parsed.setdefault("times", [])
        parsed.setdefault("tips", [])
        parsed.setdefault("preference_tags", [])
        parsed.setdefault("audience", [])
        try:
            parsed["relevance_to_place"] = int(parsed.get("relevance_to_place", 0))
        except (TypeError, ValueError):
            parsed["relevance_to_place"] = 0
        return parsed
    except urllib.error.HTTPError as e:
        err = e.read().decode("utf-8", errors="ignore")[:300]
        say(f"⚠ LLM HTTP错误 {e.code}: {err}")
        return None
    except Exception as e:
        say(f"⚠ LLM 调用失败：{e}")
        return None


def merge_structured(regex_st: dict, llm_st: dict | None) -> dict:
    """LLM 优先；缺字段时用正则补。"""
    if not llm_st:
        return {
            **regex_st,
            "summary": "",
            "parking_options": [],
            "preference_tags": [],
            "audience": [],
            "relevance_to_place": 0,
            "is_target_campus": None,
            "useful_for_preference_filter": False,
            "source": "regex",
        }
    out = {
        "summary": llm_st.get("summary") or "",
        "parking_options": llm_st.get("parking_options") or [],
        "prices": llm_st.get("prices") or regex_st.get("prices") or [],
        "places": llm_st.get("places") or regex_st.get("places") or [],
        "times": llm_st.get("times") or regex_st.get("times") or [],
        "tips": llm_st.get("tips") or regex_st.get("tips") or [],
        "preference_tags": llm_st.get("preference_tags") or [],
        "audience": llm_st.get("audience") or [],
        "relevance_to_place": llm_st.get("relevance_to_place", 0),
        "is_target_campus": llm_st.get("is_target_campus"),
        "useful_for_preference_filter": llm_st.get("useful_for_preference_filter", True),
        "source": "llm+regex_fallback",
    }
    return out


def enrich_note_with_llm(title: str, content: str, place: str, regex_st: dict) -> dict:
    if not USE_LLM:
        return merge_structured(regex_st, None)
    say("   🤖 LLM 理解正文中…")
    llm_st = llm_understand_note(title, content, place)
    merged = merge_structured(regex_st, llm_st)
    if llm_st:
        say(
            f"   🧠 LLM摘要：{(merged.get('summary') or '')[:120]}"
            f"{'…' if len(merged.get('summary') or '') > 120 else ''}"
        )
        tags = merged.get("preference_tags") or []
        if tags:
            say(f"   🏷 偏好标签：{', '.join(map(str, tags[:10]))}")
    else:
        say("   ↩ 回退正则结构化")
    return merged


def _dashscope_chat_json(system: str, user_obj: dict, model: str = LLM_MODEL) -> dict | None:
    api_key = load_dashscope_api_key()
    if not api_key:
        say("⚠ 未找到 DashScope/百炼 API Key")
        return None
    payload = {
        "model": model,
        "temperature": 0.2,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": json.dumps(user_obj, ensure_ascii=False)},
        ],
    }
    req = urllib.request.Request(
        f"{LLM_BASE_URL.rstrip('/')}/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        text = raw["choices"][0]["message"]["content"]
        return _extract_json_object(text)
    except Exception as e:
        say(f"⚠ LLM 整合调用失败：{e}")
        return None


def llm_aggregate_recommendations(notes: list[dict], place: str) -> dict | None:
    """
    把多篇笔记的 LLM 结构化结果整合成最终停车场推荐。
    """
    if not USE_LLM:
        say("⚠ 已关闭 LLM，跳过最终推荐整合")
        return None

    packed = []
    for n in notes:
        st = n.get("structured") or {}
        packed.append(
            {
                "title": n.get("title"),
                "slot": n.get("slot"),
                "platform_rank": n.get("platform_rank"),
                "url": n.get("url"),
                "summary": st.get("summary"),
                "parking_options": st.get("parking_options"),
                "prices": st.get("prices"),
                "places": st.get("places"),
                "times": st.get("times"),
                "tips": st.get("tips"),
                "preference_tags": st.get("preference_tags"),
                "audience": st.get("audience"),
                "relevance_to_place": st.get("relevance_to_place"),
                "is_target_campus": st.get("is_target_campus"),
            }
        )

    say(f"\n🧩 LLM 整合最终停车场推荐（基于 {len(packed)} 篇结构化笔记）…")
    system = (
        "你是停车决策助手。根据多篇笔记的结构化结果，整合出一份可执行的停车场推荐。"
        "只依据输入，不要编造。输出必须是单个 JSON 对象。字符串用简体中文。"
    )
    user = {
        "target_place": place,
        "task": "整合最终停车场推荐：区分院区；按场景分流；给出可偏好筛选的标签",
        "notes_structured": packed,
        "output_schema": {
            "method": "LLM结构化 → LLM整合",
            "overall_summary": "总述",
            "campus_note": "院区说明（如主院/分院）",
            "ranked_recommendations": [
                {
                    "rank": 1,
                    "name": "停车场名",
                    "best_for": ["儿科/成人门诊/急诊/久停等"],
                    "price": "价格",
                    "access": "出入口/怎么去",
                    "pros": ["优点"],
                    "cons": ["缺点"],
                    "preference_tags": ["标签"],
                    "source_notes": ["引用笔记标题"],
                }
            ],
            "scenario_playbooks": {
                "儿科": "怎么停",
                "成人门诊或急诊": "怎么停",
                "久停": "怎么停",
                "赶时间": "怎么停",
            },
            "price_conclusion": ["价格结论"],
            "time_tips": ["时段提示"],
            "preference_filter_ready_tags": ["可供后续偏好筛选的标签汇总"],
        },
    }
    rec = _dashscope_chat_json(system, user)
    if not rec:
        return None
    rec.setdefault("method", "LLM结构化 → LLM整合")
    rec.setdefault("target_place", place)
    rec.setdefault("note_count", len(packed))
    return rec


def print_final_recommendation(rec: dict) -> None:
    say("\n" + "=" * 24 + " 最终停车场推荐（LLM整合） " + "=" * 24)
    if rec.get("overall_summary"):
        say(f"\n📋 总述：{rec['overall_summary']}")
    if rec.get("campus_note"):
        say(f"🏥 院区：{rec['campus_note']}")

    ranked = rec.get("ranked_recommendations") or []
    if ranked:
        say("\n🏆 推荐榜：")
        for item in ranked:
            if not isinstance(item, dict):
                say(f"   - {item}")
                continue
            say(
                f"   #{item.get('rank', '?')} {item.get('name', '')}｜"
                f"适合：{', '.join(map(str, item.get('best_for') or []))}｜"
                f"价格：{item.get('price', '')}"
            )
            if item.get("access"):
                say(f"      路线：{item['access']}")
            if item.get("pros"):
                say(f"      利：{', '.join(map(str, item['pros']))}")
            if item.get("cons"):
                say(f"      弊：{', '.join(map(str, item['cons']))}")
            if item.get("preference_tags"):
                say(f"      标签：{', '.join(map(str, item['preference_tags']))}")

    playbooks = rec.get("scenario_playbooks") or {}
    if playbooks:
        say("\n📖 场景剧本：")
        for k, v in playbooks.items():
            say(f"   · {k}：{v}")

    if rec.get("price_conclusion"):
        say("\n💰 价格结论：")
        for x in rec["price_conclusion"]:
            say(f"   - {x}")
    if rec.get("time_tips"):
        say("\n⏰ 时段提示：")
        for x in rec["time_tips"]:
            say(f"   - {x}")
    tags = rec.get("preference_filter_ready_tags") or []
    if tags:
        say(f"\n🏷 偏好筛选标签池：{', '.join(map(str, tags))}")
    say("")


def query_tongyi_web_intent(
    intent: str,
    place: str = "",
    model: str = LLM_MODEL,
) -> dict | None:
    """
    第二信息源：把解析后的用户意图丢给通义千问（DashScope）并开启联网搜索。
    等价于在通义对话页输入意图、让模型采集网页后再给停车推荐。

    例：intent = "老人、门诊、新华医院，停车"
    """
    api_key = load_dashscope_api_key()
    if not api_key:
        say("⚠ 未找到 API Key，无法调用通义联网")
        return None

    place = place or ""
    say(f"\n🌐 通义联网查询意图：【{intent}】")
    system = (
        "你是停车决策助手，已开启联网搜索。请基于公开网页/平台信息作答，"
        "不要编造无法核对的细节；不确定要写明。只输出一个 JSON 对象。简体中文。"
    )
    user_prompt = f"""用户出行停车意图：{intent}
目标地点提示：{place or '从意图中识别'}

请联网检索近期公开信息，给出停车推荐。
要求：
1) 优先匹配意图中的人群/场景（如老人、门诊）与地点
2) 给出可选停车场：价格、出入口、步行/无障碍、是否预约
3) 每条尽量带来源依据（官网/政务/地图/经验帖类型 + 大致时间）
4) 若存在主院/分院，请区分
5) 与小红书经验可能冲突时，单独列出 contradictions

输出 JSON 字段：
- method
- intent
- overall_summary
- ranked_recommendations: [{{name,best_for,price,access,pros,cons,sources}}]
- scenario_playbook: 针对该意图的一段可执行建议
- caveats
- preference_tags
- contradictions_with_ugc: 与常见UGC经验可能不一致之处
"""
    payload = {
        "model": model,
        "temperature": 0.3,
        "enable_search": True,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user_prompt},
        ],
    }
    req = urllib.request.Request(
        f"{LLM_BASE_URL.rstrip('/')}/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        text = raw["choices"][0]["message"]["content"]
        parsed = _extract_json_object(text)
        if not parsed:
            say("⚠ 通义联网返回无法解析为 JSON，保留原文")
            return {
                "method": "tongyi_web_search",
                "intent": intent,
                "raw_text": text,
            }
        parsed["method"] = "tongyi_web_search"
        parsed["intent"] = intent
        parsed["model"] = model
        parsed["enable_search"] = True
        return parsed
    except Exception as e:
        say(f"⚠ 通义联网调用失败：{e}")
        return None


def _as_str_list(val) -> list[str]:
    if val is None:
        return []
    if isinstance(val, list):
        return [str(x) for x in val if str(x).strip()]
    if isinstance(val, str):
        s = val.strip()
        return [s] if s else []
    return [str(val)]


def print_tongyi_web_recommendation(rec: dict) -> None:
    say("\n" + "=" * 24 + " 通义联网推荐（意图驱动） " + "=" * 24)
    say(f"意图：{rec.get('intent', '')}")
    if rec.get("overall_summary"):
        say(f"\n📋 总述：{rec['overall_summary']}")
    ranked = rec.get("ranked_recommendations") or []
    if ranked:
        say("\n🏆 推荐榜：")
        for i, item in enumerate(ranked, 1):
            if not isinstance(item, dict):
                say(f"   #{i} {item}")
                continue
            best = ", ".join(_as_str_list(item.get("best_for")))
            say(
                f"   #{item.get('rank', i)} {item.get('name', '')}｜"
                f"适合：{best}｜价格：{item.get('price', '')}"
            )
            if item.get("access"):
                say(f"      路线：{item['access']}")
            pros = _as_str_list(item.get("pros"))
            cons = _as_str_list(item.get("cons"))
            sources = _as_str_list(item.get("sources"))
            if pros:
                say(f"      利：{'；'.join(pros)}")
            if cons:
                say(f"      弊：{'；'.join(cons)}")
            if sources:
                say(f"      来源：{'；'.join(sources)}")
    playbook = rec.get("scenario_playbook") or rec.get("scenario_for_elderly_outpatient")
    if playbook:
        say(f"\n📖 场景建议：{playbook}")
    caveats = _as_str_list(rec.get("caveats"))
    if caveats:
        say("\n⚠ 注意：")
        for x in caveats:
            say(f"   - {x}")
    contra = _as_str_list(rec.get("contradictions_with_ugc"))
    if contra:
        say("\n≠ 与UGC可能不一致：")
        for x in contra:
            say(f"   - {x}")
    tags = _as_str_list(rec.get("preference_tags"))
    if tags:
        say(f"\n🏷 标签：{', '.join(tags)}")
    if rec.get("raw_text") and not ranked:
        say(f"\n原文：\n{rec['raw_text'][:1200]}")
    say("")


def run_tongyi_web_intent(intent: str, place: str = "") -> Path | None:
    """查询并落盘通义联网推荐。"""
    rec = query_tongyi_web_intent(intent, place=place)
    if not rec:
        return None
    print_tongyi_web_recommendation(rec)
    out_dir = Path(__file__).resolve().parent.parent / "output" / "xhs_parking"
    out_dir.mkdir(parents=True, exist_ok=True)
    slug = place or "intent"
    # 文件名去掉不适合路径的字符
    safe_intent = re.sub(r"[\\/:*?\"<>|\s]+", "_", intent)[:40]
    out_path = out_dir / f"{slug}_tongyi_web_{safe_intent}.json"
    out_path.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    say(f"💾 通义联网推荐：{out_path}")
    return out_path


FUSE_SYSTEM_PROMPT = """你是停车决策融合助手。你会收到两路独立信息：
1) 小红书笔记聚合结果（偏现场 UGC）
2) 通义普通问答结果（偏联网检索）

你的任务是：结合用户意图，让两路信息互相补充、交叉验证，
并按评估维度为每个相关停车场填表（接驳步行、停车费用、便利与难度、车位与营业、场景提示）。
不要另起一份与维度无关的攻略附录。

原则：
- 不要预设「某一侧永远更可信」；对每个结论自行判断采信、并存或存疑。
- 只依据输入作答，不要编造输入中没有的停车场、价格、入口或政策。
- 若两侧冲突，说明冲突点、维度、你的取舍及理由；拿不准写「待现场核实」。
- 若某一侧有另一侧没有的有用细节，应补充进对应维度并标注来源。
- 始终围绕用户意图（人群/场景/地点/院区）组织建议。
- 只输出一个 JSON 对象，简体中文。"""


def fuse_xhs_and_tongyi(
    xhs_rec: dict,
    tongyi_rec: dict,
    intent: str,
    place: str = "",
) -> dict | None:
    """用 LLM 融合小红书与通义，并按 Step3 评估维度填表；裁决由模型自行判断。"""
    if not USE_LLM:
        say("⚠ 已关闭 LLM，跳过双源融合")
        return None

    say(f"\n🔀 融合小红书 + 通义 → 按评估维度填表（意图：{intent}）…")
    user = {
        "user_intent": intent,
        "target_place": place or "",
        "xhs_final_rec": xhs_rec,
        "tongyi_answer": tongyi_rec,
        "task": (
            "融合两路信息并按维度填 lot_assessments："
            "access_walk / fee / convenience_difficulty / capacity_hours / tips&warns。"
            "不要写死某一侧优先，由你逐条判断。"
        ),
        "output_schema": {
            "overall_summary": "面向该意图的总述（可执行）",
            "intent_playbook": "按用户意图给出的一段首选行动方案",
            "lot_assessments": [
                {
                    "name": "停车场名",
                    "rank_hint": 1,
                    "best_for": ["适用场景"],
                    "access_walk": {
                        "summary": "接驳结论",
                        "walk_note": "步行/入口/过马路/电梯等",
                        "amap_walk": "若有则填，否则空",
                    },
                    "fee": {
                        "hourly_or_first": "短时/首小时",
                        "cap": "全天封顶",
                        "discounts": "减免",
                        "cost_note": "冲突或备注",
                    },
                    "convenience_difficulty": {
                        "charging": "充电",
                        "elevator_or_access": "电梯/无障碍",
                        "road_and_slot": "路况/车位难度",
                        "booking": "预约/保证金",
                    },
                    "capacity_hours": {
                        "capacity": "车位/易满",
                        "hours": "营业/24h",
                        "peak_note": "高峰",
                    },
                    "tips": ["建议"],
                    "warns": ["避坑"],
                    "evidence": {
                        "xhs": "",
                        "tongyi": "",
                        "agreement": "agree | complement | conflict | single_source",
                        "judgment": "",
                    },
                    "preference_tags": ["标签"],
                }
            ],
            "confirmed_points": ["两侧一致结论"],
            "supplements": {
                "from_xhs": ["小红书补充"],
                "from_tongyi": ["通义补充"],
            },
            "conflicts": [
                {
                    "topic": "",
                    "dimension": "fee | access_walk | convenience_difficulty | capacity_hours",
                    "xhs_claim": "",
                    "tongyi_claim": "",
                    "resolution": "",
                    "reason": "",
                }
            ],
            "caveats": ["风险"],
            "confidence": "high | medium | low",
            "confidence_reason": "",
        },
    }
    # 专用 system，不走默认整合文案
    api_key = load_dashscope_api_key()
    if not api_key:
        say("⚠ 未找到 DashScope/百炼 API Key")
        return None
    payload = {
        "model": LLM_MODEL,
        "temperature": 0.2,
        "messages": [
            {"role": "system", "content": FUSE_SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(user, ensure_ascii=False)},
        ],
    }
    req = urllib.request.Request(
        f"{LLM_BASE_URL.rstrip('/')}/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        text = raw["choices"][0]["message"]["content"]
        fused = _extract_json_object(text)
    except Exception as e:
        say(f"⚠ 融合调用失败：{e}")
        return None
    if not fused:
        say("⚠ 融合结果无法解析为 JSON")
        return None
    fused.setdefault("method", "xhs_final_rec + tongyi → LLM融合")
    fused.setdefault("user_intent", intent)
    fused.setdefault("target_place", place or "")
    return fused


def print_fused_recommendation(rec: dict) -> None:
    say("\n" + "=" * 24 + " 双源融合评估（按维度） " + "=" * 24)
    say(f"意图：{rec.get('user_intent', '')}")
    if rec.get("overall_summary"):
        say(f"\n📋 总述：{rec['overall_summary']}")
    if rec.get("intent_playbook"):
        say(f"\n🧭 行动方案：{rec['intent_playbook']}")

    lots = rec.get("lot_assessments") or []
    # 兼容旧版 ranked_recommendations
    if not lots and rec.get("ranked_recommendations"):
        lots = rec.get("ranked_recommendations") or []

    if lots:
        say("\n🏷 车场评估卡：")
        for item in lots:
            if not isinstance(item, dict):
                say(f"   - {item}")
                continue
            best = ", ".join(_as_str_list(item.get("best_for")))
            rank = item.get("rank_hint", item.get("rank", "?"))
            say(f"   #{rank} {item.get('name', '')}｜适合：{best}")

            fee = item.get("fee") if isinstance(item.get("fee"), dict) else {}
            if fee:
                say(
                    f"      费用：{fee.get('hourly_or_first', '')}｜"
                    f"封顶：{fee.get('cap', '')}｜减免：{fee.get('discounts', '')}"
                )
            elif item.get("price"):
                say(f"      费用：{item.get('price', '')}")

            aw = item.get("access_walk") if isinstance(item.get("access_walk"), dict) else {}
            if aw:
                say(f"      接驳：{aw.get('summary') or aw.get('walk_note') or ''}")
            elif item.get("access") or item.get("walk_or_access"):
                say(f"      接驳：{item.get('access') or item.get('walk_or_access')}")

            cd = (
                item.get("convenience_difficulty")
                if isinstance(item.get("convenience_difficulty"), dict)
                else {}
            )
            if cd:
                say(
                    f"      难度/便利：路况={cd.get('road_and_slot', '')}｜"
                    f"电梯={cd.get('elevator_or_access', '')}｜"
                    f"预约={cd.get('booking', '')}"
                )

            ch = item.get("capacity_hours") if isinstance(item.get("capacity_hours"), dict) else {}
            if ch:
                say(
                    f"      车位/营业：{ch.get('capacity', '')}｜"
                    f"{ch.get('hours', '')}｜{ch.get('peak_note', '')}"
                )

            tips = _as_str_list(item.get("tips"))
            warns = _as_str_list(item.get("warns"))
            if tips:
                say(f"      ✅ {'；'.join(tips)}")
            if warns:
                say(f"      ⚠️ {'；'.join(warns)}")

            ev = item.get("evidence") if isinstance(item.get("evidence"), dict) else {}
            if ev:
                say(
                    f"      证据：{ev.get('agreement', '')}｜"
                    f"{ev.get('judgment', '')}"
                )

    confirmed = _as_str_list(rec.get("confirmed_points"))
    if confirmed:
        say("\n✅ 一致结论：")
        for x in confirmed:
            say(f"   - {x}")

    supplements = rec.get("supplements") if isinstance(rec.get("supplements"), dict) else {}
    from_xhs = _as_str_list(supplements.get("from_xhs"))
    from_tongyi = _as_str_list(supplements.get("from_tongyi"))
    if from_xhs:
        say("\n➕ 小红书补充：")
        for x in from_xhs:
            say(f"   - {x}")
    if from_tongyi:
        say("\n➕ 通义补充：")
        for x in from_tongyi:
            say(f"   - {x}")

    conflicts = rec.get("conflicts") or []
    if conflicts:
        say("\n≠ 冲突处理：")
        for c in conflicts:
            if not isinstance(c, dict):
                say(f"   - {c}")
                continue
            say(
                f"   - [{c.get('topic', '')}] "
                f"采纳：{c.get('resolution', '')}｜理由：{c.get('reason', '')}"
            )

    caveats = _as_str_list(rec.get("caveats"))
    if caveats:
        say("\n⚠ 注意：")
        for x in caveats:
            say(f"   - {x}")

    conf = rec.get("confidence", "")
    if conf:
        say(f"\n📶 置信度：{conf}｜{rec.get('confidence_reason', '')}")
    say("")


def run_fuse_xhs_tongyi(
    xhs_path: str | Path,
    tongyi_path: str | Path,
    intent: str,
    place: str = "",
) -> Path | None:
    """读取两路 JSON，LLM 融合后落盘。"""
    xhs_file = Path(xhs_path).expanduser().resolve()
    tongyi_file = Path(tongyi_path).expanduser().resolve()
    if not xhs_file.exists():
        say(f"❌ 小红书结果不存在：{xhs_file}")
        return None
    if not tongyi_file.exists():
        say(f"❌ 通义结果不存在：{tongyi_file}")
        return None
    if not intent.strip():
        say("❌ 融合需要 --fuse-intent 用户意图")
        return None

    xhs_rec = json.loads(xhs_file.read_text(encoding="utf-8"))
    tongyi_rec = json.loads(tongyi_file.read_text(encoding="utf-8"))
    # 兼容小红书明细文件：若顶层是 list，提示用 final_rec
    if isinstance(xhs_rec, list):
        say("❌ --fuse-xhs 请传入聚合推荐 JSON（*_final_rec.json），不是笔记明细列表")
        return None

    fused = fuse_xhs_and_tongyi(xhs_rec, tongyi_rec, intent=intent, place=place)
    if not fused:
        return None
    fused["inputs"] = {
        "xhs_path": str(xhs_file),
        "tongyi_path": str(tongyi_file),
    }
    print_fused_recommendation(fused)

    out_dir = xhs_file.parent
    slug = place or "place"
    safe_intent = re.sub(r"[\\/:*?\"<>|\s]+", "_", intent)[:40]
    out_path = out_dir / f"{slug}_fused_{safe_intent}.json"
    out_path.write_text(json.dumps(fused, ensure_ascii=False, indent=2), encoding="utf-8")
    say(f"💾 双源融合推荐：{out_path}")
    return out_path


def save_notes_and_recommendation(
    notes: list[dict],
    place: str,
    out_dir: Path | None = None,
) -> tuple[Path, Path | None]:
    """保存笔记明细 + LLM 最终推荐。"""
    out_dir = out_dir or (
        Path(__file__).resolve().parent.parent / "output" / "xhs_parking"
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    notes_path = out_dir / f"{place}_top{TOP_N}.json"
    dump = [
        {
            "slot": r.get("slot"),
            "platform_rank": r.get("platform_rank"),
            "title": r["title"],
            "url": r.get("url"),
            "likes": r.get("likes"),
            "final_score": r.get("final_score"),
            "title_reasons": r.get("title_reasons"),
            "body_reasons": r.get("body_reasons"),
            "structured": r.get("structured"),
            "content": r.get("content"),
        }
        for r in notes
    ]
    notes_path.write_text(json.dumps(dump, ensure_ascii=False, indent=2), encoding="utf-8")
    say(f"\n💾 笔记明细：{notes_path}")

    rec_path = None
    rec = llm_aggregate_recommendations(notes, place)
    if rec:
        print_final_recommendation(rec)
        rec_path = out_dir / f"{place}_final_rec.json"
        rec_path.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
        say(f"💾 最终推荐：{rec_path}")
    return notes_path, rec_path


def score_after_body(
    title_score: float,
    content: str,
    structured: dict,
    place: str,
    title: str = "",
    skip_parking_gate: bool = False,
) -> tuple[float, list[str]]:
    reasons = []
    score = title_score
    if "停车" not in content:
        if skip_parking_gate:
            # 平台前5必读：即便正文不像停车帖也保留，供你判断
            reasons.append("正文未含「停车」（必读仍保留）")
        else:
            return -1e9, ["正文不含「停车」→ 淘汰"]
    else:
        reasons.append("正文含「停车」✓")

    # 加选且标题无地点、靠合集进来 → 正文须出现完整地点名
    if (not skip_parking_gate) and place and not title_has_place(title, place):
        if place not in content:
            return -1e9, [f"合集正文未提及「{place}」→ 淘汰"]
        reasons.append(f"合集正文提及「{place}」✓")

    if place in content:
        score += 800
        reasons.append("正文含完整地点名 +800")

    n_place = len(structured["places"])
    n_price = len(structured["prices"])
    n_time = len(structured["times"])
    if n_place:
        score += 120 * n_place
        reasons.append(f"抽出地点{n_place}个 +{120 * n_place}")
    if n_price:
        score += 100 * n_price
        reasons.append(f"抽出价格{n_price}个 +{100 * n_price}")
    if n_time:
        score += 80 * n_time
        reasons.append(f"抽出时段{n_time}个 +{80 * n_time}")
    if structured["tips"]:
        score += 40 * len(structured["tips"])
        reasons.append(f"实用提示{structured['tips']} +{40 * len(structured['tips'])}")

    # 信息密度不足降权
    if n_place + n_price + n_time == 0:
        score -= 400
        reasons.append("无结构化停车信息 -400")

    return score, reasons


def get_note_item_elements(page) -> list:
    return page.eles("css:.note-item") or page.eles("css:section.note-item") or []


def extract_card_title(item) -> str:
    """
    优先读卡片真正的标题节点，避免把作者名（如「陌上人如玉」）当成标题。
    """
    for sel in (
        "css:.footer .title span",
        "css:.footer a.title",
        "css:a.title span",
        "css:a.title",
        "css:.title span",
        "css:.title",
    ):
        try:
            el = item.ele(sel, timeout=0.2)
            if el:
                t = (el.text or "").strip()
                if t:
                    return t.split("\n")[0].strip()
        except Exception:
            pass

    # 回退：从多行文本里挑更像标题的一行（较长、非纯数字点赞）
    text = item.text or ""
    lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
    if not lines:
        return ""
    skip = {"关注", "已关注", "直播中", "大家都在搜"}
    candidates = []
    for ln in lines:
        if ln in skip or ln.isdigit():
            continue
        if re.fullmatch(r"[\d.]+[万wWkK]?", ln):
            continue
        candidates.append(ln)
    if not candidates:
        return lines[0]
    # 含停车/地点语义的优先，否则取最长
    ranked = sorted(
        candidates,
        key=lambda s: (
            1 if parking_intent_in_title(s)[0] else 0,
            1 if "医院" in s else 0,
            len(s),
        ),
        reverse=True,
    )
    return ranked[0]


def extract_card_likes(item) -> str:
    try:
        like_el = (
            item.ele("css:.like-wrapper .count", timeout=0.2)
            or item.ele("css:.like-wrapper", timeout=0.2)
        )
        if like_el and (like_el.text or "").strip():
            parts = [p.strip() for p in like_el.text.split("\n") if p.strip()]
            if parts:
                return parts[-1]
    except Exception:
        pass
    lines = [ln.strip() for ln in (item.text or "").split("\n") if ln.strip()]
    return lines[-1] if lines else "0"


def parse_search_cards(items, rank_start: int = 1) -> list[dict]:
    """按页面出现顺序解析卡片。"""
    cards = []
    seen = set()
    rank = rank_start
    for item in items:
        try:
            title = extract_card_title(item)
            if not title or title in {"大家都在搜", "用户笔记"}:
                continue
            likes_str = extract_card_likes(item)
            href = extract_note_href(item)
            key = href or title
            if key in seen:
                continue
            seen.add(key)
            cards.append(
                {
                    "platform_rank": rank,
                    "title": title,
                    "likes": likes_str,
                    "likes_num": parse_likes(likes_str),
                    "href": href,
                }
            )
            rank += 1
        except Exception:
            continue
    return cards


def capture_top_notes(page, n: int = MUST_READ_N) -> list[dict]:
    """首屏立刻抓取平台前 N，先不滚动，避免打乱推荐序。"""
    try:
        page.scroll.to_top()
    except Exception:
        pass
    time.sleep(1.2)
    items = get_note_item_elements(page)
    cards = parse_search_cards(items)
    top = cards[:n]
    say(f"📌 首屏锁定平台前{n}（未滚动）：")
    for c in top:
        say(f"   ★#{c['platform_rank']} {c['title']}")
    return top


def expand_note_pool(page, existing: list[dict]) -> list[dict]:
    """滚动加载更多，合并进候选池（保留已有前5的序与链接）。"""
    have = {c.get("href") or c["title"] for c in existing}
    merged = list(existing)
    next_rank = len(existing) + 1
    for i in range(SCROLL_ROUNDS):
        page.scroll.down(1400)
        time.sleep(1.6)
        items = get_note_item_elements(page)
        batch = parse_search_cards(items, rank_start=1)
        added = 0
        for c in batch:
            key = c.get("href") or c["title"]
            if key in have:
                continue
            have.add(key)
            c = {**c, "platform_rank": next_rank}
            merged.append(c)
            next_rank += 1
            added += 1
        say(f"   滚动 {i + 1}/{SCROLL_ROUNDS}，本轮新发现 {added}，池中共 {len(merged)} 张")
    return merged


def select_ten_notes(cards: list[dict], place: str) -> list[dict]:
    """
    选型（已搜「地点+停车攻略」的前提下）：
    1) 平台结果绝对前 5 = 必读，不因标题跳过
    2) 前 5 之外再选 5：点开前做标题检查（停车意图 / 地点相关性）
    """
    say("🧭 选型规则：")
    say(f"   ① 平台搜索前 {MUST_READ_N} 篇 → 必读（不查标题，直接打开）")
    say(f"   ② 第 {MUST_READ_N + 1} 名起 → 先查标题，再选 {EXTRA_N} 篇打开")
    say(f"   ③ 合计最多 {TOP_N} 篇\n")

    # ----- 必读：绝对前 5 -----
    must_read = []
    for c in cards:
        if c["platform_rank"] > MUST_READ_N:
            break
        # 标题只作备注，不拦截
        _ok, gate_note = is_parking_title(c["title"], place)
        must_read.append(
            {
                **c,
                "slot": "必读",
                "title_score": 0,
                "title_gate": gate_note,
                "title_reasons": [
                    f"平台搜索第{c['platform_rank']}必读（关键词已含停车攻略，信任排序）",
                    f"标题备注：{gate_note}",
                ],
                "skip_body_parking_gate": True,
            }
        )

    say(f"📌 必读 {len(must_read)} 篇（平台前{MUST_READ_N}，不因标题跳过）：")
    for c in must_read:
        say(f"   ★ 平台#{c['platform_rank']} {c['title']}")

    must_keys = {c.get("href") or c["title"] for c in must_read}

    # ----- 加选：前5之外，点开前查标题 -----
    dropped = []
    candidates = []
    for c in cards:
        if c["platform_rank"] <= MUST_READ_N:
            continue
        key = c.get("href") or c["title"]
        if key in must_keys:
            continue
        ok, reason = is_parking_title(c["title"], place)
        if not ok:
            dropped.append((c["platform_rank"], c["title"], reason))
            continue
        score, score_reasons = score_extra_candidate(
            c["title"], c["likes_num"], place, c["platform_rank"]
        )
        candidates.append(
            {
                **c,
                "slot": "加选",
                "title_gate": reason,
                "title_score": score,
                "title_reasons": [f"点开前标题关：{reason}", *score_reasons],
                "skip_body_parking_gate": False,
            }
        )

    say(f"\n🧹 加选池标题未过关（不点开）：{len(dropped)} 篇")
    for rank, title, reason in dropped[:10]:
        say(f"   ✗ 平台#{rank}《{title[:28]}》— {reason}")
    if len(dropped) > 10:
        say(f"   … 另有 {len(dropped) - 10} 篇省略")

    # 加选按平台顺序取前 EXTRA_N 个过标题关的（不再用另套打分打乱顺序）
    extras = sorted(candidates, key=lambda x: x["platform_rank"])[:EXTRA_N]
    say(f"\n📌 加选 {len(extras)} 篇（前{MUST_READ_N}之外、按平台序、标题已检查）：")
    for c in extras:
        say(f"   ＋ 平台#{c['platform_rank']} {c['title']}｜{c.get('title_gate', '')}")

    selected = must_read + extras
    say(f"📎 合计将打开：{len(selected)} 篇\n")
    return selected


def do_smart_parking_search(target_place: str, keep_browser_open: bool = True) -> None:
    keyword = f"{target_place}停车攻略"
    say(f"🌟 目标：【{keyword}】｜必读{MUST_READ_N}+加选{EXTRA_N}=Top{TOP_N}")
    say(f"🔎 地点别名：{place_aliases(target_place)}")

    kw_encoded = urllib.parse.quote(keyword)
    search_url = (
        f"https://www.xiaohongshu.com/search_result"
        f"?keyword={kw_encoded}&source=web_search_note"
    )

    browser = None
    page = None
    try:
        browser, page, reused = open_browser_tab(search_url)
        time.sleep(2)
        activate_chrome()
        try:
            say(f"✅ 当前标签标题：{page.title}")
            say(f"✅ 当前 URL：{page.url}")
            say(f"✅ 浏览器复用：{'是' if reused else '否（首次/冷启动，若未登录需扫码一次）'}")
        except Exception as e:
            say(f"⚠ 读取标签信息失败：{e}")

        if not wait_for_user_login(page, timeout_sec=300, poll_sec=3):
            return

        # 关键：先锁定首屏前5（真实平台推荐序），再滚动加选
        say("📜 先锁定平台前5，再滚动扩大加选池…")
        top5 = capture_top_notes(page, MUST_READ_N)
        if not top5:
            say("❌ 首屏未找到笔记卡片。")
            return
        say("📡 前5标题备注（必读不拦截）：")
        for c in top5:
            _ok, reason = is_parking_title(c["title"], target_place)
            say(f"   ★#{c['platform_rank']} {c['title'][:40]}｜{reason}")
        say("")

        cards = expand_note_pool(page, top5)
        say(f"📊 合并后候选池 {len(cards)} 张\n")

        selected = select_ten_notes(cards, target_place)
        if not selected:
            say("❌ 标题停车关后无笔记可打开。")
            return

        finals = []
        for idx, c in enumerate(selected, 1):
            say(f"\n🚀 ({idx}/{len(selected)}) [{c['slot']}] 打开：{c['title']}")
            try:
                if c.get("href"):
                    page.get(c["href"])
                else:
                    page.get(search_url)
                    time.sleep(2)
                    matched = None
                    for item in page.eles("css:.note-item") or []:
                        if c["title"][:10] in (item.text or ""):
                            matched = item
                            break
                    if not matched:
                        say("   ❌ 无链接且重找卡片失败，跳过")
                        continue
                    matched.click()

                time.sleep(2.2)
                content = read_detail_text(page)
                title_has_target = title_has_place(c["title"], target_place)

                # 图文扫不出正文：必读一律保留；加选仅在标题含地点时弱保留
                if not content:
                    keep_empty = bool(c.get("skip_body_parking_gate")) or title_has_target
                    if keep_empty:
                        why = (
                            "必读图文未解析→仍保留"
                            if c.get("skip_body_parking_gate")
                            else "标题含地点，正文未解析→弱通过"
                        )
                        say(f"   ⚠ 未解析到文字正文（可能是图文），{why}")
                        empty_content = "（未解析到文字正文，可能为图文笔记）"
                        regex_st = {
                            "prices": [],
                            "places": [],
                            "times": [],
                            "tips": ["图文笔记"],
                        }
                        structured = enrich_note_with_llm(
                            c["title"], empty_content, target_place, regex_st
                        )
                        finals.append(
                            {
                                **c,
                                "content": empty_content,
                                "url": page.url,
                                "structured": structured,
                                "final_score": c.get("title_score") or 500,
                                "body_reasons": [why],
                            }
                        )
                    else:
                        say("   ❌ 未读到正文，跳过")
                    close_note_detail(page)
                    if "search_result" not in (page.url or ""):
                        page.get(search_url)
                    time.sleep(1.2)
                    continue

                regex_st = structured_extract(content, target_place)
                base = c.get("title_score") or (1000 if c["slot"] == "必读" else 0)
                final_score, body_reasons = score_after_body(
                    base,
                    content,
                    regex_st,
                    target_place,
                    title=c["title"],
                    skip_parking_gate=bool(c.get("skip_body_parking_gate")),
                )
                if final_score < 0:
                    say(f"   ⏭ 淘汰：{body_reasons[0]}")
                    close_note_detail(page)
                    if "search_result" not in (page.url or ""):
                        page.get(search_url)
                    time.sleep(1.0)
                    continue

                say(f"   ✅ 正文通过｜{'; '.join(body_reasons)}")
                structured = enrich_note_with_llm(
                    c["title"], content, target_place, regex_st
                )
                say(
                    f"   📌 结构化：地点={list(structured.get('places') or [])[:5]}｜"
                    f"价格={list(structured.get('prices') or [])[:5]}｜"
                    f"时段={list(structured.get('times') or [])[:5]}"
                )
                finals.append(
                    {
                        **c,
                        "content": content,
                        "url": page.url,
                        "structured": structured,
                        "final_score": final_score,
                        "body_reasons": body_reasons,
                    }
                )
                close_note_detail(page)
                if "search_result" not in (page.url or ""):
                    page.get(search_url)
                time.sleep(1.2)
            except PageDisconnectedError:
                say("   ❌ 浏览器断开，停止。")
                break
            except Exception as e:
                say(f"   ❌ 异常跳过：{e}")
                try:
                    page.get(search_url)
                except Exception:
                    pass
                continue

        # 汇报顺序：必读在前（平台序），加选按终分
        must_finals = [r for r in finals if r.get("slot") == "必读"]
        extra_finals = sorted(
            [r for r in finals if r.get("slot") != "必读"],
            key=lambda x: x["final_score"],
            reverse=True,
        )
        report_list = must_finals + extra_finals

        say("\n" + "=" * 24 + f" 终榜（必读+加选，最多{TOP_N}） " + "=" * 24)
        if not report_list:
            say("没有通过「正文含停车」的笔记。")
            return

        for i, r in enumerate(report_list, 1):
            st = r.get("structured") or {}
            say(f"\n【#{i}·{r.get('slot', '')}】平台#{r['platform_rank']} {r['title']}")
            say(f"链接：{r.get('url', '')}")
            say(f"标题关：{'；'.join(r.get('title_reasons') or [])}")
            say(f"正文关：{'；'.join(r['body_reasons'])}")
            if st.get("summary"):
                say(f"🧠 摘要：{st['summary']}")
            tags = st.get("preference_tags") or []
            if tags:
                say(f"🏷 偏好标签：{', '.join(map(str, tags))}")
            audience = st.get("audience") or []
            if audience:
                say(f"👥 适用：{', '.join(map(str, audience))}")
            opts = st.get("parking_options") or []
            if opts:
                say("🅿️ 停车方案：")
                for opt in opts[:6]:
                    if isinstance(opt, dict):
                        say(
                            f"   - {opt.get('name', '')}｜{opt.get('price', '')}｜"
                            f"{opt.get('time_tips', '')}｜{opt.get('walk_or_access', '')}"
                        )
                    else:
                        say(f"   - {opt}")
            say(f"📍 地点：{', '.join(map(str, st.get('places') or [])) or '（未抽出）'}")
            say(f"💰 价格：{', '.join(map(str, st.get('prices') or [])) or '（未抽出）'}")
            say(f"⏰ 时段：{', '.join(map(str, st.get('times') or [])) or '（未抽出）'}")
            say(f"💡 提示：{', '.join(map(str, st.get('tips') or [])) or '（无）'}")
            say(f"📝 正文摘录：\n{r['content'][:420]}...\n")
            say("-" * 70)

        save_notes_and_recommendation(report_list, target_place)
        say("🎉 抓取结束。")
    finally:
        if keep_browser_open:
            say("🟢 浏览器保持运行（下次将复用端口/登录态，只开新标签）。不要手动杀该 Chrome 调试进程。")
        else:
            try:
                if browser:
                    browser.quit()
            except Exception:
                pass


def enrich_json_file(json_path: str, place: str, re_understand: bool = True) -> None:
    """
    对已抓取 JSON：
    - 默认补跑单帖 LLM 理解
    - 再跑 LLM 最终停车场推荐整合
    无需打开浏览器。
    """
    path = Path(json_path)
    notes = json.loads(path.read_text(encoding="utf-8"))
    if re_understand:
        say(f"🤖 对 {len(notes)} 篇已有笔记补跑 LLM 理解（地点={place}）…")
        for i, note in enumerate(notes, 1):
            title = note.get("title") or ""
            content = note.get("content") or ""
            say(f"\n({i}/{len(notes)}) {title}")
            regex_st = structured_extract(content, place)
            note["structured"] = enrich_note_with_llm(title, content, place, regex_st)
            time.sleep(0.3)
    else:
        say(f"⏭ 跳过单帖理解，直接整合已有 structured（{len(notes)} 篇）")

    out_dir = path.parent
    # 覆盖明细，并生成最终推荐
    notes_path, rec_path = save_notes_and_recommendation(notes, place, out_dir=out_dir)
    bak = path.with_name(path.stem + "_llm.json")
    bak.write_text(notes_path.read_text(encoding="utf-8"), encoding="utf-8")
    say(f"💾 备份副本：{bak}")
    if rec_path:
        say(f"✅ LLM 最终推荐已写入：{rec_path}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="小红书停车攻略抓取 + LLM 理解/整合推荐")
    parser.add_argument("--place", default="新华医院", help="目标地点")
    parser.add_argument(
        "--enrich-json",
        default="",
        help="对已有 JSON 补跑 LLM（理解+最终推荐），不打开浏览器",
    )
    parser.add_argument(
        "--aggregate-only",
        action="store_true",
        help="与 --enrich-json 联用：跳过单帖理解，只做最终推荐整合",
    )
    parser.add_argument(
        "--tongyi-intent",
        default="",
        help='第二信息源：通义联网搜索。例："老人、门诊、新华医院，停车"',
    )
    parser.add_argument(
        "--fuse-xhs",
        default="",
        help="双源融合：小红书聚合推荐 JSON 路径（*_final_rec.json）",
    )
    parser.add_argument(
        "--fuse-tongyi",
        default="",
        help="双源融合：通义普通问答结果 JSON 路径",
    )
    parser.add_argument(
        "--fuse-intent",
        default="",
        help='双源融合：用户意图。例："老人、门诊、新华医院，停车"',
    )
    parser.add_argument("--no-llm", action="store_true", help="关闭 LLM，仅正则")
    args = parser.parse_args()
    if args.no_llm:
        globals()["USE_LLM"] = False

    if args.fuse_xhs or args.fuse_tongyi or args.fuse_intent:
        if not (args.fuse_xhs and args.fuse_tongyi and args.fuse_intent):
            raise SystemExit(
                "双源融合需同时提供 --fuse-xhs、--fuse-tongyi、--fuse-intent"
            )
        run_fuse_xhs_tongyi(
            args.fuse_xhs,
            args.fuse_tongyi,
            intent=args.fuse_intent,
            place=args.place,
        )
    elif args.tongyi_intent:
        run_tongyi_web_intent(args.tongyi_intent, place=args.place)
    elif args.enrich_json:
        enrich_json_file(
            args.enrich_json,
            args.place,
            re_understand=not args.aggregate_only,
        )
    else:
        try:
            do_smart_parking_search(args.place, keep_browser_open=True)
        except BrowserConnectError:
            raise SystemExit(1)

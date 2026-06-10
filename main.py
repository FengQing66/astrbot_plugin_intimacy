"""
通用亲密度系统 —— AstrBot 插件
================================
为 AstrBot 提供多维度用户亲密度计算与持久化存储。

功能：
  1. 监听所有消息，自动追踪用户互动数据
  2. 基于四大维度（频次/深度/质量/默契）计算亲密度
  3. 5 档亲密度等级（陌生人→认识的人→熟人→密友→死党）
  4. 增益系数（Lv1-3: ×0.85 / Lv4: ×1.25 / Lv5: ×1.00）
  5. 时间衰减（3天轻衰减 / 30天中衰减 / 60天重置）
  6. 反感内容检测与扣分
  7. 通过 on_llm_request 钩子将亲密度注入 Prompt
  8. 数据持久化到 JSON 文件
  9. 支持通过 keyword_overrides 配置自定义关键词
"""

import os
import re
import json
import time
from datetime import datetime, timedelta
from typing import Any

from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.star import Context, Star
from astrbot.api import logger
from astrbot.api.provider import ProviderRequest
try:
    from astrbot.api.provider import LLMResponse
    HAS_LLM_RESPONSE = True
except ImportError:
    LLMResponse = None  # type: ignore
    HAS_LLM_RESPONSE = False
from astrbot.core.agent.message import TextPart


# ============================================================================
# 常量
# ============================================================================

# 档位定义
LEVEL_NAMES = {
    1: "陌生人",
    2: "认识的人",
    3: "熟人",
    4: "密友",
    5: "死党",
}

LEVEL_RANGES = [
    (0, 24, 1),
    (25, 54, 2),
    (55, 69, 3),
    (70, 94, 4),
    (95, 100, 5),
]

# 增益系数
GAIN_COEFFICIENTS = {1: 0.85, 2: 0.85, 3: 0.85, 4: 1.25, 5: 1.00}

# 时间衰减
DECAY_LIGHT_DAYS = 3       # 轻衰减触发天数
DECAY_MEDIUM_DAYS = 30     # 中衰减触发天数
DECAY_HEAVY_DAYS = 60      # 重衰减触发天数（重置）

# 会话超时（秒）
DEFAULT_SESSION_TIMEOUT = 7200  # 2 小时

# 深夜时段
LATE_NIGHT_START = 23
LATE_NIGHT_END = 5

# ============================================================================
# 事件检测：关键词规则 (可通过 keyword_overrides 覆盖)
# ============================================================================

# 情绪倾诉关键词
EMOTIONAL_KEYWORDS = [
    "失恋", "分手", "崩溃", "想哭", "难受", "撑不下去",
    "抑郁", "焦虑", "失眠", "好累", "压力好大", "扛不住",
    "不想活了", "绝望", "心如死灰", "心痛",
]

# 关心 Bot 的关键词
CARE_KEYWORDS = [
    "别太累", "早点睡", "注意身体", "好好休息", "别熬夜",
    "你还好吗", "辛苦了", "加油", "没事吧",
]

# 夸奖 Bot 的关键词
PRAISE_KEYWORDS = [
    "你好厉害", "太强了", "帮大忙", "牛逼", "好棒",
    "学到了", "多谢", "救命恩人", "太聪明了",
]

# 反感内容 —— 质疑 AI
AI_QUESTION_KEYWORDS = [
    "你是ai", "你是机器人", "你是人工智能", "你是假的",
    "你不是真人", "图灵测试", "你是程序",
]

# 反感内容 —— 贬低兴趣
INSULT_INTEREST_KEYWORDS = [
    "没用", "无聊", "不好玩", "太笨了",
    "什么都不会", "太垃圾了",
]

# 反感内容 —— 恶意攻击
ATTACK_KEYWORDS = [
    "sb", "煞笔", "脑残", "废物", "垃圾", "cnm", "草泥马",
    "nmsl", "恶心", "傻逼",
]

# 无意义灌水模式（连续短消息）
SPAM_PATTERN = re.compile(r"^[。，！？\.\,\!\?\s]{1,3}$|^[1-9]{1}$|^[a-zA-Z]{1}$")

# ---- Bot 回复检测模式（检测 Bot 分享私事/个人经历） ----
BOT_PERSONAL_SHARE_PATTERNS = [
    r"我以前", r"我当时", r"我.*经历",
    r"我也[有会]?",
    r"以前.*时候", r"那时候",
]

# ---- Bot 回复检测模式（检测 Bot 推荐内容） ----
BOT_RECOMMEND_PATTERNS = [
    r"推荐", r"听听看", r"去看看", r"可以试[试下]",
    r"这首歌", r"那个专辑", r"那部电影", r"那本书",
    r"推荐.*[听听看看读]",
]

# ---- 用户跟进模式（检测用户引用 Bot 上次回复） ----
FOLLOW_UP_PATTERNS = [
    r"你上次", r"你之前", r"你说的?",
    r"上次那个", r"你推荐.*[听了看]",
    r"你说.*那个", r"你之前说",
]


# ============================================================================
# 用户卡片工具函数
# ============================================================================

def make_empty_card(user_id: str, nickname: str) -> dict:
    """创建空的用户卡片。"""
    now = datetime.now().isoformat()
    today = datetime.now().strftime("%Y-%m-%d")
    return {
        "user_id": user_id,
        "nickname": nickname,
        "intimacy_score": 0,
        "current_level": 1,
        "level_history": [],
        "stats": {
            "total_messages": 0,
            "total_sessions": 0,
            "first_interaction": now,
            "last_interaction": now,
            "active_dates": [today],
        },
        "scores": {
            "frequency": 0,
            "depth": 0,
            "quality": 0,
            "rapport": 0,
        },
        "tags": {
            "likes": [],
            "dislikes": [],
            "style": "",
        },
        "events": [],
        "flags": [],
        "penalties": [],
        "decay_check": now,
        "last_interaction": now,
        # ---- 运行时字段（不入 JSON） ----
        "_session_turn_count": 0,
        "_session_late_night": False,
        "_session_tech_deep": 0,
        "_session_spam_count": 0,
        "_bot_last_reply": "",
        "_bot_last_reply_type": "",  # "personal" / "recommend" / "normal"
    }


def calc_level(score: int) -> int:
    """根据总分计算亲密度等级。"""
    for low, high, level in LEVEL_RANGES:
        if low <= score <= high:
            return level
    return 1


def get_level_name(level: int) -> str:
    """获取等级中文名称。"""
    return LEVEL_NAMES.get(level, "未知")


def clamp(value: int, min_val: int, max_val: int) -> int:
    """限制数值范围。"""
    return max(min_val, min(value, max_val))


# ============================================================================
# 主插件类
# ============================================================================

class IntimacySystem(Star):
    """通用亲密度系统插件"""

    def __init__(self, context: Context):
        super().__init__(context)
        self.data_dir = ""
        self.session_timeout = DEFAULT_SESSION_TIMEOUT
        self.debug = False
        self.users: dict[str, dict] = {}
        self._ready = False

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    def _ensure_ready(self):
        """惰性初始化：首次调用时加载配置与数据。"""
        if self._ready:
            return
        config = self.context.get_config()
        data_root = config.get("data_dir", "intimacy")
        self.data_dir = os.path.join("data", data_root)
        self.session_timeout = int(config.get("session_timeout_minutes", 120)) * 60
        self.debug = bool(config.get("debug", False))
        os.makedirs(self.data_dir, exist_ok=True)
        self._apply_keyword_overrides(config)
        self._load_data()
        self._ready = True
        logger.info(f"[亲密度] 初始化完成，已加载 {len(self.users)} 个用户")

    def _apply_keyword_overrides(self, config: dict):
        """应用用户自定义的关键词覆盖。"""
        overrides = config.get("keyword_overrides", "")
        if not overrides or not overrides.strip():
            return
        try:
            overrides_dict = json.loads(overrides)
        except json.JSONDecodeError:
            logger.warning("[亲密度] keyword_overrides JSON 解析失败，使用默认关键词")
            return

        keyword_maps = {
            "emotional": ("EMOTIONAL_KEYWORDS", globals()),
            "care": ("CARE_KEYWORDS", globals()),
            "praise": ("PRAISE_KEYWORDS", globals()),
            "ai_question": ("AI_QUESTION_KEYWORDS", globals()),
            "insult_interest": ("INSULT_INTEREST_KEYWORDS", globals()),
            "attack": ("ATTACK_KEYWORDS", globals()),
            "tech": (None, None),          # 技术关键词在 _detect_events 中内联
            "banter": (None, None),        # 互怼关键词在 _detect_events 中内联
            "beginner": (None, None),      # 新手关键词在 _detect_events 中内联
            "music": (None, None),         # 音乐关键词在 _detect_events 中内联
        }

        for category, (var_name, scope) in keyword_maps.items():
            if category in overrides_dict and var_name and scope:
                scope[var_name] = list(overrides_dict[category])
                if self.debug:
                    logger.info(f"[亲密度] 关键词 '{category}' 已覆盖: {scope[var_name]}")

        # 存储未映射的覆盖项供 _detect_events 使用
        self._keyword_overrides_dict = overrides_dict

    async def terminate(self):
        """插件卸载时保存数据。"""
        self._save_data()
        logger.info("[亲密度] 数据已保存，插件已卸载")

    # ------------------------------------------------------------------
    # 数据持久化
    # ------------------------------------------------------------------

    def _data_path(self) -> str:
        return os.path.join(self.data_dir, "intimacy_data.json")

    def _load_data(self):
        """从 JSON 文件加载用户数据。"""
        path = self._data_path()
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                self.users = raw.get("users", {})
                for card in self.users.values():
                    card.pop("_session_turn_count", None)
                    card.pop("_session_late_night", None)
                    card.pop("_session_tech_deep", None)
                    card.pop("_session_spam_count", None)
                logger.info(f"[亲密度] 从 {path} 加载了 {len(self.users)} 个用户")
            except Exception as e:
                logger.error(f"[亲密度] 加载数据失败: {e}")
                self.users = {}

    def _save_data(self):
        """保存用户数据到 JSON 文件。"""
        path = self._data_path()
        try:
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"users": self.users, "updated_at": datetime.now().isoformat()},
                          f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
            if self.debug:
                logger.info(f"[亲密度] 数据已保存至 {path}")
        except Exception as e:
            logger.error(f"[亲密度] 保存数据失败: {e}")

    # ------------------------------------------------------------------
    # 用户卡片管理
    # ------------------------------------------------------------------

    def _get_card(self, user_id: str, nickname: str = "") -> dict:
        """获取或创建用户卡片，确保运行时字段始终存在。"""
        if user_id not in self.users:
            self.users[user_id] = make_empty_card(user_id, nickname)
            if self.debug:
                logger.info(f"[亲密度] 新用户: {nickname} ({user_id})")
            self._save_data()
        else:
            card = self.users[user_id]
            if nickname and card["nickname"] != nickname:
                card["nickname"] = nickname
            card.setdefault("_session_turn_count", 0)
            card.setdefault("_session_late_night", False)
            card.setdefault("_session_tech_deep", 0)
            card.setdefault("_session_spam_count", 0)
            card.setdefault("_bot_last_reply", "")
            card.setdefault("_bot_last_reply_type", "normal")
        return self.users[user_id]

    # ------------------------------------------------------------------
    # 事件监听：追踪所有消息
    # ------------------------------------------------------------------

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_message(self, event: AstrMessageEvent):
        """监听所有消息，更新用户互动数据。"""
        self._ensure_ready()
        user_id = self._clean_uid(event)
        nickname = self._get_nickname(event)

        message = event.message_str.strip()
        now = datetime.now()
        now_ts = int(time.time())

        card = self._get_card(user_id, nickname)
        stats = card["stats"]

        # --- 判断是否为新会话 ---
        last_ts = self._parse_iso_to_ts(card.get("last_interaction", ""))
        is_new_session = (now_ts - last_ts) > self.session_timeout

        # --- 更新基础统计 ---
        stats["total_messages"] += 1
        if is_new_session:
            stats["total_sessions"] += 1
            card["_session_turn_count"] = 0
            card["_session_late_night"] = False
            card["_session_tech_deep"] = 0
            card["_session_spam_count"] = 0

        card["_session_turn_count"] += 1
        card["last_interaction"] = now.isoformat()
        stats["last_interaction"] = now.isoformat()

        # --- 精确活跃日期去重 ---
        self._update_active_days(card)

        # --- 时间衰减检查 ---
        self._check_decay(card, now_ts)

        # --- 检测事件 ---
        self._detect_events(card, message, now)

        # --- 重新计算分数 ---
        self._recalc_scores(card)

        # --- 保存数据 ---
        self._save_data()

        if self.debug:
            logger.info(
                f"[亲密度] {nickname} | "
                f"Lv.{card['current_level']}({get_level_name(card['current_level'])}) "
                f"| 总分:{card['intimacy_score']} "
                f"| A:{card['scores']['frequency']} "
                f"B:{card['scores']['depth']} "
                f"C:{card['scores']['quality']} "
                f"E:{card['scores']['rapport']}"
            )

    # ------------------------------------------------------------------
    # 活跃天数更新
    # ------------------------------------------------------------------

    def _update_active_days(self, card: dict):
        """精确活跃日期去重统计。"""
        stats = card["stats"]
        now = datetime.now()
        today = now.strftime("%Y-%m-%d")
        if "active_dates" not in stats:
            stats["active_dates"] = []
        if today not in stats["active_dates"]:
            stats["active_dates"].append(today)
            cutoff = (now - timedelta(days=90)).strftime("%Y-%m-%d")
            stats["active_dates"] = [d for d in stats["active_dates"] if d >= cutoff]

    def _get_active_days(self, card: dict, window: int) -> int:
        """精确统计最近 N 天内的活跃天数。"""
        dates = card["stats"].get("active_dates", [])
        if not dates:
            return 0
        cutoff = (datetime.now() - timedelta(days=window)).strftime("%Y-%m-%d")
        return sum(1 for d in dates if d >= cutoff)

    # ------------------------------------------------------------------
    # 事件检测
    # ------------------------------------------------------------------

    def _detect_events(self, card: dict, message: str, now: datetime):
        """检测并记录本次消息触发的事件。"""
        hour = now.hour
        stats = card["stats"]
        overrides = getattr(self, "_keyword_overrides_dict", {})

        # --- 深夜聊天 ---
        if hour >= LATE_NIGHT_START or hour < LATE_NIGHT_END:
            if not card["_session_late_night"] and card["_session_turn_count"] >= 5:
                card["_session_late_night"] = True
                self._add_event(card, "late_night", "深夜聊天", 3, now)

        # --- 情绪倾诉 ---
        if any(kw in message for kw in EMOTIONAL_KEYWORDS):
            if card["_session_turn_count"] >= 3:
                if not self._event_exists_this_session(card, "emotional_share"):
                    self._add_event(card, "emotional_share", f"情绪倾诉: {message[:30]}", 8, now)

        # --- 用户关心 Bot ---
        if any(kw in message for kw in CARE_KEYWORDS):
            self._add_event(card, "care", f"关心: {message[:30]}", 6, now)

        # --- 用户夸奖 Bot ---
        if any(kw in message for kw in PRAISE_KEYWORDS):
            self._add_event(card, "praise", f"夸奖: {message[:30]}", 3, now)

        # --- 技术讨论深度 ---
        tech_keywords = overrides.get("tech", [
            "python", "js", "javascript", "html", "css", "代码",
            "bug", "报错", "函数", "类", "装饰器", "promise",
            "async", "await", "flask", "django", "vue", "react",
        ])
        if any(kw in message.lower() for kw in tech_keywords):
            card["_session_tech_deep"] += 1
            if card["_session_tech_deep"] >= 8:
                if not self._event_exists_this_session(card, "tech_deep"):
                    self._add_event(card, "tech_deep", f"技术深聊: {message[:30]}", 2, now)

        # --- 互怼友好 ---
        banter_keywords = overrides.get("banter", [
            "哈哈", "笑死", "你也", "还说我", "彼此彼此", "你才",
        ])
        if any(kw in message for kw in banter_keywords):
            self._add_event(card, "banter", f"友好互怼: {message[:30]}", 4, now)

        # --- 反感检测：质疑 AI ---
        if any(kw in message.lower() for kw in AI_QUESTION_KEYWORDS):
            penalty_count = self._count_penalties(card, "ai_question")
            if penalty_count < 2:
                pass
            else:
                self._add_penalty(card, "ai_question", 5, now)
                if "🦔" not in card["flags"]:
                    card["flags"].append("🦔")

        # --- 反感检测：贬低兴趣 ---
        if any(kw in message.lower() for kw in INSULT_INTEREST_KEYWORDS):
            self._add_penalty(card, "insult_interest", 4, now)
            if "🦔" not in card["flags"]:
                card["flags"].append("🦔")

        # --- 反感检测：恶意攻击 ---
        if any(kw in message.lower() for kw in ATTACK_KEYWORDS):
            self._add_penalty(card, "attack", 8, now)
            if "🦔" not in card["flags"]:
                card["flags"].append("🦔")

        # --- 无意义灌水 ---
        if SPAM_PATTERN.match(message):
            card["_session_spam_count"] += 1
            if card["_session_spam_count"] >= 3:
                self._add_penalty(card, "spam", 2, now)

        # --- 特殊标记：编程新手 ---
        beginner_keywords = overrides.get("beginner", [
            "刚开始学", "新手", "编程好难", "学不会", "变量都搞不懂",
        ])
        if any(kw in message for kw in beginner_keywords):
            if "🌱" not in card["flags"]:
                card["flags"].append("🌱")

        # --- 特殊标记：音乐同好 ---
        music_keywords = overrides.get("music", [
            "音乐", "民谣", "folk", "摇滚", "流行", "古典",
        ])
        if any(kw in message for kw in music_keywords):
            if "🎵" not in card["flags"]:
                card["flags"].append("🎵")

    # ------------------------------------------------------------------
    # 事件/惩罚辅助方法
    # ------------------------------------------------------------------

    def _add_event(self, card: dict, event_type: str, note: str, weight: int, now: datetime):
        """添加正向事件（仅保留最新2条）。"""
        stats = card["stats"]
        for ev in card["events"]:
            if ev.get("type") == event_type and ev.get("session") == stats["total_sessions"]:
                return

        card["events"].insert(0, {
            "date": now.strftime("%Y-%m-%d"),
            "type": event_type,
            "note": note,
            "weight": weight,
            "session": stats["total_sessions"],
        })
        if len(card["events"]) > 2:
            card["events"] = card["events"][:2]

    def _event_exists_this_session(self, card: dict, event_type: str) -> bool:
        """检查当前 session 是否已有同类事件。"""
        for ev in card["events"]:
            if ev.get("type") == event_type and ev.get("session") == card["stats"]["total_sessions"]:
                return True
        return False

    def _add_penalty(self, card: dict, penalty_type: str, points: int, now: datetime):
        """添加反感事件并扣分。"""
        card["intimacy_score"] = max(0, card["intimacy_score"] - points)

        if "penalties" not in card:
            card["penalties"] = []
        for p in card["penalties"]:
            if p["type"] == penalty_type:
                p["count"] = p.get("count", 0) + 1
                p["date"] = now.strftime("%Y-%m-%d")
                break
        else:
            card["penalties"].append({
                "date": now.strftime("%Y-%m-%d"),
                "type": penalty_type,
                "count": 1,
            })

        card["current_level"] = calc_level(card["intimacy_score"])
        if self.debug:
            logger.info(f"[亲密度] ⚠️ {card['nickname']} 触发反感事件 "
                        f"'{penalty_type}' -{points} → 总分 {card['intimacy_score']}")

    def _count_penalties(self, card: dict, penalty_type: str) -> int:
        """统计某种惩罚类型的累计次数。"""
        for p in card.get("penalties", []):
            if p["type"] == penalty_type:
                return p.get("count", 0)
        return 0

    # ------------------------------------------------------------------
    # 时间衰减
    # ------------------------------------------------------------------

    def _check_decay(self, card: dict, now_ts: int):
        """检查并执行时间衰减（Lv.4/5 豁免）。"""
        if card["current_level"] >= 4:
            return

        last_ts = self._parse_iso_to_ts(card.get("last_interaction", ""))
        if last_ts == 0:
            return

        days_since = (now_ts - last_ts) / 86400
        scores = card["scores"]

        if days_since >= DECAY_HEAVY_DAYS:
            scores["frequency"] = 0
            scores["depth"] = 0
            scores["quality"] = 0
            scores["rapport"] = 0
            card["events"] = []
            if self.debug:
                logger.info(f"[亲密度] 🔄 {card['nickname']} 超过60天未互动，重置所有维度")
        elif days_since >= DECAY_MEDIUM_DAYS:
            scores["frequency"] = max(0, int(scores["frequency"] * 0.5))
            if self.debug:
                logger.info(f"[亲密度] 📉 {card['nickname']} 超过30天未互动，frequency×0.5")
        elif days_since >= DECAY_LIGHT_DAYS:
            decay_times = int((days_since - DECAY_LIGHT_DAYS) / DECAY_LIGHT_DAYS) + 1
            for _ in range(decay_times):
                scores["frequency"] = max(0, int(scores["frequency"] * 0.95))

        card["decay_check"] = datetime.now().isoformat()

    # ------------------------------------------------------------------
    # 分数计算
    # ------------------------------------------------------------------

    def _recalc_scores(self, card: dict):
        """重新计算所有维度分数与总分。"""
        stats = card["stats"]

        # --- A 频次分 (0-30) ---
        session_count = stats["total_sessions"]
        turn_score = min(int(session_count / 5) * 2, 10)
        active_score = min(self._get_active_days(card, 7) * 2, 10)
        avg_turns = stats["total_messages"] / max(session_count, 1)
        depth_score = min(int(avg_turns / 5) * 2, 10)

        frequency_raw = min(turn_score + active_score + depth_score, 30)

        coeff = GAIN_COEFFICIENTS.get(card["current_level"], 0.85)
        scores = card["scores"]
        scores["frequency"] = clamp(int(frequency_raw * coeff), 0, 30)

        # --- B 深度分 (0-40)：从 events 累加 ---
        depth_raw = 0
        depth_limits = {
            "late_night": 12,
            "emotional_share": 24,
            "personal_share": 12,
            "music_recommend": 9,
            "tech_deep": 8,
        }
        depth_counts: dict[str, int] = {}
        for ev in card["events"]:
            t = ev["type"]
            limit = depth_limits.get(t, 999)
            depth_counts[t] = depth_counts.get(t, 0) + 1
            if depth_counts[t] <= (limit // ev.get("weight", 1)):
                depth_raw += ev.get("weight", 0)

        scores["depth"] = clamp(int(depth_raw * coeff), 0, 40)

        # --- C 质量分 (0-20)：从 events 累加 ---
        quality_types = {"care": (12, 6), "praise": (6, 3), "banter": (8, 4)}
        quality_raw = 0
        quality_counts: dict[str, int] = {}
        for ev in card["events"]:
            t = ev["type"]
            if t in quality_types:
                limit, weight = quality_types[t]
                quality_counts[t] = quality_counts.get(t, 0) + 1
                if quality_counts[t] <= (limit // weight):
                    quality_raw += weight

        scores["quality"] = clamp(int(quality_raw * coeff), 0, 20)

        # --- E 默契分 (0-10)：基于实际事件 ---
        rapport_spec = {"rapport_followup": (5, 5), "rapport_continue": (6, 3), "rapport_sync": (4, 2)}
        rapport_raw = 0
        rapport_counts: dict[str, int] = {}
        for ev in card.get("events", []):
            t = ev["type"]
            if t in rapport_spec:
                limit, weight = rapport_spec[t]
                rapport_counts[t] = rapport_counts.get(t, 0) + 1
                if rapport_counts[t] * weight <= limit:
                    rapport_raw += weight
        if rapport_raw == 0:
            rapport_raw = len(card.get("flags", [])) * 1
        scores["rapport"] = clamp(int(rapport_raw * coeff), 0, 10)

        # --- 计算总分 ---
        total = (scores["frequency"] + scores["depth"] +
                 scores["quality"] + scores["rapport"])
        card["intimacy_score"] = clamp(total, 0, 100)

        # --- 更新等级 ---
        old_level = card["current_level"]
        new_level = calc_level(card["intimacy_score"])

        if new_level > old_level:
            if old_level == 1 and new_level >= 2:
                if self._get_active_days(card, 14) < 1:
                    new_level = old_level
            if old_level <= 2 and new_level >= 3:
                if scores["depth"] < 18:
                    new_level = max(old_level, 2)

        if new_level != old_level:
            card["level_history"].append({
                "date": datetime.now().strftime("%Y-%m-%d"),
                "from": old_level,
                "to": new_level,
                "reason": f"总分 {card['intimacy_score']}",
                "scores": dict(scores),
            })
            if self.debug:
                logger.info(f"[亲密度] 📊 {card['nickname']} "
                            f"Lv.{old_level}→Lv.{new_level} ({get_level_name(new_level)}) "
                            f"总分: {card['intimacy_score']}")

        card["current_level"] = new_level

    # ------------------------------------------------------------------
    # LLM 请求钩子：注入亲密度信息
    # ------------------------------------------------------------------

    @filter.on_llm_request()
    async def inject_intimacy(self, event: AstrMessageEvent, req: ProviderRequest):
        """在 LLM 请求前向 Prompt 注入当前用户的亲密度信息。"""
        self._ensure_ready()
        user_id = self._clean_uid(event)
        if user_id not in self.users:
            return

        card = self.users[user_id]
        level = card["current_level"]
        level_name = get_level_name(level)
        score = card["intimacy_score"]
        tags = card.get("tags", {})
        flags = card.get("flags", [])
        events = card.get("events", [])

        parts = [
            f"<intimacy_context>",
            f"当前用户亲密度等级: Lv.{level} {level_name} (总分 {score}/100)",
        ]

        if tags.get("likes"):
            parts.append(f"用户喜好标签: {', '.join(tags['likes'])}")
        if tags.get("dislikes"):
            parts.append(f"用户反感标签: {', '.join(tags['dislikes'])}")
        if tags.get("style"):
            parts.append(f"用户沟通风格: {tags['style']}")

        if flags:
            flag_desc = {
                "🌱": "编程新手-请耐心指导",
                "🎵": "音乐同好-可以聊音乐",
                "💻": "技术大佬-谦虚对待",
                "🦔": "有过冒犯行为-注意边界",
                "🌙": "深夜搭子-深夜更主动",
            }
            flag_texts = [flag_desc.get(f, f) for f in flags]
            parts.append(f"用户标记: {', '.join(flag_texts)}")

        if events:
            recent = events[0]
            parts.append(f"最近互动: {recent['date']} - {recent.get('note', recent['type'])}")

        parts.append("</intimacy_context>")
        context_text = "\n".join(parts)

        req.extra_user_content_parts.append(
            TextPart(text=context_text)
        )

        if self.debug:
            logger.info(f"[亲密度] 💉 注入亲密度: {level_name} | {context_text[:120]}...")

    # ------------------------------------------------------------------
    # 管理指令
    # ------------------------------------------------------------------

    @filter.command("intimacy_set")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_intimacy_set(self, event: AstrMessageEvent, user_id: str = "", score: int = 100):
        """[管理员] 手动设置用户亲密度。用法: /intimacy_set <用户ID> <分数0-100>"""
        if not user_id:
            yield event.plain_result("用法: /intimacy_set <用户ID> <分数0-100>\n例如: /intimacy_set QQ_123456 100")
            return
        score = clamp(score, 0, 100)
        card = self._get_card(user_id, f"手动设置_{user_id}")
        card["intimacy_score"] = score
        card["current_level"] = calc_level(score)
        card["scores"]["frequency"] = min(score, 30)
        card["scores"]["depth"] = min(max(0, score - 30), 40)
        card["scores"]["quality"] = min(max(0, score - 70), 20)
        card["scores"]["rapport"] = min(max(0, score - 90), 10)
        self._save_data()
        yield event.plain_result(
            f"✅ 已将 {user_id} 的亲密度设置为 {score} 分 (Lv.{card['current_level']} {get_level_name(card['current_level'])})"
        )

    @filter.command("intimacy")
    async def cmd_intimacy(self, event: AstrMessageEvent):
        """查看当前用户的亲密度信息。"""
        user_id = self._clean_uid(event)
        card = self.users.get(user_id)
        if not card:
            yield event.plain_result("还没有你的亲密度数据呢 多聊聊吧")
            return
        level = card["current_level"]
        score = card["intimacy_score"]
        scores = card["scores"]
        stats = card["stats"]
        events = card.get("events", [])
        flags = card.get("flags", [])
        lines = [
            f"📊 亲密度报告",
            f"",
            f"  等级: Lv.{level} {get_level_name(level)}",
            f"  总分: {score}/100",
            f"",
            f"  📈 维度明细:",
            f"     频次 A: {scores['frequency']}/30",
            f"     深度 B: {scores['depth']}/40",
            f"     质量 C: {scores['quality']}/20",
            f"     默契 E: {scores['rapport']}/10",
            f"",
            f"  💬 共 {stats['total_messages']} 条消息 ({stats['total_sessions']} 次会话)",
        ]
        if flags:
            lines.append(f"  🏷️ 标记: {' '.join(flags)}")
        if events:
            lines.append(f"  📝 最近: {events[0].get('note', '无')}")
        yield event.plain_result("\n".join(lines))

    @filter.command("intimacy_debug")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_intimacy_debug(self, event: AstrMessageEvent):
        """[管理员] 查看全部用户亲密度排名。"""
        if not self.users:
            yield event.plain_result("暂无任何用户数据")
            return
        lines = [f"📊 全部用户亲密度 ({len(self.users)} 人)", ""]
        sorted_users = sorted(
            self.users.values(), key=lambda c: c["intimacy_score"], reverse=True
        )
        for card in sorted_users[:20]:
            lines.append(
                f"  {card['nickname']:12s} | "
                f"Lv.{card['current_level']} {get_level_name(card['current_level']):5s} | "
                f"{card['intimacy_score']:3d}分 | "
                f"{card['stats']['total_messages']:4d}条"
            )
        if len(sorted_users) > 20:
            lines.append(f"  ... 还有 {len(sorted_users) - 20} 人")
        yield event.plain_result("\n".join(lines))

    # ------------------------------------------------------------------
    # 工具方法
    # ------------------------------------------------------------------

    def _clean_uid(self, event: AstrMessageEvent) -> str:
        """提取真实用户 ID（QQ号）。

        优先级：raw_msg.sender.user_id > raw_message dict > get_sender_id()
        """
        try:
            raw_msg = event.message_obj
            if hasattr(raw_msg, 'sender') and raw_msg.sender is not None:
                sender = raw_msg.sender
                if isinstance(sender, dict):
                    uid = str(sender.get('user_id', ''))
                else:
                    uid = str(getattr(sender, 'user_id', ''))
                if uid:
                    return uid
            if hasattr(raw_msg, 'raw_message'):
                rm = raw_msg.raw_message
                if isinstance(rm, dict):
                    sender = rm.get('sender', {})
                    uid = str(sender.get('user_id', ''))
                    if uid:
                        return uid
        except Exception:
            pass

        raw = event.get_sender_id()
        if not raw:
            return "unknown"
        if raw.isdigit():
            return raw
        match = re.search(r"(\d+)$", raw)
        if match:
            return match.group(1)
        return raw

    def _get_nickname(self, event: AstrMessageEvent) -> str:
        """提取真实昵称。

        优先级：
          ① sender.nickname       (MessageMember)
          ② raw_message.author.username  (botpy: channel/DirectMessage 可用)
          ③ raw_message.member.nick      (botpy GroupMessage 可用)
          ④ get_sender_name()     (AstrBot 通用)
          ⑤ openid 前6位          (QQ官方 API C2C/群聊无昵称时的 fallback)
        """
        try:
            raw_msg = event.message_obj

            if hasattr(raw_msg, 'sender') and raw_msg.sender is not None:
                sender = raw_msg.sender
                if isinstance(sender, dict):
                    name = sender.get('nickname', '') or sender.get('card', '')
                else:
                    name = getattr(sender, 'nickname', '') or getattr(sender, 'card', '')
                if name:
                    return name

            if hasattr(raw_msg, 'raw_message') and raw_msg.raw_message is not None:
                rm = raw_msg.raw_message
                if isinstance(rm, dict):
                    sender = rm.get('sender', {})
                    name = sender.get('nickname', '') or sender.get('card', '')
                    if name:
                        return name
                else:
                    author = getattr(rm, 'author', None)
                    if author is not None:
                        name = getattr(author, 'username', '')
                        if name:
                            return name
                    member = getattr(rm, 'member', None)
                    if member is not None:
                        name = getattr(member, 'nick', '') or getattr(member, 'name', '')
                        if name:
                            return name
        except Exception:
            pass

        name = event.get_sender_name()
        if name:
            return name

        uid = event.get_sender_id()
        if uid and len(uid) >= 6:
            return "QQ_" + uid[:6]
        return uid or "unknown"

    @staticmethod
    def _parse_iso_to_ts(iso_str: str) -> int:
        """ISO 时间字符串转时间戳。"""
        try:
            return int(datetime.fromisoformat(iso_str).timestamp())
        except Exception:
            return 0

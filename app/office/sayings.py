"""Judgment sayings for the office floor.

Sixty widely used investing lines, in Korean that keeps the original sense.
Each seat gets one that fits the book. One lesson thread says it out loud.
"""

from __future__ import annotations

import zlib
from datetime import UTC, datetime
from typing import Any, NamedTuple

from app.agents.activity import AGENT_ORDER

_ROLE = {
    "cio": "cio",
    "devil": "devils_advocate",
    "risk": "risk_manager",
    "macro": "macro_strategist",
    "quant": "quant_strategist",
    "mi": "market_intelligence",
    "univ": "universe_manager",
}
_SITUATIONS = frozenset({"cash", "loss", "greed", "risk_off", "win", "camp"})


class Saying(NamedTuple):
    id: int
    author: str
    text: str
    situations: frozenset[str]
    roles: frozenset[str]


def _s(num: int, author: str, text: str, situations: str, roles: str) -> Saying:
    sits = frozenset(situations.split())
    who = frozenset(_ROLE[part] for part in roles.split())
    if not sits or not sits <= _SITUATIONS:
        raise ValueError(f"saying {num} has a bad situation")
    if not who:
        raise ValueError(f"saying {num} has no role")
    return Saying(num, author, text, sits, who)


# Body text is the supplied Korean rendering, not a fresh paraphrase.
SAYINGS: tuple[Saying, ...] = (
    _s(
        1,
        "버핏",
        "남들이 탐욕스러울 때 두려워하고, 남들이 두려워할 때 탐욕스러워라.",
        "cash greed risk_off",
        "cio devil macro",
    ),
    _s(
        2,
        "버핏",
        "가격은 당신이 지불하는 것이고, 가치는 당신이 얻는 것이다.",
        "cash greed win",
        "cio devil",
    ),
    _s(
        3,
        "버핏",
        "훌륭한 기업을 적정한 가격에 사는 것이 평범한 기업을 훌륭한 가격에 사는 것보다 낫다.",
        "cash greed win",
        "cio univ",
    ),
    _s(
        4,
        "버핏",
        "주식시장은 참을성 없는 사람의 돈을 참을성 있는 사람에게 옮기는 장치다.",
        "cash camp win",
        "cio macro",
    ),
    _s(
        5,
        "버핏",
        "10년 동안 보유할 생각이 없다면 10분도 보유하지 마라.",
        "cash camp win",
        "cio univ",
    ),
    _s(
        6,
        "버핏",
        "위험은 자신이 무엇을 하고 있는지 모를 때 발생한다.",
        "cash greed loss risk_off",
        "cio risk mi",
    ),
    _s(
        7,
        "버핏",
        "우리가 가장 좋아하는 보유 기간은 영원이다.",
        "cash camp win",
        "cio univ",
    ),
    _s(
        8,
        "버핏",
        "썰물이 빠져야 누가 벌거벗고 수영했는지 알 수 있다.",
        "loss risk_off",
        "risk devil macro",
    ),
    _s(
        9,
        "버핏",
        "분산투자는 무지에 대한 보호 장치다.",
        "cash greed",
        "devil univ",
    ),
    _s(
        10,
        "버핏",
        "투자에서 가장 중요한 자질은 지능이 아니라 기질이다.",
        "cash loss camp",
        "cio devil",
    ),
    _s(
        11,
        "멍거",
        "큰돈은 사고파는 데서 벌리는 것이 아니라 기다리는 데서 벌린다.",
        "cash camp greed",
        "cio quant",
    ),
    _s(
        12,
        "멍거",
        "좋은 기업을 적정한 가격에 사는 것이 적당한 기업을 싼 가격에 사는 것보다 낫다.",
        "cash greed win",
        "cio univ",
    ),
    _s(
        13,
        "멍거",
        "내가 어디서 죽을지 알 수 있다면 절대로 그곳에 가지 않을 것이다.",
        "loss risk_off greed",
        "devil risk",
    ),
    _s(
        14,
        "멍거",
        "매일 잠자리에 들 때 아침보다 조금 더 현명해져 있어라.",
        "camp loss",
        "cio mi",
    ),
    _s(
        15,
        "멍거",
        "쉬운 돈을 벌려는 욕망은 투자자에게 매우 위험하다.",
        "greed win",
        "devil risk",
    ),
    _s(
        16,
        "멍거",
        "인내심을 갖고 기다리다가 기회가 오면 공격적으로 행동하라.",
        "cash risk_off",
        "cio devil",
    ),
    _s(
        17,
        "멍거",
        "장기적으로 주식 수익률이 기업의 수익률을 크게 앞서기는 어렵다.",
        "cash camp win greed",
        "macro quant",
    ),
    _s(
        18,
        "린치",
        "주식시장에서 돈을 잃는 것보다 시장 하락을 예상하며 기다리다가 더 많은 돈을 잃는다.",
        "cash greed",
        "devil cio",
    ),
    _s(
        19,
        "린치",
        "자신이 무엇을 소유하고 있는지, 왜 소유하고 있는지 알아야 한다.",
        "cash greed win camp",
        "univ mi cio",
    ),
    _s(
        20,
        "린치",
        "모든 주식 뒤에는 기업이 있다. 그 기업이 무엇을 하는지 알아내라.",
        "cash greed camp win",
        "mi univ",
    ),
    _s(
        21,
        "린치",
        "주식시장에서 가장 중요한 기관은 위장이며, 뇌가 아니다.",
        "loss risk_off greed",
        "cio risk",
    ),
    _s(
        22,
        "린치",
        "누구나 주식시장을 이해할 지능은 있지만, 모두가 견딜 수 있는 배짱을 가진 것은 아니다.",
        "cash loss greed",
        "cio devil",
    ),
    _s(
        23,
        "린치",
        "평생 단 몇 개의 뛰어난 주식만 발견해도 충분하다.",
        "cash camp win",
        "univ cio",
    ),
    _s(
        24,
        "린치",
        "꽃을 뽑고 잡초에 물을 주는 것은 잘못된 투자 전략이다.",
        "loss win",
        "cio quant univ",
    ),
    _s(
        25,
        "그레이엄",
        "단기적으로 시장은 투표기이지만, 장기적으로는 저울이다.",
        "cash camp risk_off greed",
        "macro cio",
    ),
    _s(
        26,
        "그레이엄",
        "투자의 핵심은 위험을 관리하는 것이지 위험을 피하는 것이 아니다.",
        "cash risk_off loss camp",
        "risk cio",
    ),
    _s(
        27,
        "그레이엄",
        "투자자의 가장 큰 적은 자기 자신일 가능성이 높다.",
        "loss greed win",
        "devil cio",
    ),
    _s(
        28,
        "그레이엄",
        "현명한 투자자는 낙관주의자에게 팔고 비관주의자에게 산다.",
        "risk_off greed",
        "devil cio macro",
    ),
    _s(
        29,
        "그레이엄",
        "투자란 철저한 분석을 바탕으로 원금의 안전과 적절한 수익을 추구하는 행위다.",
        "cash camp",
        "risk cio",
    ),
    _s(
        30,
        "그레이엄",
        "안전마진이야말로 투자의 핵심 개념이다.",
        "cash greed risk_off loss",
        "risk devil",
    ),
    _s(
        31,
        "하워드 막스",
        "다른 사람들과 똑같이 생각하고 행동하면서 더 나은 성과를 기대할 수는 없다.",
        "cash greed win",
        "devil macro",
    ),
    _s(
        32,
        "하워드 막스",
        "투자에서 중요한 것은 미래를 예측하는 것이 아니라 현재 우리가 어디에 있는지 이해하는 것이다.",
        "cash camp risk_off",
        "macro cio",
    ),
    _s(
        33,
        "하워드 막스",
        "가장 큰 투자 위험은 가격이 높을 때 위험이 낮다고 믿는 것이다.",
        "greed win",
        "risk devil",
    ),
    _s(
        34,
        "하워드 막스",
        "좋은 자산도 너무 비싸게 사면 나쁜 투자가 된다.",
        "greed win",
        "devil cio risk",
    ),
    _s(
        35,
        "하워드 막스",
        "나쁜 자산도 충분히 싸게 사면 좋은 투자가 될 수 있다.",
        "cash risk_off",
        "devil quant",
    ),
    _s(
        36,
        "하워드 막스",
        "성공적인 투자는 좋은 것을 사는 것이 아니라 잘 사는 것이다.",
        "cash greed",
        "cio devil",
    ),
    _s(
        37,
        "하워드 막스",
        "투자에서 가장 위험한 말 중 하나는 '이번에는 다르다'이다.",
        "greed win risk_off",
        "devil macro",
    ),
    _s(
        38,
        "소로스",
        "당신이 옳으냐 틀리냐는 중요하지 않다. 옳았을 때 얼마나 벌고, 틀렸을 때 얼마나 잃느냐가 중요하다.",
        "loss win greed",
        "risk cio devil",
    ),
    _s(
        39,
        "소로스",
        "금융시장은 일반적으로 예측할 수 없다.",
        "cash camp risk_off loss",
        "macro quant",
    ),
    _s(
        40,
        "소로스",
        "시장은 끊임없이 불확실성과 변화의 상태에 있다.",
        "cash camp risk_off loss",
        "macro",
    ),
    _s(
        41,
        "소로스",
        "투자 판단이 틀렸다는 것을 깨달으면 신속하게 수정해야 한다.",
        "loss",
        "risk quant cio",
    ),
    _s(
        42,
        "소로스",
        "나는 다른 사람보다 실수를 더 잘하는 것이 아니라, 실수를 더 빨리 인정한다.",
        "loss camp",
        "cio devil",
    ),
    _s(
        43,
        "달리오",
        "고통과 성찰이 결합하면 발전이 된다.",
        "loss camp",
        "cio mi",
    ),
    _s(
        44,
        "달리오",
        "자신이 무엇을 모르는지 아는 것이 무엇을 아는지만큼 중요하다.",
        "cash camp risk_off",
        "mi macro cio",
    ),
    _s(
        45,
        "달리오",
        "가장 큰 실수는 실수로부터 배우지 않는 것이다.",
        "loss camp",
        "cio risk",
    ),
    _s(
        46,
        "달리오",
        "분산투자는 투자에서 유일한 공짜 점심이다.",
        "cash risk_off greed",
        "risk univ",
    ),
    _s(
        47,
        "달리오",
        "좋은 의사결정을 위해서는 자신의 의견과 반대되는 생각을 적극적으로 찾아야 한다.",
        "cash greed camp loss",
        "devil cio",
    ),
    _s(
        48,
        "리버모어",
        "내게 큰돈을 벌어준 것은 내 생각이 아니라 기다리는 능력이었다.",
        "cash camp win",
        "quant cio",
    ),
    _s(
        49,
        "리버모어",
        "시장은 절대 틀리지 않는다. 의견이 틀릴 뿐이다.",
        "loss risk_off greed",
        "quant macro",
    ),
    _s(
        50,
        "리버모어",
        "손실을 평균화하지 마라.",
        "loss",
        "risk quant cio",
    ),
    _s(
        51,
        "리버모어",
        "주식시장에서 새로운 것은 없다. 투기는 오래전부터 존재했고 앞으로도 계속될 것이다.",
        "camp greed win",
        "macro devil",
    ),
    _s(
        52,
        "리버모어",
        "돈을 잃는 것은 괜찮지만, 그 이유를 배우지 못하는 것은 용납할 수 없다.",
        "loss camp",
        "cio risk",
    ),
    _s(
        53,
        "템플턴",
        "강세장은 비관 속에서 태어나고, 회의 속에서 성장하며, 낙관 속에서 성숙하고, 행복감 속에서 죽는다.",
        "greed win risk_off",
        "macro",
    ),
    _s(
        54,
        "템플턴",
        "최고의 투자 기회는 가장 비관적인 시기에 찾아온다.",
        "risk_off loss",
        "macro cio",
    ),
    _s(
        55,
        "템플턴",
        "남들과 다른 성과를 얻으려면 남들과 다르게 행동해야 한다.",
        "cash risk_off greed",
        "devil macro",
    ),
    _s(
        56,
        "템플턴",
        "최고의 수익을 얻으려면 대부분의 투자자가 사지 않는 것을 사야 한다.",
        "risk_off cash",
        "devil univ",
    ),
    _s(
        57,
        "피셔",
        "주식을 사기 가장 좋은 시기는 훌륭한 기업에 일시적인 문제가 발생했을 때다.",
        "loss risk_off cash",
        "mi univ cio",
    ),
    _s(
        58,
        "피셔",
        "주식시장에서 큰 수익을 얻으려면 인내심이 필요하다.",
        "cash win camp",
        "cio quant",
    ),
    _s(
        59,
        "피셔",
        "좋은 기업을 찾았다면 특별한 이유가 없는 한 팔지 마라.",
        "win cash",
        "univ cio",
    ),
    _s(
        60,
        "피셔",
        "투자에서 중요한 것은 기업의 과거가 아니라 미래의 성장 가능성이다.",
        "cash greed camp win",
        "mi quant",
    ),
)

_APPLY = {
    "cash": (
        "그 문장에 못 미치는 자리는 오늘 안 사.",
        "기준 통과한 것만 크기 얘기를 하자.",
    ),
    "loss": (
        "이번 손실도 그 문장으로 다시 채점하자.",
        "채점해서 남은 이유만 적자.",
    ),
    "greed": (
        "사자고 한 자리부터 그 문장에 대어 보자.",
        "못 미치면 크기를 줄이는 거야.",
    ),
    "risk_off": (
        "이 국면에서 그 문장을 어길 자리는 작아야 해.",
        "위치부터 보고, 그 다음에 크기야.",
    ),
    "win": (
        "잘 나간 자리도 그 문장으로 한 번 더 보자.",
        "문장이 아직 맞으면 이유 없이 건드리지 마.",
    ),
    "camp": (
        "한 주는 그 문장으로 채점하자.",
        "내일 결재 전에 그 기준만 다시 보자.",
    ),
}


def spoken(saying: Saying) -> str:
    return f"{saying.author} 기준. {saying.text}"


def situation_of(facts: dict[str, Any] | None) -> str:
    book = (facts or {}).get("book") or {}
    clips = (facts or {}).get("clips") or {}
    week = clips.get("week") if isinstance(clips.get("week"), dict) else {}
    action = str(book.get("action") or "")
    regime = str(book.get("regime") or "").upper()
    pnl = book.get("pnl_pct")
    try:
        losing = pnl is not None and float(pnl) < 0
    except (TypeError, ValueError):
        losing = False
    buying = action in {"BUY", "STRONG_BUY", "SCALE_IN"}
    if losing:
        return "loss"
    if "OFF" in regime:
        return "risk_off"
    if buying:
        return "greed"
    if book.get("camp"):
        return "camp"
    if week.get("winners"):
        return "win"
    return "cash"


def _salt(facts: dict[str, Any] | None) -> str:
    book = (facts or {}).get("book") or {}
    day = datetime.now(UTC).date().isoformat()
    return "|".join(
        (
            day,
            str(book.get("action") or ""),
            str(book.get("regime") or ""),
            str(book.get("pnl_pct") if book.get("pnl_pct") is not None else ""),
            "camp" if book.get("camp") else "",
        )
    )


def sayings_for(situation: str, role: str) -> tuple[Saying, ...]:
    return tuple(row for row in SAYINGS if situation in row.situations and role in row.roles)


def _assign(facts: dict[str, Any] | None) -> dict[str, Saying]:
    situation = situation_of(facts)
    salt = _salt(facts)
    pools = {role: sayings_for(situation, role) for role in AGENT_ORDER}
    order = sorted(AGENT_ORDER, key=lambda role: (len(pools[role]), role))
    used: set[int] = set()
    chosen: dict[str, Saying] = {}
    for role in order:
        options = pools[role]
        if not options:
            continue
        start = zlib.crc32(f"{situation}|{role}|{salt}".encode()) % len(options)
        pick = options[start]
        for step in range(len(options)):
            row = options[(start + step) % len(options)]
            if row.id not in used:
                pick = row
                break
        used.add(pick.id)
        chosen[role] = pick
    return chosen


def wisdom_lines(facts: dict[str, Any] | None) -> dict[str, str]:
    """One in-character saying per seat, stable for this book and this UTC day."""
    return {role: spoken(row) for role, row in _assign(facts).items()}


def lesson_fields(facts: dict[str, Any] | None) -> dict[str, str] | None:
    """One quote, then two colleagues apply it to the book. No new tickers."""
    chosen = _assign(facts)
    if len(chosen) < 3:
        return None
    situation = situation_of(facts)
    salt = _salt(facts)
    roles = [role for role in AGENT_ORDER if role in chosen]
    start = zlib.crc32(f"lesson|{situation}|{salt}".encode()) % len(roles)
    who = roles[start]
    reply_who = roles[(start + 1) % len(roles)]
    close_who = roles[(start + 2) % len(roles)]
    reply, close = _APPLY[situation]
    return {
        "topic": "lesson",
        "tick": "",
        "who": who,
        "line": spoken(chosen[who]),
        "reply_who": reply_who,
        "reply": reply,
        "close_who": close_who,
        "close": close,
    }

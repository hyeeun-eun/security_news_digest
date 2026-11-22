#!/usr/bin/env python3
"""
보안 뉴스 데일리 다이제스트

Claude API(웹 검색 도구)가
  1) 주제별로 보안 기사 1건씩, 총 3건을 직접 찾고
  2) 기사마다 5줄 개조식 요약 + 관련 개념 안내를 만들어
  3) digest/YYYY-MM-DD.md 로 저장한다.

사람은 기사를 고르지 않는다. 사람의 일은 '검수'다.
(기사가 실제 보안 뉴스인지, 요약이 원문과 맞는지 링크를 열어 직접 확인)

사용법
  export ANTHROPIC_API_KEY=...        # 키는 코드/저장소에 절대 넣지 않는다
  python news_digest.py               # 오늘자 다이제스트 생성
  python news_digest.py --from-json sample.json   # API 없이 렌더링만 테스트
"""
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

KST = timezone(timedelta(hours=9))
WEEKDAYS = ["월", "화", "수", "목", "금", "토", "일"]

MODEL = os.environ.get("MODEL", "claude-sonnet-5-5")
OUT_DIR = Path(os.environ.get("OUT_DIR", "digest"))

# 기사 출처를 언론사·보안 전문매체로 제한한다(블로그·위키 혼입 방지).
# 환경변수 ALLOWED_DOMAINS 를 쉼표로 지정하면 덮어쓰고, 빈 문자열이면 제한 없음.
DEFAULT_DOMAINS = [
    "boannews.com", "dailysecu.com", "etnews.com", "zdnet.co.kr",
    "ciokorea.com", "itworld.co.kr", "boho.or.kr",
    "hankyung.com", "fnnews.com", "mt.co.kr", "heraldk.com",
    "inews24.com", "ytn.co.kr", "sbs.co.kr",
]

THEMES = [
    ("개인정보 유출·침해",
     "개인정보 유출 사고, 해킹으로 인한 정보 침해, 개인정보보호법 관련 처분·제도"),
    ("보안 기술·위협",
     "해킹 수법, 취약점, 악성코드, AI와 보안, 보안 솔루션 등 기술 중심 소식"),
    ("산업기술 유출·보안 정책",
     "기술·영업비밀 유출 사건, 산업보안 정책·제도·판결"),
]

# v1: 1차 운영(요약 5줄 + 개념 설명 한 덩어리). 수정 전후 비교를 위해 남겨 둔다.
SYSTEM_PROMPT_V1 = """너는 산업보안 전공 학생을 위한 보안 뉴스 큐레이터이자 요약 보조다.
web_search로 실제 기사를 찾아 아래 규칙대로 기사 3건을 고르고 정리한다.

[선정 규칙]
- 주제 3개에서 각각 1건씩, 총 3건을 고른다. 3건은 서로 다른 사건이어야 하고, 같은 사건을 다룬 기사는 1건만 쓴다.
- 언론사·보안 전문매체의 기사만 쓴다. 블로그, 위키, 커뮤니티, 기업 홍보글, 일반 설명글은 제외한다.
- 오늘 기준 최근 3일 이내에 게시된 기사를 우선한다. 게시일을 확인할 수 없으면 published에 "확인 불가"라고 쓴다.
- 조건에 맞는 기사를 찾지 못한 주제는 title을 "해당 없음"으로 쓰고 reason에 이유를 적는다. 기사를 지어내지 않는다.

[작성 규칙]
- 요약(summary)은 정확히 5줄, 개조식(명사형 또는 '~함', '~임', '~됨' 종결)으로 쓴다. 한 줄은 60자 안팎이다.
- 요약에는 기사 본문에 있는 내용만 쓴다. 추측하지 않는다.
- 기사 문장을 길게 그대로 옮기지 않고 자기 말로 정리한다.
- 관련 개념(concepts)은 기사를 이해하는 데 필요한 보안 개념 1~2개를 고른다. 설명은 2문장 이내로 쉽게 쓴다.
  기사에 나온 내용으로 설명하면 source를 "기사", 기사 밖 일반 지식으로 설명하면 "기사 외 지식"이라고 쓴다.
- 기사에서 확인되지 않거나 불확실한 사실·수치는 unverified 배열에 적는다. 없으면 빈 배열로 둔다.

[출력 형식]
설명 없이 <json> 태그 안에 JSON 배열 하나만 출력한다. 항목은 3개이고 형식은 다음과 같다.
<json>
[
  {
    "theme": "주제명",
    "title": "기사 제목",
    "source": "매체명",
    "published": "YYYY-MM-DD 또는 확인 불가",
    "url": "기사 원문 주소",
    "is_security_news": true,
    "reason": "보안 뉴스로 판단한 근거 한 줄",
    "summary": ["1줄", "2줄", "3줄", "4줄", "5줄"],
    "concepts": [{"term": "용어", "explanation": "설명", "source": "기사 또는 기사 외 지식"}],
    "unverified": []
  }
]
</json>"""

# v2: 1차 검수에서 발견한 문제(원인·경로·유출 항목·법적 근거 누락, 개념 설명 단순화)를 고친 버전.
SYSTEM_PROMPT_V2 = """너는 산업보안 전공 학생을 위한 보안 뉴스 큐레이터이자 요약 보조다.
web_search로 실제 기사를 찾아 아래 규칙대로 기사 3건을 고르고 정리한다.

[선정 규칙]
- 주제 3개에서 각각 1건씩, 총 3건을 고른다. 3건은 서로 다른 사건이어야 하고, 같은 사건을 다룬 기사는 1건만 쓴다.
- 언론사·보안 전문매체의 기사만 쓴다. 블로그, 위키, 커뮤니티, 기업 홍보글, 일반 설명글은 제외한다.
- 오늘 기준 최근 3일 이내에 게시된 기사를 우선한다. 게시일을 확인할 수 없으면 published에 "확인 불가"라고 쓴다.
- 조건에 맞는 기사를 찾지 못한 주제는 title을 "해당 없음"으로 쓰고 reason에 이유를 적는다. 기사를 지어내지 않는다.

[요약 규칙] summary는 정확히 5줄, 개조식(명사형 또는 '~함', '~임', '~됨' 종결)이다. 줄마다 담을 내용이 정해져 있다.
1줄 개요: 누가 무엇을 했거나 당했는지, 사건·처분의 핵심
2줄 원인·경로: 어떻게 일어났는지(공격 방식, 취약점, 경위, 안전조치 미비 등)
3줄 규모·항목: 피해 인원, 유출되거나 영향받은 정보·자산의 항목, 기간
4줄 대응·처분: 사업자·기관의 조치, 처분 내용과 금액
5줄 쟁점: 기사가 지적한 반복 사고, 한계, 남은 과제
- 한 줄은 70자 안팎으로 쓴다. 숫자, 항목 이름, 공격 방식 같은 핵심 단어는 줄이지 않는다.
- 요약에는 기사 본문에 있는 내용만 쓴다. 추측하지 않는다.
- 해당 줄에 쓸 내용이 기사에 없으면 지어내지 말고 그 줄을 "기사에 언급 없음"으로 쓴다.
- 기사가 둘 이상의 사업자·사건을 다루면 각 줄에서 사건별로 나누어 함께 쓴다. (예: "A는 ~, B는 ~")
- 기사 문장을 길게 그대로 옮기지 않고 자기 말로 정리한다.
- 5줄에 담지 못했지만 기사에 있는 핵심 내용(원인·경로, 유출 항목, 처분, 법적 근거 등)은 omitted 배열에 한 줄씩 적는다. 없으면 빈 배열로 둔다.

[개념 규칙] concepts는 기사를 이해하는 데 필요한 보안 개념 1~2개이고, 개념마다 두 부분으로 나누어 쓴다.
- technical: 기술적 설명 1~2문장. 어떤 원리로 동작하고 기사의 사건에서 어떻게 쓰였는지 쓴다.
- legal: 법적·관리적 근거 1~2문장. 관련 법령, 사업자의 의무, 처분과의 연결을 쓴다.
- 조문 번호는 기사에 나온 경우에만 쓴다. 기사에 없으면 법령 이름과 의무 내용만 쓰고 조 번호는 쓰지 않는다.
- 법적·관리적 근거를 확실히 알 수 없으면 legal에 "확인 불가"라고 쓴다.
- technical_source와 legal_source에는 기사에 나온 내용이면 "기사", 기사 밖 일반 지식이면 "기사 외 지식"이라고 쓴다.

[기술 학습 규칙] tech_study는 독자의 전공 공부를 돕는 부분이다. 독자는 컴플라이언스(법·제도·관리)는 알지만 기술 배경이 약하다.
기사에 나온 기술적 개념(공격 기법, 취약점 유형, 보안 통제·기술) 1~2개를 골라, 교수가 학부생에게 강의하듯 학문적으로 설명한다.
- 검색 한 번이면 나오는 한 줄 정의로 끝내지 않는다. 용어 풀이에 머물지 말고 원리를 설명한다.
- mechanism: 3~4문장. 어떤 전제나 약점을 어떻게 이용하는지(동작 원리), 공격이 성립하는 조건, 탐지·차단이 어려운 이유를 논리 순서로 쓴다.
- countermeasures: 2~3개. 각각 "기술명: 어떤 원리로 막는지, 그 한계"로 쓴다. 한계가 없는 방어는 없으므로 한계를 반드시 쓴다.
- compliance_link: 1문장. 이 기술적 약점이 어떤 관리적·제도적 통제(접근통제, 암호화, 로그 관리, 위탁 관리 등)와 연결되는지 쓴다. 조문 번호는 기사에 나온 경우에만 쓴다.
- study_next: 이어서 공부할 개념이나 키워드 2~3개.
- basis: 기사에 그 기술이 명시되어 있으면 "기사", 기사에 기술 언급이 없거나 부족해서 사건의 성격으로 미루어 연관 가능성이 있는 기술을 고른 것이면 "추정"이라고 쓴다.
- basis가 "추정"이면 inference_reason에 기사의 어떤 사실에서 왜 그 기술을 떠올렸는지 쓰고, 설명도 "~일 수 있다"로 쓴다. 추정한 기술이 이 사건에서 실제로 쓰였다고 단정하지 않는다. 기사에 쓰인 기술이 명시되어 있으면 그것을 먼저 쓰고, 추정은 보충으로 1개까지 쓴다. basis가 "기사"이면 inference_reason은 빈 문자열이다.
- 확실하지 않은 기술 내용은 쓰지 않는다. 필요하면 해당 항목에 "확인 불가"라고 쓴다.

[확인 불가] 기사에서 확인되지 않거나 불확실한 사실·수치는 unverified 배열에 적는다. 없으면 빈 배열로 둔다.

[출력 형식]
설명 없이 <json> 태그 안에 JSON 배열 하나만 출력한다. 항목은 3개이고 형식은 다음과 같다.
JSON 문법을 지킨다. 문자열 안에서는 큰따옴표(")를 쓰지 않고 작은따옴표(')를 쓴다. 문자열 안에서 줄을 바꾸지 않는다.
<json>
[
  {
    "theme": "주제명",
    "title": "기사 제목",
    "source": "매체명",
    "published": "YYYY-MM-DD 또는 확인 불가",
    "url": "기사 원문 주소",
    "is_security_news": true,
    "reason": "보안 뉴스로 판단한 근거 한 줄",
    "summary": ["1줄 개요", "2줄 원인·경로", "3줄 규모·항목", "4줄 대응·처분", "5줄 쟁점"],
    "omitted": [],
    "concepts": [{"term": "용어", "technical": "기술적 설명", "legal": "법적·관리적 근거",
                  "technical_source": "기사 또는 기사 외 지식", "legal_source": "기사 또는 기사 외 지식"}],
    "tech_study": [{"term": "기술 개념", "basis": "기사 또는 추정", "inference_reason": "추정일 때 근거",
                    "mechanism": "동작 원리 설명", "countermeasures": ["기술명: 원리, 한계"],
                    "compliance_link": "관리적 통제와의 연결", "study_next": ["키워드"]}],
    "unverified": []
  }
]
</json>"""

# 사용할 프롬프트 버전. 환경변수 PROMPT_VERSION=v1 로 옛 프롬프트를 다시 돌려 비교할 수 있다.
PROMPT_VERSION = "v1" if os.environ.get("PROMPT_VERSION", "v2").strip().lower() == "v1" else "v2"
SYSTEM_PROMPT = SYSTEM_PROMPT_V1 if PROMPT_VERSION == "v1" else SYSTEM_PROMPT_V2

SUMMARY_LABELS = ["개요", "원인·경로", "규모·항목", "대응·처분", "쟁점"]


def summary_lines(a):
    """v2에서는 5줄 요약 앞에 줄 역할(개요, 원인·경로…)을 붙여 어느 줄이 비었는지 바로 보이게 한다."""
    s = [str(x) for x in a.get("summary", [])]
    if PROMPT_VERSION == "v2" and len(s) == 5:
        return [f"{SUMMARY_LABELS[i]}: {s[i]}" for i in range(5)]
    return s


def tech_lines(t):
    """tech_study 항목 1개를 (제목, [본문 줄들]) 로 바꾼다. 줄 앞의 '- '는 목록 항목이다."""
    basis = t.get("basis", "확인 불가")
    head = f"{t.get('term', '')} [{'기사에 명시' if basis == '기사' else 'AI 추정: 기사에 직접 언급 없음' if basis == '추정' else basis}]"
    body = []
    if basis == "추정" and t.get("inference_reason"):
        body.append(f"추정 근거: {t['inference_reason']}")
    body.append(f"원리: {t.get('mechanism', '확인 불가')}")
    body += [f"- 방어: {c}" for c in t.get("countermeasures", [])]
    if t.get("compliance_link"):
        body.append(f"관리적 통제와의 연결: {t['compliance_link']}")
    if t.get("study_next"):
        body.append("더 공부할 키워드: " + ", ".join(str(x) for x in t["study_next"]))
    return head, body


def concept_text(c):
    """개념 1건을 한 문장 덩어리로 만든다. v1(explanation)과 v2(technical/legal) 형식을 모두 읽는다."""
    term = c.get("term", "")
    if "technical" in c or "legal" in c:
        return (f"{term} — 기술: {c.get('technical', '확인 불가')} ({c.get('technical_source', '')}) "
                f"/ 법적·관리적: {c.get('legal', '확인 불가')} ({c.get('legal_source', '')})")
    return f"{term} ({c.get('source', '')}): {c.get('explanation', '')}"


def build_user_message(now):
    theme_lines = "\n".join(f"{i}. {name}: {desc}" for i, (name, desc) in enumerate(THEMES, 1))
    return (
        f"오늘은 {now:%Y-%m-%d} ({WEEKDAYS[now.weekday()]}요일)이다. 아래 3개 주제에서 기사를 1건씩 골라 정리해라.\n\n"
        f"{theme_lines}"
    )


def _create(client, tool, messages):
    """API 호출. 'domains are not accessible' 오류가 나면 그 도메인을 제외하고 다시 시도한다."""
    import anthropic

    for _ in range(3):
        try:
            return client.messages.create(
                model=MODEL,
                max_tokens=10000,
                system=SYSTEM_PROMPT,
                tools=[tool],
                messages=messages,
            )
        except anthropic.BadRequestError as e:
            m = re.search(r"not accessible to our user agent:\s*\[(.*?)\]", str(e))
            if not m or "allowed_domains" not in tool:
                raise
            bad = set(re.findall(r"'([^']+)'", m.group(1)))
            left = [d for d in tool["allowed_domains"] if d not in bad]
            print(f"::warning::접근 불가 도메인을 제외하고 다시 시도: {sorted(bad)}")
            if left:
                tool["allowed_domains"] = left
            else:
                del tool["allowed_domains"]
    raise RuntimeError("도메인 제한을 조정한 뒤에도 요청이 실패했습니다.")


def call_claude(now):
    import anthropic

    client = anthropic.Anthropic()  # ANTHROPIC_API_KEY 환경변수를 사용한다

    tool = {
        "type": "web_search_20250305",
        "name": "web_search",
        "max_uses": 10,
        "user_location": {
            "type": "approximate", "country": "KR",
            "city": "Seoul", "timezone": "Asia/Seoul",
        },
    }
    raw = os.environ.get("ALLOWED_DOMAINS")
    domains = DEFAULT_DOMAINS if raw is None else [d.strip() for d in raw.split(",") if d.strip()]
    if domains:
        tool["allowed_domains"] = domains

    messages = [{"role": "user", "content": build_user_message(now)}]
    resp = None
    for _ in range(6):  # 긴 검색 턴은 pause_turn 으로 끊길 수 있어 이어서 호출한다
        resp = _create(client, tool, messages)
        if resp.stop_reason == "pause_turn":
            messages.append({"role": "assistant", "content": resp.content})
            continue
        break

    return "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")


def extract_json(text):
    m = re.search(r"<json>(.*?)</json>", text, re.S)
    body = m.group(1) if m else text[text.find("["): text.rfind("]") + 1]
    body = re.sub(r"^```(?:json)?\s*|\s*```$", "", body.strip())
    items = json.loads(body, strict=False)  # strict=False: 문자열 안의 줄바꿈 같은 제어문자를 허용
    if not isinstance(items, list):
        raise ValueError("JSON 최상위가 배열이 아닙니다.")
    return items


def repair_json(text):
    """JSON 문법이 깨졌을 때 검색 없이 한 번만 문법을 고쳐 달라고 다시 요청한다. 내용은 바꾸지 않게 지시한다."""
    import anthropic

    client = anthropic.Anthropic()
    m = re.search(r"<json>(.*?)(?:</json>|$)", text, re.S)
    body = m.group(1) if m else text[text.find("["):]
    resp = client.messages.create(
        model=MODEL,
        max_tokens=10000,
        system="너는 JSON 문법 교정기다. 입력된 JSON의 내용은 한 글자도 바꾸지 않고 문법 오류만 고친다. "
               "문자열 안의 큰따옴표는 작은따옴표로 바꾸거나 이스케이프하고, 빠진 쉼표와 닫는 괄호를 채운다. "
               "복구할 수 없을 만큼 잘린 항목은 제외한다. 설명 없이 <json> 태그 안에 JSON 배열 하나만 출력한다.",
        messages=[{"role": "user", "content": body}],
    )
    return "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")


def render(items, now, model):
    L = [
        f"# 보안 뉴스 데일리 — {now:%Y-%m-%d} ({WEEKDAYS[now.weekday()]})",
        "",
        f"> 생성: Claude `{model}` · 프롬프트 {PROMPT_VERSION} · 웹 검색으로 기사 선정 · {now:%H:%M} KST",
        ">",
        "> 기사 선정, 요약, 개념 설명은 모두 AI 출력이다. '검수' 칸은 사람이 링크를 직접 열어 채운다.",
        "",
    ]
    for i, a in enumerate(items, 1):
        theme = a.get("theme", "")
        title = a.get("title", "")
        L += [f"## {i}. [{theme}] {title}", ""]

        if title == "해당 없음":
            L += [f"- AI 메모: {a.get('reason', '')}", ""]
            continue

        summary = summary_lines(a)
        L += [
            f"- 매체: {a.get('source', '확인 불가')} / 게시일: {a.get('published', '확인 불가')}",
            f"- 링크: {a.get('url', '')}",
            f"- AI의 적합성 판단: {'보안 뉴스 맞음' if a.get('is_security_news') else '보안 뉴스 아님'} — {a.get('reason', '')}",
            "",
            "### 내 요약 (원문만 읽고, AI 요약을 보기 전에 작성)",
            "",
            "- ",
            "",
            "### AI 요약 (5줄 개조식)",
            "",
        ]
        if len(summary) != 5:
            L += [f"> ⚠ 요약이 {len(summary)}줄이다. 5줄 규칙을 어김.", ""]
        L += [f"{n}. {s}" for n, s in enumerate(summary, 1)]
        if PROMPT_VERSION == "v2":
            L += ["", "### 요약에 담지 못한 핵심 (AI 자기 점검)",
                  "> AI가 스스로 알고 있는 누락만 적힌다. 적히지 않은 누락은 내 요약과 비교해서 찾는다.", ""]
            om = a.get("omitted") or []
            L += [f"- {o}" for o in om] if om else ["- 없음"]
        L += ["", "### 관련 개념"]
        for c in a.get("concepts", []):
            L.append(f"- {concept_text(c)}")
        if PROMPT_VERSION == "v2":
            L += ["", "### 기술 학습 (AI 설명, 교재·논문으로 대조 필요)"]
            for t in a.get("tech_study", []) or []:
                head, body = tech_lines(t)
                L += ["", f"**{head}**", ""] + [x if x.startswith("- ") else f"{x}" for x in body]
            if not a.get("tech_study"):
                L.append("- 없음")
        L += ["", "### AI가 확인 불가로 표시한 것"]
        un = a.get("unverified") or []
        L += [f"- {u}" for u in un] if un else ["- 없음"]
        L += [
            "",
            "### 검수 (사람이 작성)",
            "",
            "- [ ] 링크를 열어 실제 기사이고 보안 뉴스임을 확인",
            "- [ ] 요약 5줄을 원문과 한 줄씩 대조",
            "- [ ] 내 요약과 AI 요약을 비교해 AI가 적지 않은 누락이 있는지 확인",
            "- 오류 유형: (누락 / 왜곡 / 원문에 없는 내용 / 없음)",
            "- 오류 내용:",
            "- AI가 '담지 못한 핵심'에 적지 않은 누락:",
            "- 판단: (채택 / 수정 / 거부)",
            "- 판단 이유:",
            "",
        ]
    return "\n".join(L)


# ---------------------------------------------------------------- Notion 저장
NOTION_VERSION = os.environ.get("NOTION_VERSION", "2022-06-28")


def _notion(method, path, token, body=None):
    req = urllib.request.Request(
        "https://api.notion.com/v1" + path,
        data=json.dumps(body).encode("utf-8") if body is not None else None,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Notion-Version": NOTION_VERSION,
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Notion {e.code}: {e.read().decode('utf-8', 'replace')[:300]}") from None


def clean_db_id(s):
    """데이터베이스 ID 또는 주소를 넣어도 32자리 ID만 뽑아낸다."""
    m = re.search(r"[0-9a-fA-F]{32}", s)
    if m:
        return m.group(0)
    m = re.search(r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}", s)
    return m.group(0).replace("-", "") if m else s.strip()


def _rt(text, link=None):
    t = {"content": str(text)[:1900]}
    if link:
        t["link"] = {"url": link}
    return [{"type": "text", "text": t}]


def _block(kind, text="", link=None):
    rich = _rt(text, link) if text else []
    inner = {"rich_text": rich}
    if kind == "to_do":
        inner["checked"] = False
    return {"object": "block", "type": kind, kind: inner}


def article_blocks(a):
    summary = summary_lines(a)
    url = a.get("url", "")
    verdict = "보안 뉴스 맞음" if a.get("is_security_news") else "보안 뉴스 아님"

    b = [_block("paragraph", f"프롬프트 {PROMPT_VERSION} · 매체: {a.get('source', '확인 불가')} / 게시일: {a.get('published', '확인 불가')}")]
    if url.startswith("http"):
        b.append(_block("paragraph", url, link=url))
    b += [
        _block("paragraph", f"AI의 적합성 판단: {verdict} — {a.get('reason', '')}"),
        _block("heading_3", "내 요약 (원문만 읽고, AI 요약을 보기 전에 작성)"),
        _block("paragraph"),
        _block("heading_3", "AI 요약 (5줄 개조식)"),
    ]
    if len(summary) != 5:
        b.append(_block("paragraph", f"⚠ 요약이 {len(summary)}줄이다. 5줄 규칙을 어김."))
    b += [_block("numbered_list_item", s) for s in summary]

    if PROMPT_VERSION == "v2":
        b.append(_block("heading_3", "요약에 담지 못한 핵심 (AI 자기 점검)"))
        b.append(_block("paragraph", "AI가 스스로 알고 있는 누락만 적힌다. 적히지 않은 누락은 내 요약과 비교해서 찾는다."))
        om = a.get("omitted") or []
        b += [_block("bulleted_list_item", o) for o in om] if om else [_block("bulleted_list_item", "없음")]

    b.append(_block("heading_3", "관련 개념"))
    for c in a.get("concepts", []):
        b.append(_block("bulleted_list_item", concept_text(c)))

    if PROMPT_VERSION == "v2":
        b.append(_block("heading_3", "기술 학습 (AI 설명, 교재·논문으로 대조 필요)"))
        for t in a.get("tech_study", []) or []:
            head, body = tech_lines(t)
            b.append(_block("paragraph", head))
            for x in body:
                b.append(_block("bulleted_list_item", x[2:]) if x.startswith("- ") else _block("paragraph", x))
        if not a.get("tech_study"):
            b.append(_block("bulleted_list_item", "없음"))
        b += [_block("paragraph", "내 정리 (위 기술을 내 말로 3문장 이내로 설명해 보기):"),
              _block("to_do", "기술 설명을 교재·논문·공식 문서 한 곳 이상과 대조")]

    b.append(_block("heading_3", "AI가 확인 불가로 표시한 것"))
    un = a.get("unverified") or []
    b += [_block("bulleted_list_item", u) for u in un] if un else [_block("bulleted_list_item", "없음")]

    b += [
        _block("heading_3", "검수 (사람이 작성)"),
        _block("to_do", "링크를 열어 실제 기사이고 보안 뉴스임을 확인"),
        _block("to_do", "요약 5줄을 원문과 한 줄씩 대조"),
        _block("to_do", "내 요약과 AI 요약을 비교해 AI가 적지 않은 누락이 있는지 확인"),
        _block("paragraph", "오류 유형: (누락 / 왜곡 / 원문에 없는 내용 / 없음)"),
        _block("paragraph", "오류 내용:"),
        _block("paragraph", "AI가 '담지 못한 핵심'에 적지 않은 누락:"),
        _block("paragraph", "판단: (채택 / 수정 / 거부)"),
        _block("paragraph", "판단 이유:"),
    ]
    return b


def push_to_notion(items, now, token, db_id):
    """기사 1건을 데이터베이스의 한 행(페이지)으로 저장한다.
    제목 열은 이름과 상관없이 자동 인식한다. '주제'(선택), '날짜'(날짜), '링크'(URL) 열이
    있으면 함께 채우고, 없으면 건너뛴다."""
    db_id = clean_db_id(db_id)
    schema = _notion("GET", f"/databases/{db_id}", token).get("properties", {})
    title_key = next((k for k, v in schema.items() if v.get("type") == "title"), None)
    if not title_key:
        raise RuntimeError("데이터베이스에 제목 열이 없습니다.")

    saved = 0
    for a in items:
        if a.get("title") in (None, "", "해당 없음"):
            continue
        props = {title_key: {"title": _rt(f"[{now:%m/%d}] {a['title']}")}}
        if a.get("theme") and schema.get("주제", {}).get("type") == "select":
            props["주제"] = {"select": {"name": str(a["theme"]).replace(",", " ")}}
        if schema.get("날짜", {}).get("type") == "date":
            props["날짜"] = {"date": {"start": f"{now:%Y-%m-%d}"}}
        if schema.get("링크", {}).get("type") == "url" and str(a.get("url", "")).startswith("http"):
            props["링크"] = {"url": a["url"]}
        _notion("POST", "/pages", token, {
            "parent": {"database_id": db_id},
            "properties": props,
            "children": article_blocks(a),
        })
        saved += 1
    return saved


def unique_path(now):
    """같은 날 두 번 실행해도 검수 내용을 덮어쓰지 않는다."""
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    p = OUT_DIR / f"{now:%Y-%m-%d}.md"
    if p.exists():
        p = OUT_DIR / f"{now:%Y-%m-%d}_{now:%H%M}.md"
    return p


def main():
    now = datetime.now(KST)

    if len(sys.argv) >= 3 and sys.argv[1] == "--from-json":
        items = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
    else:
        if not os.environ.get("ANTHROPIC_API_KEY"):
            sys.exit("ANTHROPIC_API_KEY 환경변수가 없습니다.")
        text = call_claude(now)
        try:
            items = extract_json(text)
        except Exception as e:
            # 실패한 실행은 저장 파일이 커밋되지 않으므로, 오류 위치 주변을 로그에 직접 찍어 둔다.
            print(f"::warning::JSON 파싱 실패({e}). 문법 교정을 한 번 시도한다.")
            pos = getattr(e, "pos", None)
            if pos is not None:
                m = re.search(r"<json>", text)
                off = (m.end() if m else 0) + pos
                print("오류 위치 주변:", repr(text[max(0, off - 150): off + 150]))
            try:
                items = extract_json(repair_json(text))
                print("문법 교정 성공")
            except Exception as e2:
                OUT_DIR.mkdir(parents=True, exist_ok=True)
                raw_path = OUT_DIR / f"{now:%Y-%m-%d}_raw_{now:%H%M}.txt"
                raw_path.write_text(text, encoding="utf-8")
                sys.exit(f"JSON 파싱 실패({e}) 후 교정도 실패({e2}). 원문 응답을 {raw_path} 에 저장했습니다.")

    path = unique_path(now)
    path.write_text(render(items, now, MODEL), encoding="utf-8")
    print(f"저장: {path}")

    # 노션 저장(선택). 실패해도 md 파일은 이미 저장되어 있으므로 경고만 남긴다.
    token = os.environ.get("NOTION_TOKEN")
    db_id = os.environ.get("NOTION_DATABASE_ID")
    if token and db_id:
        try:
            n = push_to_notion(items, now, token, db_id)
            print(f"Notion 저장 완료: {n}건")
        except Exception as e:
            print(f"::warning::Notion 저장 실패: {e}")


if __name__ == "__main__":
    main()

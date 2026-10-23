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

SYSTEM_PROMPT = """너는 산업보안 전공 학생을 위한 보안 뉴스 큐레이터이자 요약 보조다.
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
                max_tokens=6000,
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
    items = json.loads(body)
    if not isinstance(items, list):
        raise ValueError("JSON 최상위가 배열이 아닙니다.")
    return items


def render(items, now, model):
    L = [
        f"# 보안 뉴스 데일리 — {now:%Y-%m-%d} ({WEEKDAYS[now.weekday()]})",
        "",
        f"> 생성: Claude `{model}` · 웹 검색으로 기사 선정 · {now:%H:%M} KST",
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

        summary = [str(s) for s in a.get("summary", [])]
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
        L += ["", "### 관련 개념"]
        for c in a.get("concepts", []):
            L.append(f"- **{c.get('term', '')}** ({c.get('source', '')}): {c.get('explanation', '')}")
        L += ["", "### AI가 확인 불가로 표시한 것"]
        un = a.get("unverified") or []
        L += [f"- {u}" for u in un] if un else ["- 없음"]
        L += [
            "",
            "### 검수 (사람이 작성)",
            "",
            "- [ ] 링크를 열어 실제 기사이고 보안 뉴스임을 확인",
            "- [ ] 요약 5줄을 원문과 한 줄씩 대조",
            "- 오류 유형: (누락 / 왜곡 / 원문에 없는 내용 / 없음)",
            "- 오류 내용:",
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
    summary = [str(s) for s in a.get("summary", [])]
    url = a.get("url", "")
    verdict = "보안 뉴스 맞음" if a.get("is_security_news") else "보안 뉴스 아님"

    b = [_block("paragraph", f"매체: {a.get('source', '확인 불가')} / 게시일: {a.get('published', '확인 불가')}")]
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

    b.append(_block("heading_3", "관련 개념"))
    for c in a.get("concepts", []):
        b.append(_block("bulleted_list_item", f"{c.get('term', '')} ({c.get('source', '')}): {c.get('explanation', '')}"))

    b.append(_block("heading_3", "AI가 확인 불가로 표시한 것"))
    un = a.get("unverified") or []
    b += [_block("bulleted_list_item", u) for u in un] if un else [_block("bulleted_list_item", "없음")]

    b += [
        _block("heading_3", "검수 (사람이 작성)"),
        _block("to_do", "링크를 열어 실제 기사이고 보안 뉴스임을 확인"),
        _block("to_do", "요약 5줄을 원문과 한 줄씩 대조"),
        _block("paragraph", "오류 유형: (누락 / 왜곡 / 원문에 없는 내용 / 없음)"),
        _block("paragraph", "오류 내용:"),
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
        except Exception as e:  # 파싱 실패 시 원문을 남기고 실패 처리
            OUT_DIR.mkdir(parents=True, exist_ok=True)
            raw_path = OUT_DIR / f"{now:%Y-%m-%d}_raw_{now:%H%M}.txt"
            raw_path.write_text(text, encoding="utf-8")
            sys.exit(f"JSON 파싱 실패({e}). 원문 응답을 {raw_path} 에 저장했습니다.")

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

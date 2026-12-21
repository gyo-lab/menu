"""
주간식단표 자동 업데이트 스크립트

사용법
  python update_script.py           # 국회 홈페이지에서 이번 주·다음 주 식단표 중 없는 것을 받아 추가
  python update_script.py --local   # 저장소의 weekly_menu.pdf를 파싱해 추가 (수동 업로드용)

결과물
  weekly_menu.json             날짜(YYYY-MM-DD)별 식단 데이터. 여러 주를 함께 보관하므로
                               다음 주 식단표가 미리 올라와도 이번 주 메뉴가 사라지지 않는다.
  weekly-menu-YYYY-MM-DD.jpg   주마다 PDF 첫 페이지 이미지 (파일명은 그 주 월요일 날짜)
"""
import json
import os
import re
import sys
from datetime import date, datetime, timedelta, timezone

import pdfplumber

# ───────────────────────── 설정 ─────────────────────────
SITE = "https://assembly.go.kr"
LIST_URL = (
    f"{SITE}/portal/bbs/B0000054/list.do?pageIndex=1&menuNo=600100"
    "&sdate=&edate=&searchDtGbn=c0&pageUnit=10&cl1Cd=AN01"
)
PDF_PATH = "weekly_menu.pdf"
OUTPUT_PATH = "weekly_menu.json"
LEGACY_JPG = "weekly-menu.jpg"  # 예전 단일 이미지 (자동 정리됨)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
}

# 표 머리글에서 이 글자를 찾아 식당 열 위치를 정한다 (열 번호를 고정하지 않음)
RESTAURANTS = ["본관1식당", "회관1식당", "도서관식당", "박물관식당"]

WEEKDAYS = ["월요일", "화요일", "수요일", "목요일", "금요일", "토요일", "일요일"]
WEEKDAY_CHARS = "월화수목금토일"

# 이 식당들은 평일에 아침/점심/저녁 3줄, 나머지는 점심(위 두 줄 병합)/저녁
THREE_MEAL_RESTAURANTS = {"본관1식당", "회관1식당"}

KST = timezone(timedelta(hours=9))


# ───────────────────────── 크롤링 ─────────────────────────
def normalize_dates(text):
    """'2026년 12월 14일(월) ~ 12월 20일(일)', '2026-12-14~2026-12-20' 같은 표기를 '2026.12.14~12.20' 꼴로 맞춘다."""
    t = re.sub(r"\(\s*[월화수목금토일]\s*\)", "", text)        # (월) 같은 요일 제거
    t = re.sub(r"\s*년\s*|\s*월\s*", ".", t)                     # 년·월 → 점
    t = re.sub(r"(\d)\s*일", r"\1", t)                             # 14일 → 14
    t = re.sub(r"[－–—〜～∼]", "~", t)                               # 여러 물결·대시 → ~
    t = re.sub(r"(\d)\s*[-/]\s*(\d)", r"\1.\2", t)                   # 12-14, 12/14 → 12.14
    t = re.sub(r"(?<=\d)\s*\.\s*(?=\d)", ".", t)                     # '2026. 12. 14' → '2026.12.14'
    return t


def parse_title_range(title):
    """'주간식단표(2026. 11. 30. ~ 12. 6.)' 등 → (date(2026,11,30), date(2026,12,6))"""
    t = normalize_dates(title)
    m = re.search(r"(\d{4})\.(\d{1,2})\.(\d{1,2})\.?\s*~\s*(?:(\d{4})\.)?(\d{1,2})\.(\d{1,2})", t)
    if not m:
        return None
    y1, m1, d1, y2, m2, d2 = m.groups()
    try:
        start = date(int(y1), int(m1), int(d1))
        end_year = int(y2) if y2 else (start.year + 1 if int(m2) < start.month else start.year)
        end = date(end_year, int(m2), int(d2))
    except ValueError:
        return None
    if not (0 <= (end - start).days <= 13):
        return None
    return start, end


def find_posts(html):
    """게시판 목록에서 주간식단표 글들과 각 글의 PDF 첨부파일 주소를 찾는다."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    container = soup.select_one("div.board01.board-added tbody") or soup.select_one("div.board01 tbody")
    if not container:
        raise RuntimeError("게시판 목록을 찾지 못했습니다. 사이트 구조가 바뀌었는지 확인하세요.")

    posts = {}
    for row in container.find_all("tr", recursive=False):
        subject = row.select_one("a.board_subject")
        if not subject:
            continue
        title = " ".join(subject.get_text().split())
        if "주간식단표" not in title:
            continue
        week = parse_title_range(title)
        if not week or week[0] in posts:
            continue

        # 다운로드 링크 중 PDF만 (HWP 제외). 모바일용 중복 링크는 한 번만.
        pdfs, seen = [], set()
        for a in row.find_all("a", onclick=True):
            m = re.search(r"gfn_atchFileDownload\(\s*'([^']*)'\s*,\s*'([^']*)'\s*,\s*'([^']*)'\s*,\s*'([^']*)'", a["onclick"])
            if not m:
                continue
            label = " ".join((a.get("title") or a.get_text()).split()).lower()
            key = (m.group(3), m.group(4))
            if ".pdf" in label and key not in seen:
                seen.add(key)
                _, menu_no, file_id, file_sn = m.groups()
                pdfs.append(f"{SITE}/portal/cmmn/file/fileDown.do?menuNo={menu_no}&atchFileId={file_id}&fileSn={file_sn}")
        if pdfs:
            posts[week[0]] = {"title": title, "start": week[0], "end": week[1], "pdf_urls": pdfs}

    return sorted(posts.values(), key=lambda p: p["start"])


def crawl(store, today):
    """이번 주와 앞으로의 주 식단표 중 아직 없는 것만 받아서 store에 추가한다."""
    import requests

    session = requests.Session()
    session.headers.update(HEADERS)
    res = session.get(LIST_URL, timeout=20)
    res.raise_for_status()

    targets = [p for p in find_posts(res.text) if p["end"] >= today]
    if not targets:
        print("이번 주 이후의 식단표 글이 아직 없습니다.")
        return 0

    added = 0
    for post in targets:
        if post["start"].isoformat() in store["weeks"]:
            print(f"이미 있음: {post['title']}")
            continue
        print(f"새 식단표: {post['title']} (PDF {len(post['pdf_urls'])}개)")

        # PDF가 여러 개면 식단표 표가 제대로 읽히는 첫 번째 파일을 쓴다
        tmp = "weekly_menu_download.tmp.pdf"
        for url in post["pdf_urls"]:
            r = session.get(url, timeout=30, headers={"Referer": LIST_URL})
            if r.status_code != 200 or not r.content.startswith(b"%PDF"):
                print(f"! PDF 다운로드 실패: {url} (HTTP {r.status_code})")
                continue
            with open(tmp, "wb") as f:
                f.write(r.content)
            try:
                add_week(store, tmp, (post["start"], post["end"]))
            except Exception as e:
                print(f"! 식단표로 읽을 수 없는 PDF라 건너뜀: {e}")
                continue
            finally:
                if os.path.exists(tmp):
                    os.remove(tmp)
            print(f"PDF 다운로드 완료: {url}")
            added += 1
            break
        else:
            raise RuntimeError(f"식단표 PDF를 받지 못했습니다: {post['title']}")
    return added


# ───────────────────────── 여러 주 보관 ─────────────────────────
def load_store():
    """weekly_menu.json을 읽는다. 예전 형식(한 주만 있는 파일)도 변환해서 읽는다."""
    try:
        with open(OUTPUT_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        data = {}

    weeks = data.get("weeks")
    days = data.get("days") if isinstance(data.get("days"), dict) else {}
    if weeks is None:
        weeks = {}
        old = data.get("week")
        if old and days:
            image = f"weekly-menu-{old['start']}.jpg"
            if os.path.exists(LEGACY_JPG):
                os.replace(LEGACY_JPG, image)
            weeks[old["start"]] = {"start": old["start"], "end": old["end"],
                                   "image": image if os.path.exists(image) else ""}
        else:
            days = {}  # 아주 예전 형식(요일 이름 키)은 버린다
    return {"weeks": weeks, "days": days, "migrated": "weeks" not in data}


def add_week(store, pdf_path, fallback_range=None):
    """PDF 한 주를 파싱해 store에 넣고, 그 주의 이미지를 저장한다. 같은 주가 있으면 교체한다."""
    data = parse_pdf(pdf_path, fallback_range)
    start, end = data["week"]["start"], data["week"]["end"]

    for key in [k for k in store["days"] if start <= k <= end]:
        del store["days"][key]
    store["days"].update(data["days"])

    image = f"weekly-menu-{start}.jpg"
    convert_pdf_to_jpg(pdf_path, image)
    store["weeks"][start] = {"start": start, "end": end, "image": image}
    print(f"식단 추가: {start} ~ {end}")


def prune(store, today):
    """끝난 지 일주일이 넘은 주는 지운다 (지난주까지는 남겨둠)."""
    cutoff = (today - timedelta(days=7)).isoformat()
    removed = 0
    for start, week in list(store["weeks"].items()):
        if week["end"] < cutoff:
            for key in [k for k in store["days"] if start <= k <= week["end"]]:
                del store["days"][key]
            if week.get("image") and os.path.exists(week["image"]):
                os.remove(week["image"])
            del store["weeks"][start]
            print(f"오래된 식단 삭제: {start} ~ {week['end']}")
            removed += 1
    return removed


def save_store(store):
    data = {
        "updated_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"),
        "weeks": dict(sorted(store["weeks"].items())),
        "days": dict(sorted(store["days"].items())),
    }
    with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    print(f"JSON 저장 완료: {OUTPUT_PATH} (보관 중인 주: {', '.join(data['weeks'])})")


# ───────────────────────── PDF 파싱 ─────────────────────────
def squash(text):
    return re.sub(r"\s+", "", text or "")


def clean_menu_text(text):
    """줄바꿈 → 쉼표, 공백 제거, kcal은 괄호로 뒤에 붙인다."""
    if not text:
        return ""
    items, kcal = [], ""
    for item in re.split(r"[\n/]", text.strip()):
        item = squash(item)
        if not item:
            continue
        if "kcal" in item.lower():
            kcal = f"({item})"
        else:
            items.append(item)
    return ", ".join(items) + (f" {kcal}" if kcal else "")


HOLIDAY_RE = re.compile(r"공휴일|연휴|휴무|휴관|\(\d{1,2}\.\d{1,2}\)|\(\d{1,2}\.\d{1,2}~")


# 칸에 공휴일 이름만 짧게 적힌 경우 (메뉴 이름과 헷갈리지 않게 짧은 칸에만 적용)
HOLIDAY_NAMES = re.compile(r"성탄절|크리스마스|신정|설날|추석|삼일절|어린이날|현충일|광복절|개천절|한글날|"
                           r"석가탄신일|부처님오신날|대체공휴일|선거일|임시공휴일")


def is_holiday_text(text):
    t = squash(text)
    if not t or "kcal" in t.lower():
        return False
    if HOLIDAY_RE.search(t):
        return True
    return len(t) <= 12 and not re.search(r"[/&,]", t) and bool(HOLIDAY_NAMES.search(t))


def is_closed_text(text):
    return "영업을하지않습니다" in squash(text)


def read_week_range(page):
    """머리글 '2026. 11. 30. ~ 2026. 12. 6.' 에서 주 시작/끝 날짜를 읽는다."""
    # 글씨를 진하게 보이려고 같은 글자를 겹쳐 찍은 PDF가 있어 글꼴·색이 달라도 겹친 글자는 하나로 합친다
    text = page.dedupe_chars(tolerance=1, extra_attrs=[]).extract_text() or ""
    # 글자마다 띄어 쓴 머리글('2 0 2 6 . 1 2 . 1 4 .')도 읽도록 공백을 지운 버전도 시도
    return parse_title_range(text) or parse_title_range(re.sub(r"\s+", "", text))


def find_restaurant_columns(table):
    cols = {}
    for row in table[:3]:
        for i, cell in enumerate(row):
            name = squash(cell)
            for r in RESTAURANTS:
                if r in name and r not in cols:
                    cols[r] = i
    missing = [r for r in RESTAURANTS if r not in cols]
    if missing:
        raise ValueError(f"표에서 식당 열을 찾지 못했습니다: {missing}")
    return {r: cols[r] for r in RESTAURANTS}  # 화면에 보일 순서 고정


def split_day_blocks(table):
    """맨 왼쪽 열에 '11.30(월)', '2(수)' 같은 글자가 있는 행부터 다음 요일 전까지를 하루로 묶는다."""
    blocks, current = [], None
    for row in table:
        label = squash(row[0])
        m = re.search(r"\(([월화수목금토일])\)", label)
        if m:
            current = {"weekday_idx": WEEKDAY_CHARS.index(m.group(1)), "rows": [row]}
            blocks.append(current)
        elif current is not None:
            current["rows"].append(row)
    return blocks


def cell(rows, r, c):
    return rows[r][c] if r < len(rows) and c < len(rows[r]) and rows[r][c] else ""


def parse_day(block, cols):
    rows = block["rows"]
    weekend = block["weekday_idx"] >= 5

    # 공휴일: 그 날 첫 행에 '대체공휴일(10.5)', '추석연휴' 같은 글자가 있는지
    # 가장 자세한 표기를 쓴다 (예: '성탄절'보다 '성탄절(12.25)')
    holiday = max((squash(c) for c in rows[0][1:] if is_holiday_text(c)), key=len, default="")

    meals = {}
    for name, c in cols.items():
        if holiday or weekend:
            # 주말·공휴일은 한 끼만. 그날 칸 중 공휴일 이름·휴무 문구가 아닌 진짜 메뉴를 찾는다.
            # (성탄절처럼 '성탄절 / 메뉴 / 영업을 하지 않습니다' 세 줄로 나온 경우 대비)
            cells = [cell(rows, r, c) for r in range(len(rows))]
            menus = [x for x in cells if squash(x) and not is_holiday_text(x) and not is_closed_text(x)]
            if menus:
                lunch = next((x for x in menus if "kcal" in x.lower()), menus[0])
            else:
                lunch = next((x for x in cells if is_closed_text(x)), "")
            meals[name] = {"아침": "", "점심": clean_menu_text(lunch), "저녁": ""}
        elif name in THREE_MEAL_RESTAURANTS:
            meals[name] = {
                "아침": clean_menu_text(cell(rows, 0, c)),
                "점심": clean_menu_text(cell(rows, 1, c)),
                "저녁": clean_menu_text(cell(rows, 2, c)),
            }
        else:
            meals[name] = {
                "아침": "",
                "점심": clean_menu_text(cell(rows, 0, c)),
                "저녁": clean_menu_text(cell(rows, 2, c)),
            }
    return holiday, meals


def week_from_table(blocks, today=None):
    """표 맨 왼쪽 '12.14(월)' 같은 칸에서 그 주 월요일을 계산한다."""
    today = today or datetime.now(KST).date()
    for block in blocks:
        m = re.search(r"(\d{1,2})\.(\d{1,2})", normalize_dates(squash(block["rows"][0][0])))
        if not m:
            continue
        month, day = int(m.group(1)), int(m.group(2))
        # 연도는 오늘과 가장 가까운 쪽으로 (12월에 1월 식단을 읽는 경우 대비)
        candidates = []
        for y in (today.year - 1, today.year, today.year + 1):
            try:
                candidates.append(date(y, month, day))
            except ValueError:
                pass
        if not candidates:
            continue
        d = min(candidates, key=lambda c: abs((c - today).days))
        start = d - timedelta(days=block["weekday_idx"])
        return start, start + timedelta(days=6)
    return None


def parse_pdf(pdf_path, fallback_range=None):
    with pdfplumber.open(pdf_path) as pdf:
        page = pdf.pages[0]
        header_range = read_week_range(page)
        table = page.extract_table()
    if not table:
        raise ValueError("PDF에서 표를 찾지 못했습니다.")

    cols = find_restaurant_columns(table)
    blocks = split_day_blocks(table)
    if len(blocks) < 5:
        raise ValueError(f"요일 구간이 {len(blocks)}개만 발견되었습니다.")

    week = header_range or fallback_range or week_from_table(blocks)
    if not week:
        raise ValueError("PDF 머리글, 게시글 제목, 표 어디에서도 날짜를 찾지 못했습니다.")
    if not header_range:
        print(f"! PDF 머리글에서 날짜를 못 읽어 {'게시글 제목' if fallback_range else '표의 날짜 칸'}의 날짜를 씁니다.")
    start, end = week

    days = {}
    for block in blocks:
        d = start + timedelta(days=block["weekday_idx"])
        holiday, meals = parse_day(block, cols)
        days[d.isoformat()] = {
            "weekday": WEEKDAYS[block["weekday_idx"]],
            "holiday": holiday,
            "restaurants": meals,
        }
    return {
        "week": {"start": start.isoformat(), "end": end.isoformat()},
        "updated_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"),
        "days": days,
    }


def convert_pdf_to_jpg(pdf_path, jpg_path):
    from pdf2image import convert_from_path

    images = convert_from_path(pdf_path, dpi=150)
    if images:
        images[0].save(jpg_path, "JPEG", quality=90)
        print(f"JPG 저장 완료: {jpg_path}")


def main():
    today = datetime.now(KST).date()
    store = load_store()

    if "--local" in sys.argv:
        if not os.path.exists(PDF_PATH):
            sys.exit(f"PDF 파일이 없습니다: {PDF_PATH}")
        add_week(store, PDF_PATH)
        changed = 1
    else:
        changed = crawl(store, today)

    changed += prune(store, today)
    if store.pop("migrated", False):  # 예전 형식 파일은 새 형식으로 꼭 다시 저장
        changed += 1

    if os.path.exists(LEGACY_JPG):  # 예전 단일 이미지 파일 정리
        os.remove(LEGACY_JPG)
        changed += 1

    if changed:
        save_store(store)
    else:
        print("변경 사항이 없습니다.")


if __name__ == "__main__":
    main()

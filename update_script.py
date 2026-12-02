"""
주간식단표 자동 업데이트 스크립트

사용법
  python update_script.py           # 국회 홈페이지에서 최신 식단표 PDF를 받아 파싱
  python update_script.py --local   # 저장소의 weekly_menu.pdf를 그대로 파싱 (수동 업로드용)

결과물
  weekly_menu.json  날짜(YYYY-MM-DD)별 식단 데이터
  weekly-menu.jpg   PDF 첫 페이지 이미지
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
JPG_SAVE_PATH = "weekly-menu.jpg"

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
def parse_title_range(title):
    """'주간식단표(2026. 11. 30. ~ 12. 6.)' → (date(2026,11,30), date(2026,12,6))"""
    m = re.search(r"(\d{4})\.\s*(\d{1,2})\.\s*(\d{1,2})\.?\s*~\s*(?:(\d{4})\.\s*)?(\d{1,2})\.\s*(\d{1,2})", title)
    if not m:
        return None
    y1, m1, d1, y2, m2, d2 = m.groups()
    start = date(int(y1), int(m1), int(d1))
    end_year = int(y2) if y2 else (start.year + 1 if int(m2) < start.month else start.year)
    return start, date(end_year, int(m2), int(d2))


def find_latest_post(html):
    """게시판 목록에서 가장 최근 주간식단표 글과 PDF 첨부파일 목록을 찾는다."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    container = soup.select_one("div.board01.board-added tbody") or soup.select_one("div.board01 tbody")
    if not container:
        raise RuntimeError("게시판 목록을 찾지 못했습니다. 사이트 구조가 바뀌었는지 확인하세요.")

    posts = []
    for row in container.find_all("tr", recursive=False):
        subject = row.select_one("a.board_subject")
        if not subject:
            continue
        title = " ".join(subject.get_text().split())
        if "주간식단표" not in title:
            continue
        week = parse_title_range(title)
        if not week:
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
            posts.append({"title": title, "start": week[0], "end": week[1], "pdf_urls": pdfs})

    if not posts:
        raise RuntimeError("PDF가 첨부된 주간식단표 글을 찾지 못했습니다.")
    return max(posts, key=lambda p: p["start"])


def download_latest_pdf():
    import requests

    session = requests.Session()
    session.headers.update(HEADERS)
    res = session.get(LIST_URL, timeout=20)
    res.raise_for_status()
    post = find_latest_post(res.text)
    print(f"최신 글: {post['title']} (PDF {len(post['pdf_urls'])}개)")

    # 이미 같은 주 데이터가 있으면 건너뛴다
    current = load_existing_week()
    if current == post["start"].isoformat():
        print("이미 최신 식단입니다. 업데이트를 건너뜁니다.")
        return False

    # PDF가 여러 개면 식단표 표가 제대로 읽히는 첫 번째 파일을 쓴다
    for url in post["pdf_urls"]:
        r = session.get(url, timeout=30, headers={"Referer": LIST_URL})
        if r.status_code != 200 or not r.content.startswith(b"%PDF"):
            print(f"! PDF 다운로드 실패: {url} (HTTP {r.status_code})")
            continue
        tmp = PDF_PATH + ".tmp"
        with open(tmp, "wb") as f:
            f.write(r.content)
        try:
            parse_pdf(tmp)
        except Exception as e:
            print(f"! 식단표로 읽을 수 없는 PDF라 건너뜀: {e}")
            os.remove(tmp)
            continue
        os.replace(tmp, PDF_PATH)
        print(f"PDF 다운로드 완료: {url}")
        return True
    raise RuntimeError("식단표 PDF를 받지 못했습니다.")


def load_existing_week():
    try:
        with open(OUTPUT_PATH, encoding="utf-8") as f:
            return json.load(f).get("week", {}).get("start")
    except Exception:
        return None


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


def is_holiday_text(text):
    t = squash(text)
    return bool(t) and bool(HOLIDAY_RE.search(t)) and "kcal" not in t


def read_week_range(page):
    """머리글 '2026. 11. 30. ~ 2026. 12. 6.' 에서 주 시작/끝 날짜를 읽는다."""
    text = page.dedupe_chars().extract_text() or ""
    rng = parse_title_range(text)
    if not rng:
        raise ValueError("PDF 머리글에서 날짜 범위를 찾지 못했습니다.")
    return rng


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
    holiday = next((squash(c) for c in rows[0][1:] if is_holiday_text(c)), "")

    meals = {}
    for name, c in cols.items():
        if holiday or weekend:
            # 주말·공휴일은 점심 한 끼만 (영업하는 식당만 메뉴가 있음)
            lunch = cell(rows, 0, c)
            if is_holiday_text(lunch):
                lunch = ""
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


def parse_pdf(pdf_path):
    with pdfplumber.open(pdf_path) as pdf:
        page = pdf.pages[0]
        start, end = read_week_range(page)
        table = page.extract_table()
    if not table:
        raise ValueError("PDF에서 표를 찾지 못했습니다.")

    cols = find_restaurant_columns(table)
    blocks = split_day_blocks(table)
    if len(blocks) < 5:
        raise ValueError(f"요일 구간이 {len(blocks)}개만 발견되었습니다.")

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


def convert_pdf_to_jpg():
    from pdf2image import convert_from_path

    images = convert_from_path(PDF_PATH, dpi=150)
    if images:
        images[0].save(JPG_SAVE_PATH, "JPEG", quality=90)
        print(f"JPG 저장 완료: {JPG_SAVE_PATH}")


def main():
    local = "--local" in sys.argv
    if not local:
        if not download_latest_pdf():
            return
    elif not os.path.exists(PDF_PATH):
        sys.exit(f"PDF 파일이 없습니다: {PDF_PATH}")

    data = parse_pdf(PDF_PATH)
    with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    print(f"JSON 저장 완료: {OUTPUT_PATH} ({data['week']['start']} ~ {data['week']['end']})")
    convert_pdf_to_jpg()


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""子どものイベントを複数の区の公式サイトから集めて、一覧ページ(index.html)に埋め込む。

使い方:
    pip install requests beautifulsoup4
    python collect.py
結果: events.json と docs/index.html(スマホで開く用)ができます。
読んだページは cache/ に保存し、20時間以内の再実行ではイベントのページを読み直しません。
全部読み直したいときは python collect.py --fresh
"""
import datetime as dt
import hashlib
import json
import re
import sys
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

UA = {"User-Agent": "kids-event-collector/0.3 (personal use)"}
WAIT = 0.7          # 同じサイトに続けてアクセスするときの間隔(秒)。相手のサーバーに負担をかけないため
CACHE = Path("cache")
CACHE_HOURS = 20    # イベントのページは、この時間内に読んだものを使い回す(カレンダーの表は毎回読み直す)
FRESH = "--fresh" in sys.argv  # python collect.py --fresh で、使い回さずに全部読み直す
TODAY = dt.date.today()

# ---- 収集元の設定。区を増やすときはここに足す ----
SOURCES = [
    {   # 中央区の児童館(「開催日時:」などのラベル形式)
        "ward": "中央区",
        "index": "https://www.city.chuo.lg.jp/kosodate/kosodate/shien/jidoukan/index.html",
        "match": lambda name, href: name.endswith("児童館") and name != "児童館" and ("jidoukan" in href or "jidokan" in href),
        # 各児童館・きらら中央のイベントを2か月分まとめて載せているページ(児童館ページ本体はPDFのおたよりだけ)
        "seeds": ["https://www.city.chuo.lg.jp/a0025/kosodate/kosodate/shien/akachantengoku/akachantengokuevent.html"],
        # このページは乳幼児向けの行事なので、対象が書かれていないものは「2歳OK」にする(4歳は未確認)
        "default_target": ("乳幼児親子向け(年齢は元ページで確認)", 1, 0),
    },
    {   # 江東区のイベントカレンダー(区主催の全イベント。子育て・文化・環境の分だけ拾い、子ども向けに絞る)
        "ward": "江東区",
        "calendar": "https://www.city.koto.lg.jp/cgi-bin/event_cal_multi/calendar.cgi?year={y}&month={m}&day=1&current_month_flg=0",
        "months": 3,  # 今月から何か月先まで見るか
        "genres": ("子育て・教育", "文化・観光", "環境・まちづくり"),
        "kids_only": True,
        # カレンダーが読めなかったときの保険(確認できたイベントページ)
        "seeds": [
            "https://www.city.koto.lg.jp/281000/senda0812.html",
            "https://www.city.koto.lg.jp/281000/onagigawa0812.html",
            "https://www.city.koto.lg.jp/281000/shiohama081222.html",
            "https://www.city.koto.lg.jp/281000/higashisuna0811.html",
            "https://www.city.koto.lg.jp/281000/event/xmas2026.html",
        ],
    },
    {   # 中央区の主なまつり(子どもフェスティバル、雪まつり、大江戸まつり盆おどり、観光商業まつりなど)
        "ward": "中央区", "name": "中央区の主なまつり",
        "index": "https://www.city.chuo.lg.jp/bunkakankou/kankoujouhou/event/index.html",
        "match": lambda name, href: "/kankoujouhou/event/" in href and not href.endswith("/event/index.html") and len(name) > 3,
    },
    {   # 中央区のイベントカレンダー(区主催の全イベント。各イベントのアイコンがジャンル名)
        "ward": "中央区",
        "calendar": "https://www.city.chuo.lg.jp/cgi-bin/event_cal_multi/calendar.cgi?type=2&year={y}&month={m}",
        "months": 3,
        "genres": ("子育て", "文化", "スポーツ", "講習", "その他"),  # 「健康」(健診・介護など)は除く
        "kids_only": True,
    },
    {   # 港区のイベントカレンダー(ジャンル表示がないので、全イベントを読んで子ども向けだけ残す)
        "ward": "港区",
        "calendar": "https://www.city.minato.tokyo.jp/cgi-bin/event_cal_multi/calendar.cgi?type=2&year={y}&month={m}",
        "months": 3,
        "kids_only": True,
        "strict": True,  # 対象が書かれていないイベントは、題名が子ども向けのときだけ残す
    },
    {   # 千代田区のイベントカレンダー(同上)
        "ward": "千代田区",
        "calendar": "https://www.city.chiyoda.lg.jp/cgi-bin/event_cal_multi/calendar.cgi?type=2&year={y}&month={m}",
        "months": 3,
        "kids_only": True,
        "strict": True,
    },
    {   # 文京区(後楽園・春日・本駒込など。半蔵門線・大江戸線で20分前後)
        "ward": "文京区",
        "calendar": "https://www.city.bunkyo.lg.jp/cgi-bin/event_cal_multi/calendar.cgi?type=2&year={y}&month={m}",
        "months": 3, "kids_only": True, "strict": True,
    },
    {   # 目黒区(中目黒・祐天寺など。日比谷線で20分前後)
        "ward": "目黒区",
        "calendar": "https://www.city.meguro.tokyo.jp/cgi-bin/event_cal_multi/calendar.cgi?type=2&year={y}&month={m}",
        "months": 3, "kids_only": True, "strict": True,
    },
    {   # 江戸川区(葛西・西葛西など。東西線で15分前後)
        "ward": "江戸川区",
        "calendar": "https://www.city.edogawa.tokyo.jp/cgi-bin/event_cal_multi/calendar.cgi?type=2&year={y}&month={m}",
        "months": 3, "kids_only": True, "strict": True,
    },
    # ほかの区も、多くは同じ仕組みのイベントカレンダー(calendar.cgi)なので、同じ形で足せます。
    # (台東・墨田・渋谷・新宿・品川・足立は仕組みが違い、荒川は一覧にイベントのリンクがないため未対応)

    # ---- 区以外の施設。一覧ページの「カード」(題名と日付)から直接読む ----
    {   # 科学技術館(北の丸公園。工作・実験ショーなど)
        "ward": "千代田区", "name": "科学技術館", "place": "科学技術館(北の丸公園)",
        "cards": "https://www.jsf.or.jp/", "link": r"jsf\.or\.jp/event/",
        "all_family": True,  # ここのイベントは全部、子連れ向けとして扱う
    },
    {   # 日本科学未来館(お台場。2027年4月まで休館中で、館外イベントが中心)
        "ward": "江東区", "name": "日本科学未来館", "place": "日本科学未来館",
        # 一覧はページ上で組み立てられるので、元になっているデータ(年ごとのJSON)を読む
        "json": "https://www.miraikan.jst.go.jp/events/_assets/json/{y}/ja.json",
        "all_family": True, "ng": r"鹿児島|大阪|京都|名古屋|福岡|北海道|【.{1,6}開催",
    },
    {   # 東京スカイツリー(季節のイベント)
        "ward": "墨田区", "name": "東京スカイツリー", "place": "東京スカイツリー",
        "cards": "https://www.tokyo-skytree.jp/event/", "link": r"tokyo-skytree\.jp/(?:event|lp)/.+",
        "all_family": True,
    },
    {   # アーバンドック ららぽーと豊洲(週末のショー・ワークショップなど。セールやキャンペーンは除く)
        "ward": "江東区", "name": "ららぽーと豊洲", "place": "アーバンドック ららぽーと豊洲",
        "cards": "https://mitsui-shopping-park.com/lalaport/toyosu/event/", "link": r"/lalaport/toyosu/event/\d+\.html",
    },
    # ---- 動物園・水族館(東京ズーネットのお知らせのうち「イベント」の印が付いたもの) ----
    {
        "ward": "台東区", "name": "上野動物園", "place": "上野動物園",
        "cards": "https://www.tokyo-zoo.net/ueno/news/", "link": r"tokyo-zoo\.net/ueno/news/\d+/",
        "news": r"イベント", "all_family": True, "ng": r"シンポジウム|講演|パネル展|会議|募集!?\s*\(\s*締切",
    },
    {
        "ward": "江戸川区", "name": "葛西臨海水族園", "place": "葛西臨海水族園",
        "cards": "https://www.tokyo-zoo.net/kasai/news/", "link": r"tokyo-zoo\.net/kasai/news/\d+/",
        "news": r"イベント", "all_family": True, "ng": r"中学生・高校生を募集|シンポジウム|講演|パネル展|会議|募集!?\s*\(\s*締切",
    },
    # ---- 博物館 ----
    {   # 地下鉄博物館(葛西。東西線で茅場町から15分)
        "ward": "江戸川区", "name": "地下鉄博物館", "place": "地下鉄博物館(葛西)",
        "cards": "https://www.chikahaku.jp/", "link": r"chikahaku\.jp/event/20\d\d/", "all_family": True,
    },
    # ---- 親子コンサート・劇場(江東区文化コミュニティ財団:ティアラこうとう・文化センターなど) ----
    {
        "ward": "江東区", "name": "江東区の文化センター・劇場", "place": "江東区の文化センター",
        "cards": "https://www.kcf.or.jp/event/?mode=res&stt={stt}&end={end}&word={word}&type=%E5%85%AC%E6%BC%94,%E3%82%A4%E3%83%99%E3%83%B3%E3%83%88,",
        "words": ["親子", "0歳", "こども", "子ども", "キッズ", "ファミリー", "人形劇", "絵本"],
        "link": r"kcf\.or\.jp/[a-z]+/event/detail/\?id=\d+",
        "venue": r"\(\s*(?:月|火|水|木|金|土|日|祝)\s*\)\s*(?:\(\s*(?:月|火|水|木|金|土|日|祝)\s*\)\s*)*([^\d(]{2,40}?)\s*(?:\d{4}|$)",
    },
    # ---- まつり・商店街(江東おでかけ情報局:富岡八幡宮・亀戸・門前仲町・豊洲などの催し) ----
    {
        "ward": "江東区", "name": "江東おでかけ情報局", "place": "江東区内(詳しくは元ページ)",
        "cards": ["https://koto-kanko.jp/event/", "https://koto-kanko.jp/event/?page=2"],
        "link": r"koto-kanko\.jp/event/detail\.php\?eid=\d+",
    },
    {   # 都立公園・庭園(東京都公園協会)。近くの公園だけ残す
        "ward": "都立公園", "name": "都立公園", "place": "",
        "cards": "https://www.tokyo-park.or.jp/event_search/index.html?pagemax=50", "link": r"/event_search/(?!index)[^/]+\.html$",
        "parks": ("浜離宮", "旧芝離宮", "清澄庭園", "日比谷公園", "芝公園", "木場公園", "猿江", "葛西臨海", "夢の島",
                  "亀戸中央", "向島百花園", "旧岩崎邸", "小石川後楽園", "六義園", "東白鬚", "汐入", "青山公園",
                  "代々木公園", "戸山公園", "東京臨海広域防災", "大島小松川", "上野恩賜", "隅田公園"),
    },
]

# 図書館のおはなし会のように「毎週◯曜日」で続く催しは、ここに書くと向こう4週間分の日付に展開されます。
# weekdays は 月=0 〜 日=6。nth を付けると「第1・3土曜日」のように第◯週だけに絞れます。
# 出典: 中央区立図書館「おはなしかい」ページと月刊カレンダー(2026年11月確認)。日時は変わることがあります。
LIB_URL = "https://www.library.city.chuo.tokyo.jp/kidscontents?0&pid=4017"


def lib(name, label, weekdays, time, place, target, a2, a4, nth=None):
    r = {"title": f"{name}図書館 {label}", "weekdays": weekdays, "time": time, "place": place,
         "ward": "中央区", "target": target, "a2": a2, "a4": a4, "na": 0,
         "apply": "元ページで確認", "url": LIB_URL}
    if nth:
        r["nth"] = nth
    return r


RECURRING = [
    # 京橋(火=1 水=2 土=5)
    lib("京橋", "赤ちゃんおはなし会", [5], "11:00から11:20", "京橋図書館 2階おはなしのへや", "0〜2歳くらい", 1, 0),
    lib("京橋", "3歳からのおはなし会", [1], "15:30から16:00", "京橋図書館 2階おはなしのへや", "3歳くらいから", 0, 1),
    # 日本橋
    lib("日本橋", "0〜2歳おはなし会", [2], "11:00から11:20", "日本橋図書館 6階 図書館ホール", "0〜2歳くらい", 1, 0),
    lib("日本橋", "3〜5歳おはなし会", [2], "15:30から16:00", "日本橋図書館 6階 おはなしの部屋", "3〜5歳くらい", 0, 1),
    lib("日本橋", "読み聞かせボランティアのおはなし会", [5], "11:00から11:30", "日本橋図書館 6階 おはなしの部屋", "年齢問わず", 1, 1, nth=[1, 3]),
    lib("日本橋", "3歳からのおはなし会", [5], "14:00から14:30", "日本橋図書館 6階 おはなしの部屋", "3歳くらいから", 0, 1),
    # 月島(会場は月島区民センター)
    lib("月島", "0〜2歳おはなし会", [2], "14:30から15:00", "月島区民センター5階 託児室(日により変更あり)", "0〜2歳", 1, 0),
    lib("月島", "3歳以上おはなし会", [2], "15:30から16:00", "月島区民センター5階 託児室(日により変更あり)", "3歳以上", 0, 1),
    lib("月島", "読み聞かせボランティアのおはなし会", [5], "14:00から14:30", "月島区民センター5階 託児室(日により変更あり)", "年齢問わず", 1, 1),
    # 晴海
    lib("晴海", "赤ちゃん向けおはなし会", [1], "11:00から11:20", "晴海図書館", "赤ちゃん向け", 1, 0),
]

START = ("開催日時", "開催日", "日時")
KEY = {"内容": "body", "対象者": "target", "対象": "target", "場所": "place",
       "会場": "place", "申込": "apply", "申し込み": "apply"}
LABEL = re.compile(r"^(開催日時|開催日|日時|内容|対象者|対象|場所|会場|申込|申し込み)\s*:\s*(.*)$")
HEAD = ("日時", "開催日時", "開催日", "開催日詳細", "場所", "会場", "開催場所", "対象・定員", "対象", "対象者",
        "内容", "イベント詳細", "定員", "費用", "費用・料金", "申込方法", "申込み", "申し込み", "申込・予約", "締切り",
        "申込期限", "講師", "住所", "主催", "問合せ",
        "お問い合わせ先", "問い合わせ先", "ホームページ", "その他")
WHEN = ("日時", "開催日時", "開催日")  # 1行に1回分の日付が書かれる見出し(上から順に使う)
DATE = re.compile(r"(?:(\d{4})年)?\s*(\d{1,2})月\s*(\d{1,2})日")

# ---- 子ども向けかどうか・2歳/4歳が参加できるかの判定 ----
# 2歳・4歳では参加できない、または大人向けとわかる言い方
NG = re.compile(r"(?:小学|中学|高校)生?以上|(?<!\d)(?:1[3-9]|[2-9]\d)歳以上|高齢|シニア|介護|認知症|成人|大人向け|事業者|経営|就職|求職|"
                r"講演|シンポジウム|セミナー|オンライン|(?<!子育て)講座「|親なきあと|代の(?:女性|男性|方)")
# 題名に子ども向けの言葉があるか
KID_TITLE = re.compile(r"子ども|こども|子供|親子|キッズ|ファミリー|赤ちゃん|あかちゃん|乳幼児|幼児|児童館|おはなし|お話し会|絵本|えほん|ベビー|パパ|ママ|リトミック|子育てひろば")
# 対象欄に子どもが入っているか
KID_TARGET = re.compile(r"乳幼児|未就学|就学前|幼児|親子|赤ちゃん|(?<!\d)[0-5]\s*歳|子ども|こども|お子さん|年少|年中")
# 対象が保護者だけの講座(子どもは参加しない)を見分ける
WITH_KID = re.compile(r"(?<!妊婦)と(?:その)?(?:保護者|父親|母親|親)|親子|同伴|付き添|お子さんと|子どもと|こどもと|お子さん連れ|お子様連れ")


def parent_only(t):
    return bool(re.search(r"保護者|妊婦|父親|母親|パートナー", t)) and not WITH_KID.search(t)


def ages(t):
    """対象欄から (2歳OK, 4歳OK) を返す。年齢の手がかりがなければ None。"""
    t = t.replace("～", "~").replace("〜", "~").replace("ー", "~")
    if not t or "元ページ" in t:
        return None
    lo = hi = None
    born = DATE.findall(t) if "生まれ" in t else []
    if len(born) >= 2 and all(y for y, _, _ in born[:2]):  # 「2023年4月2日から2024年4月1日に生まれた」
        d1, d2 = sorted(dt.date(int(y), int(m), int(d)) for y, m, d in born[:2])
        lo, hi = (TODAY - d2).days // 365, (TODAY - d1).days // 365
        return int(lo <= 2 <= hi), int(lo <= 4 <= hi)
    if m := re.search(r"(\d{4})年(\d{1,2})月(?:(\d{1,2})日)?(?:生まれ)?以降", t):  # 「2026年4月生まれ以降」
        hi = (TODAY - dt.date(int(m[1]), int(m[2]), int(m[3] or 1))).days // 365
        return int(2 <= hi), int(4 <= hi)
    broad = re.search(r"乳幼児|未就学|就学前|幼児|小学|中学|高校|中高生", t)
    if m := re.search(r"(?<!\d)(\d{1,2})\s*歳?\s*(?:~|から)\s*(\d{1,2})\s*歳", t):
        lo, hi = int(m[1]), int(m[2])
    elif m := re.search(r"(?<!\d)(\d)\s*歳児", t):
        lo = hi = int(m[1])
    elif not broad and (m := re.search(r"(?<!\d)(\d{1,2})\s*歳(?!\s*(?:以上|から|~|まで|未満|以下))", t)):
        lo = hi = int(m[1])  # 「0歳の親子」
    else:
        if m := re.search(r"(?<!\d)(\d{1,2})\s*歳\s*(?:以上|から|~)", t):
            lo = int(m[1])
        if m := re.search(r"(?<!\d)(\d{1,2})\s*歳\s*(まで|未満|以下)", t):
            hi = int(m[1]) - (m[2] == "未満")
    if lo is None:
        if re.search(r"乳幼児|未就学|就学前|幼児|赤ちゃん|0歳|親子|どなたでも|誰でも|全年齢|家族|年少", t):
            lo = 0
        elif "年中" in t:
            lo = 4
        elif "年長" in t:
            lo = 5
        elif re.search(r"小学|中学|高校|中高生", t):
            lo = 6
    if lo is None and hi is None:
        return None
    lo, hi = lo or 0, 99 if hi is None else hi
    return int(lo <= 2 <= hi), int(lo <= 4 <= hi)


SKIP_TITLE = re.compile(r"相談|測定|プレママ|プレパパ|妊婦|両親学級")


def excluded(e):
    """2歳も4歳も参加できない、保護者だけ、または相談・測定などの催し。"""
    return bool(SKIP_TITLE.search(e["title"])) or parent_only(e["target"]) or ages(e["target"]) == (0, 0)


# 子連れで楽しめそうな催しの言葉(「どなたでも」の催しや、施設のイベントを残すときに使う)
FAMILY = re.compile(r"まつり|祭|縁日|フェス|マルシェ|展|体験|ワークショップ|工作|実験|ショー|ライブ|コンサート|演奏|音楽会|"
                    r"映画|上映|人形劇|紙芝居|読み聞かせ|スポーツ|運動会|観察|自然|生きもの|生き物|いきもの|昆虫|植物|"
                    r"ガイド|ツアー|探検|謎解き|スタンプラリー|クイズ|ライトアップ|イルミネーション|ツリー|クリスマス|"
                    r"お正月|新春|節分|ひなまつり|餅つき|もちつき|ハロウィン|花火|キャラクター|プラネタリウム|水族|動物|ふれあい|"
                    r"Christmas|Xmas|サンタ|大道芸|パレード|マーケット|みんな集まれ|ふれあい|おまつり|バレエ|くるみ割り|ダンス|えほん|絵本")
# 施設のお知らせのうち、イベントではないもの
NOT_EVENT = re.compile(r"キャンペーン|セール|SALE|ポイント|抽選|応募|プレゼント|新発売|発売開始|スマイルゼミ|進研ゼミ|入会|リニューアルオープン|グランドオープン|NEW OPEN|求人|"
                       r"クーポン|限定メニュー|フェア|コスメ|化粧|エッセンス|査定|説明会|重要なお知らせ|休館|営業時間|アプリ|"
                       r"バーチャル|スケジュール")


def fits(e, strict=False):
    """区全体のイベントから子連れ向けだけ残す。
    題名か対象に子どもの言葉があるもの、または「どなたでも」の催しで、まつり・展示・体験など子連れで楽しめそうなもの。"""
    t, title = e["target"], e["title"]
    if NG.search(t + title) or excluded(e):
        return False
    if KID_TARGET.search(t) or KID_TITLE.search(title):
        return True
    open_to_all = re.search(r"どなたでも|誰でも|全年齢|家族|ファミリー", t + title)
    return bool(open_to_all and FAMILY.search(title))


_local = threading.local()


def get(url, cache=True):
    """ページを読む。区ごとに1つの接続を使い回し、イベントページは cache/ に保存して次回は読まずに済ませる。"""
    f = CACHE / (hashlib.md5(url.encode()).hexdigest() + ".html")
    if cache and not FRESH and f.exists() and time.time() - f.stat().st_mtime < CACHE_HOURS * 3600:
        return BeautifulSoup(f.read_text(encoding="utf-8"), "html.parser")
    if not hasattr(_local, "s"):
        _local.s = requests.Session()
        _local.s.headers.update(UA)
    time.sleep(WAIT)
    r = _local.s.get(url, timeout=20)
    r.raise_for_status()
    r.encoding = r.apparent_encoding
    if cache:
        CACHE.mkdir(exist_ok=True)
        f.write_text(r.text, encoding="utf-8")
    return BeautifulSoup(r.text, "html.parser")


def wareki(t):
    """「令和8年」「令和元年」を「2026年」のように西暦にする。"""
    return re.sub(r"令和\s*(元|\d{1,2})\s*年", lambda m: f"{2018 + (1 if m[1] == '元' else int(m[1]))}年", t)


def norm_lines(text):
    lines = (wareki(unicodedata.normalize("NFKC", s.strip())) for s in text.split("\n"))
    return [s for s in lines if s]


def find_dates(text):
    out = []
    for y, m, d in DATE.findall(text):
        try:
            day = dt.date(int(y or TODAY.year), int(m), int(d))
        except ValueError:
            continue
        if not y and (TODAY - day).days > 180:  # 年が書かれていない翌年分
            day = day.replace(year=day.year + 1)
        out.append(day)
    return out


def hhmm(text):
    text = text.replace("正午", "12時")
    t = re.findall(r"(午前|午後)?\s*(\d{1,2})時((?:\d{1,2})分|半)?", text)[:2]
    out, pm = [], t and t[0][0] == "午後"
    for ap, h, m in t:
        h = int(h) + (12 if ap == "午後" and int(h) < 12 else 0)
        if out and not ap and pm and h < int(out[0][:2]) and h + 12 <= 24:  # 「午後1時から2時」の2時も午後
            h += 12
        m = 30 if m == "半" else int(m[:-1] or 0) if m else 0
        if out and f"{h:02d}:{m:02d}" <= out[0]:  # 終わりが始まりより前なら別の時刻(受付など)なので使わない
            break
        out.append(f"{h:02d}:{m:02d}")
    return "から".join(out)


def build(ward, url, title, dates, when, place, target, apply):
    if not dates or max(dates) < TODAY:
        return None
    a2, a4 = ages(target) or (0, 0)
    title = re.sub(r"\s+", " ", title).strip()
    if re.match(r"^\d+\.\s*\d{4}年", target):  # 対象欄に日時が紛れ込んだもの
        target = ""
    return {
        "title": title, "date": max(min(dates), TODAY).isoformat(), "time": hhmm(when),
        "place": place, "ward": ward, "target": target or "対象は元ページで確認",
        "a2": a2, "a4": a4,
        "na": int(any(w in apply for w in ("当日", "不要", "申込なし"))),
        "apply": apply or "元ページで確認", "url": url,
    }


def parse_label(lines, ward, url, facility):
    """「開催日時:9月28日」のようなラベル形式(中央区)。"""
    joined = []
    for line in lines:  # 「開催日時:」と中身が別の行に分かれているページは、1行にまとめる
        if joined and (m := LABEL.match(joined[-1])) and not m.group(2) and not LABEL.match(line):
            joined[-1] += line
        else:
            joined.append(line)
    lines = joined
    events, here = [], facility
    for i, line in enumerate(lines):
        if len(line) <= 30 and re.match(r"^(?:\S{1,6}児童館$|きらら中央|子ども家庭支援センター「)", line) and not LABEL.match(line):
            here = line  # 「築地児童館」などの見出し以降は、その施設のイベント
        m = LABEL.match(line)
        if not m or m.group(1) not in START:
            continue
        f, block = {}, [m.group(2)]
        for nxt in lines[i + 1:i + 12]:
            m2 = LABEL.match(nxt)
            if (m2 and m2.group(1) in START) or nxt.startswith("お問い合わせ"):
                break
            block.append(nxt)
            if m2:
                f.setdefault(KEY[m2.group(1)], m2.group(2))
        title = lines[i - 1] if i > 0 and not LABEL.match(lines[i - 1]) else f.get("body", "イベント")
        events.append(build(ward, url, title, find_dates(m.group(2)), " ".join(block),
                            f.get("place") or here, f.get("target", ""), f.get("apply", "")))
    return events


def parse_heading(lines, title, ward, url, facility):
    """「日時」「場所」が見出しの行になっている形式(江東区)。"""
    sec, cur = {}, None
    for line in lines:
        if line in HEAD:
            cur = line
            sec.setdefault(cur, [])
        elif cur:
            sec[cur].append(line)
    pick = lambda *ks: next((sec[k] for k in ks if sec.get(k)), [])
    when = pick(*WHEN)
    target = " ".join(pick("対象・定員", "対象", "対象者"))[:80]
    target = re.sub(r"^対象者?:", "", target)
    places = [s for s in pick("場所", "開催場所", "会場") if s not in ("名称", "住所") and not s.startswith("住所")]
    place = places[0] if places else facility
    apply = " ".join(pick("申込方法", "申込み", "申し込み", "申込・予約"))[:60]
    dated, extra, month = [], [], None
    for line in when:
        if m := re.fullmatch(r"(?:(\d{4})年)?\s*(\d{1,2})月", line):  # 「12月」だけの行の下に「21日、25日」と並ぶ表(目黒区)
            month = f"{m[1] + '年' if m[1] else ''}{m[2]}月"
            continue
        if month and re.match(r"\d{1,2}日", line):
            dated += [f"{month}{d}日" for d in re.findall(r"(?<!\d)(\d{1,2})日", line)]
            continue
        if find_dates(line):
            dated.append(line)
        else:
            extra.append(line)  # 「午前の部 10時から」などの補足行。日付行に時刻がないときに使う
    rest = " ".join(extra)
    return [build(ward, url, title, find_dates(line), line + " " + rest, place, target, apply) for line in dated]


def parse_page(url, facility, ward):
    soup = get(url)
    lines = norm_lines(soup.get_text("\n"))
    h1 = soup.find("h1")
    title = h1.get_text(strip=True) if h1 else (soup.title.get_text(strip=True) if soup.title else "イベント")
    return [e for e in parse_label(lines, ward, url, facility) + parse_heading(lines, title, ward, url, facility) if e]


def calendar_links(soup, base, genres):
    """カレンダーの表からイベントページへのリンクを集める。「もっと見る」の日別ページは別に返す。"""
    pages, more = {}, []
    host = re.match(r"https?://[^/]+", base).group(0)
    for a in soup.select("table a[href]"):
        url = urljoin(base, a["href"]).split("#")[0]
        if not url.startswith(host):
            continue
        if "calendar.cgi" in url:
            if "もっと" in a.get_text():
                more.append(url)
            continue
        if genres:
            img = a.find("img", alt=True)  # 中央区はアイコンの代替テキストがジャンル名
            genre = img["alt"] if img else a.find_previous(string=lambda t: t.strip())  # 江東区はリンク直前の文字
            if not genre or genre.strip().strip("[]") not in genres:
                continue
        pages.setdefault(url, a.get_text(strip=True))
    return pages, more


def calendar_pages(src):
    """月ごとのイベントカレンダー(今月から months か月分)から、イベントページを集める。"""
    pages = {}
    for k in range(src.get("months", 1)):
        yy, mm = divmod(TODAY.month - 1 + k, 12)
        url = src["calendar"].format(y=TODAY.year + yy, m=mm + 1)
        try:
            got, more = calendar_links(get(url, cache=False), url, src.get("genres"))
        except Exception as ex:
            print("  calendar skip", url, ex)
            continue
        for day in dict.fromkeys(more):  # 1日に収まらず省略された日は、日別ページも読む
            try:
                got.update(calendar_links(get(day, cache=False), day, src.get("genres"))[0])
            except Exception as ex:
                print("  day skip", day, ex)
        for u, name in got.items():
            pages.setdefault(u, name)
    print(f"  {src['ward']}: カレンダーから{len(pages)}ページ")
    return pages


CARD_DATE = re.compile(r"(?:(\d{4})\s*[/.]\s*(\d{1,2})\s*[/.]\s*(\d{1,2}))|(?:(?:(\d{4})年)?\s*(\d{1,2})月\s*(\d{1,2})日)|"
                       r"(?<![\d:/.])(\d{1,2})/(\d{1,2})(?![\d/])")


def card_dates(text):
    out = []
    for m in CARD_DATE.finditer(text):
        y, mo, d = (m[1], m[2], m[3]) if m[2] else (m[4], m[5], m[6]) if m[5] else (None, m[7], m[8])
        try:
            day = dt.date(int(y) if y else TODAY.year, int(mo), int(d))
        except ValueError:
            continue
        if not y and out:  # 年が省かれた2つ目以降の日付は、前の日付と同じ年(「2026/12/31～1/3」の1/3は翌年)
            day = day.replace(year=out[-1].year)
            if (out[-1] - day).days > 180:
                day = day.replace(year=day.year + 1)
        elif not y and not out and (TODAY - day).days > 180:
            day = day.replace(year=day.year + 1)
        out.append(day)
    return out


def card_time(text):
    t = hhmm(text)
    if t:
        return t
    m = re.findall(r"(?<!\d)(\d{1,2}):(\d{2})", text)[:2]
    return "から".join(f"{int(h):02d}:{mm}" for h, mm in m)


def card_urls(src):
    """cards は1つのURL、URLのリスト、または {stt}{end}{word} を含むひな形(words の数だけ検索する)。"""
    c = src["cards"]
    if isinstance(c, list):
        return c
    if "{word}" in c:
        yy, mm = divmod(TODAY.month + 2, 12)
        end = (dt.date(TODAY.year + yy, mm + 1, 1) - dt.timedelta(days=1)).isoformat()
        return [c.format(stt=TODAY.isoformat(), end=end, word=w) for w in src["words"]]
    return [c]


def detail_dates(url):
    """一覧に開催日が書かれていないとき、詳しいページの「日時・期間」の行から日付を読む。"""
    soup = get(url)
    lines = norm_lines((soup.find("main") or soup.body or soup).get_text("\n"))
    for i, line in enumerate(lines):
        if re.search(r"日時|開催日|期間|日程|開催期間|とき", line) and len(line) < 80:
            d = card_dates(" ".join(lines[i:i + 2]))
            if d:
                return d
    return []


def parse_cards(src):
    """施設の一覧ページから、リンクのまわりの「題名・日付」を読む(詳しいページは開かない)。"""
    out, seen = [], set()
    for url in card_urls(src):
        try:
            soup = get(url, cache=False)
        except Exception as ex:
            print("  skip", url, ex)
            continue
        out += read_cards(src, url, soup, seen)
    return filter_cards(src, out)


def read_cards(src, url, soup, seen):
    out = []
    for a in soup.find_all("a", href=True):
        href = urljoin(url, a["href"])  # 「#ev1103」のように同じページ内で分かれているイベントもあるので、#以降も残す
        if not re.search(src["link"], href) or href in seen or not a.get_text(strip=True):
            continue  # 画像だけのリンクは飛ばして、題名のリンクから読む
        node, block = a, ""
        for _ in range(6):  # リンクから上にたどって、日付が書かれたカードのまとまりを探す
            text = wareki(unicodedata.normalize("NFKC", node.get_text(" ", strip=True)))
            if src.get("news"):  # お知らせ一覧は先頭が掲載日(2026.11.30)なので、日付探しから外す
                text = re.sub(r"^\s*\d{4}\.\d{1,2}\.\d{1,2}\s*", "", text)
            if card_dates(text) or (src.get("news") and re.search(src["news"], text)):
                block = text
                break
            if node.parent is None or len(text) > 400:
                break
            node = node.parent
        if not block or len(block) > 600:
            continue
        title = unicodedata.normalize("NFKC", a.get_text(" ", strip=True))
        if re.fullmatch(r"詳細はこちら|詳しくはこちら|もっと見る|続きを読む|more|MORE", title):
            title = block  # 「詳細はこちら」のリンクなら、カード全体から題名を取る
        if src.get("news"):
            title = re.sub(r"^\s*\d{4}\.\d{1,2}\.\d{1,2}\s*", "", title)
            if not re.search(src["news"], block) or "中止" in block:  # 「イベント」の印が付いたお知らせだけ
                continue
            title = re.sub(src["news"], " ", title, count=1)
        title = re.split(r"会期|主催|開催日[::]|開催期間|場所[::]|実施期間", title)[0]
        title = re.sub(r"#\S+|詳細はこちら", " ", title)
        title = re.sub(r"^\s*(?:(?:開催前|開催中|募集中|受付中|発売前|発売中|キャンセル待ち|受付終了|完売|予定枚数終了)\s*)?"
                       r"(?:(?:音楽|演芸|舞踊|演劇|映画|展示|講演会|イベント|その他)\s+)?", "", title)
        title = re.split(r"\(\s*(?:月|火|水|木|金|土|日|祝)\s*\)", title)[0]  # 「( 日 ) 砂町文化センター…」の会場以降を切る
        title = re.sub(r"【[^】]*(?:締切|歳|生|対象)[^】]*】", " ", title)
        title = CARD_DATE.sub(" ", title)
        title = re.sub(r"\((?:月|火|水|木|金|土|日|祝|・)+\)|より開催!?|開催!?$|終了しました|^\s*(?:NEW|おすすめ|イベント情報|イベント|企画展|特別展|発売中|受付中)\s*", " ", title)
        title = re.sub(r"\b(NEW|おすすめ)\b|[~〜～]|イベント\s(?=\S)|\d{1,2}:\d{2}|^\s*まで", " ", title)
        title = re.sub(r"その他イベント|音楽・ライブ|キッズ・ファミリー|ワークショップ・体験(?=\s*[、,]|\s*$)", " ", title)
        title = re.sub(r"(\s*[、,]\s*)+$", "", re.sub(r"\s+", " ", title)).strip(" 　-・、")
        title = re.sub(r"^(?:\d{1,2}(?:[/・~-]\d{1,2})*\s+(?=\D)|は(?=「))", "", title).strip()  # 日付を消した残り(「4/19は」の「は」など)
        if len(title) < 4:
            continue
        seen.add(href)
        dates = card_dates(block)
        if not dates and src.get("news"):
            try:
                dates = detail_dates(href)
            except Exception:
                dates = []
        if not dates:
            continue
        start, end = dates[0], max(dates)  # 最初の日付が開催日(後ろの日付は締切などのことがある)
        if len(set(dates)) == 1 and re.search(r"より|から|[~〜～]\s*$|[~〜～]\s*\S{0,3}$", block[block.find(str(start.day)):][:30]):
            end = start + dt.timedelta(days=45)  # 「11月5日より開催」のように終わりが書かれていないもの
        if end < TODAY or (end - start).days > 45 or "終了" in block:  # 終わったもの、何か月も続く常設的なものは除く
            continue
        m = re.search(r"【([^】]*(?:歳|生|対象)[^】]*)】", block) or re.search(r"対象[::]\s*(\S+)", block)
        target = m.group(1) if m else ""
        place = src["place"]
        if src.get("venue") and (m := re.search(src["venue"], block)):
            place = m.group(1).strip()
        if src.get("parks"):
            hit = [p for p in src["parks"] if p in block]
            if not hit:
                continue
            place = "・".join(hit[:3])
        out.append({
            "title": title, "date": max(start, TODAY).isoformat(), "time": card_time(block),
            "place": place, "ward": src["ward"], "target": target or "対象は元ページで確認",
            "a2": (ages(target) or (0, 0))[0], "a4": (ages(target) or (0, 0))[1],
            "na": int(bool(re.search(r"当日|申込不要|予約不要|自由参加", block))),
            "apply": "元ページで確認", "url": href, "_block": block,
        })
    return out


def filter_cards(src, out):
    keep = []
    for e in out:
        text = e["title"] + " " + e.pop("_block")
        if NOT_EVENT.search(e["title"]) or NG.search(text) or excluded(e):
            continue
        if src.get("ng") and re.search(src["ng"], text):
            continue
        if src.get("all_family") or KID_TITLE.search(text) or FAMILY.search(text) or "子どもと楽しめる" in text:
            keep.append(e)
    print(f"  {src['name']}: 一覧から{len(out)}件")
    return keep


def parse_miraikan(src):
    """日本科学未来館のイベントデータ(start, end, title, subtitle, permalink)を読む。"""
    out = []
    for y in (TODAY.year, TODAY.year + 1):
        try:
            if not hasattr(_local, "s"):
                _local.s = requests.Session()
                _local.s.headers.update(UA)
            r = _local.s.get(src["json"].format(y=y), timeout=20)
            if r.status_code == 404:  # 来年分はまだないことが多い
                continue
            r.raise_for_status()
            items = r.json()
        except Exception as ex:
            print("  skip", src["json"].format(y=y), ex)
            continue
        for it in items:
            try:
                start, end = dt.date.fromisoformat(it["start"]), dt.date.fromisoformat(it.get("end") or it["start"])
            except (KeyError, ValueError):
                continue
            if end < TODAY or (end - start).days > 45:
                continue
            title = unicodedata.normalize("NFKC", f'{it.get("title", "")} {it.get("subtitle", "")}'.strip())
            text = title + " " + it.get("organizer", "") + " " + it.get("anotherDate", "")
            m = re.search(r"【([^】]*(?:歳|生|対象)[^】]*)】", text)
            target = m.group(1) if m else ""
            out.append({
                "title": re.sub(r"\s+", " ", re.sub(r"【[^】]*(?:歳|生|対象)[^】]*】", " ", title)).strip(),
                "date": max(start, TODAY).isoformat(), "time": "", "place": src["place"], "ward": src["ward"],
                "target": target or "対象は元ページで確認",
                "a2": (ages(target) or (0, 0))[0], "a4": (ages(target) or (0, 0))[1], "na": 0,
                "apply": "元ページで確認", "url": urljoin(src["json"], it.get("permalink", "/events/")), "_text": text,
            })
    print(f"  {src['name']}: データから{len(out)}件")
    keep = []
    for e in out:
        text = e.pop("_text")
        if NG.search(text) or excluded(e) or (src.get("ng") and re.search(src["ng"], text)):
            continue
        keep.append(e)
    return keep


def crawl(src):
    if src.get("json"):
        return parse_miraikan(src)
    if src.get("cards"):
        try:
            return parse_cards(src)
        except Exception as ex:
            print("  skip", src["cards"], ex)
            return []
    pages = {}
    if src.get("index"):
        for a in get(src["index"], cache=False).find_all("a", href=True):
            name, url = a.get_text(strip=True), urljoin(src["index"], a["href"])
            if src["match"](name, a["href"]) and url != src["index"]:
                pages[url] = name
    if src.get("calendar"):
        pages.update(calendar_pages(src))
    for u in src.get("seeds", []):
        pages.setdefault(u, "")
    if src.get("kids_only"):  # 題名だけで大人向けとわかるページは読まない(読むページを減らして速くする)
        adult = re.compile(r"講演会|講座|相談|セミナー|健診|検診|説明会|研修|会議|審議|募集|ボランティア養成|就労|年金|税|"
                           r"日本語教室|手続|選挙|議会|工事|入札|献血|体操教室|ウォーキング")
        pages = {u: n for u, n in pages.items()
                 if not NG.search(n) and not (adult.search(n) and not KID_TITLE.search(n))}
    found = []
    for url, name in pages.items():
        try:
            found += parse_page(url, "" if src.get("calendar") else name, src["ward"])
        except Exception as ex:  # 1ページ失敗しても続ける
            print("  skip", url, ex)
    if d := src.get("default_target"):
        for e in found:
            if e["target"] == "対象は元ページで確認":
                e["target"], e["a2"], e["a4"] = d
    found = [e for e in found if not excluded(e)]
    if src.get("kids_only"):
        found = [e for e in found if fits(e, src.get("strict", False))]
    return found


def recurring():
    out = []
    for r in RECURRING:
        for n in range(28):
            d = TODAY + dt.timedelta(days=n)
            if d.weekday() not in r["weekdays"]:
                continue
            if r.get("nth") and (d.day - 1) // 7 + 1 not in r["nth"]:
                continue
            out.append({**{k: v for k, v in r.items() if k not in ("weekdays", "nth")}, "date": d.isoformat()})
    return out


KINDS = [  # 一覧で「種類」として表示する。上から順に当てはめる
    ("図書館", r"図書館|おはなし会|おはなしかい|読み聞かせ"),
    ("児童館・子育てひろば", r"児童館|子ども中高生プラザ|きらら中央|あかちゃん天国|子育てひろば|子ども家庭支援|子育て交流"),
    ("科学館・博物館・美術館", r"科学|博物館|資料館|歴史館|美術館|未来館|プラネタリウム|展示室"),
    ("公園・自然", r"公園|庭園|緑地|えこっくる|自然|生きもの|生き物|観察|植物"),
    ("動物園・水族館", r"動物園|水族|ペンギン"),
    ("お店・商業施設", r"ららぽーと|スカイツリー|ソラマチ|ショッピング"),
    ("まつり・季節の催し", r"まつり|祭|フェス|クリスマス|お正月|新春|節分|ハロウィン|餅つき|もちつき"),
    ("音楽・舞台・映画", r"コンサート|演奏|音楽|ショー|人形劇|映画|上映|舞台"),
    ("スポーツ・体を動かす", r"スポーツ|運動|体操|自転車|水泳|プール|リトミック"),
]


def kind_of(e):
    text = e["title"] + " " + e["place"]
    return next((k for k, p in KINDS if re.search(p, text)), "区の催し")


def main():
    start = time.time()
    # 区のサイトごとに並行して読む(同じサイトの中は1ページずつ、間隔をあけて読む)
    by_host = {}
    for src in SOURCES:
        first = src.get("json") or src.get("cards") or src.get("calendar") or src.get("index") or src["seeds"][0]
        if isinstance(first, list):  # 一覧ページを複数読む施設
            first = first[0]
        by_host.setdefault(urlparse(first).netloc, []).append(src)

    def run(srcs):
        return [(src, crawl(src)) for src in srcs]

    found = {}
    with ThreadPoolExecutor(max_workers=len(by_host)) as pool:
        results = [r for rs in pool.map(run, by_host.values()) for r in rs]
    for src, got in results:
        print(f"{src.get('name', src['ward'])}: {len(got)}件" + ("  ← 0件なら設定かページ形式を確認" if not got else ""))
        for e in got:
            found[(e["title"], e["date"], e["place"])] = e
    for e in recurring():
        found[(e["title"], e["date"], e["place"])] = {**e, "regular": 1}
    # 同じ催しが何日も並ぶもの(毎週のおはなし会、期間中ずっと開いている展示など)は「定例」として印を付ける
    times = {}
    for e in found.values():
        times.setdefault((e["title"], e["place"]), set()).add(e["date"])
    for e in found.values():
        if len(times[(e["title"], e["place"])]) >= 3:
            e["regular"] = 1
        e["kind"] = kind_of(e)
    limit = (TODAY + dt.timedelta(days=120)).isoformat()  # 4か月より先の予定は載せない
    events = sorted((e for e in found.values() if e["date"] <= limit), key=lambda e: (e["date"], e["time"]))
    Path("events.json").write_text(json.dumps(events, ensure_ascii=False, indent=1), encoding="utf-8")

    js = json.dumps(events, ensure_ascii=False).replace("</", "<\\/")
    html = Path("index.html").read_text(encoding="utf-8")
    html = re.sub(r"/\*EVENTS\*/.*?/\*END\*/", lambda _: "/*EVENTS*/" + js + "/*END*/", html, flags=re.S)
    Path("docs").mkdir(exist_ok=True)
    Path("docs/index.html").write_text(html, encoding="utf-8")
    print(f"合計{len(events)}件を docs/index.html に書き出しました({time.time() - start:.0f}秒)")


if __name__ == "__main__":
    main()

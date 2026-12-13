#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PDF をフラットなテキスト (表のみ Markdown) へ変換する。pdfplumber 使用。

使い方:
    python pdf2txt_lite_v2.py XXX.pdf [XXX.txt] [--keep-footnotes] [--dropped dropped.txt]
    出力を省略すると、入力と同じ場所に XXX.txt を作成する。
    --dropped を付けると、出力しなかった文字列を理由付きで書き出す (取りこぼしの点検用)。

必要なもの:
    pip install pdfplumber

出力の仕様:
    ・見出し・章・節・箇条書きは、フラットなテキストのまま (記号の付与・除去はしない)
    ・表は Markdown 表 (「|」「-」区切り)。セル内の改行は <br>、結合セルは空欄
    ・ページをまたぐ表は、繰り返される見出し行を除いて 1 つの表に結合
    ・文字修飾 (下線・太字) は無視 (テキストとして抽出するだけなので付かない)
    ・ヘッダー・フッター・ページ番号・脚注は出力しない
    ・表・図の表題 (キャプション) は出力する
    ・図・画像の本体 (図の中の文字・図形) は出力しない
    ・文が次行へ続く場合は改行を削除して結合。見出しのみの行・文末・段落末の改行は保持

元版 (pdf2txt_lite.py) からの主な変更点:
    ・ページ寸法・本文右端・本文フォントサイズ・行送りを PDF から自動推定 (固定値は上書き用)
    ・ヘッダー/フッターは「複数ページで繰り返される行」+「ページ番号の書式」で検出
    ・脚注 (ページ下部の小さい文字) を除外
    ・図の判定を厳格化 (背景帯・囲み枠・1 本罫の表の中の文字を、図とみなして消さない)
    ・表題の書式を拡張 (図1-2 / 図 1 / Fig. 1 / Table 1 / 第1図 など)
    ・見出し行を表す表が繰り返されない継続表も、列位置が一致すれば結合
    ・欧文の語間空白・行末ハイフン・康熙部首などの正規化
    ・段落判定に「文字サイズの変化」「行間の広がり」を追加
"""

import argparse
import math
import re
import statistics
import sys
import unicodedata
from collections import Counter
from pathlib import Path

import pdfplumber

# ---------------------------------------------------------------------------
# 設定。None は自動推定。固定値を使う場合だけ数値を入れる (pt, ページ上端が 0)
# ---------------------------------------------------------------------------
HEADER_BOTTOM = None      # この y より上の文字を無条件で除外 (元版は 70)
FOOTER_TOP = None         # この y 以降の文字を無条件で除外 (元版は 762)
BAND_RATIO = 0.10         # ヘッダー/フッターの探索帯。ページ高さに対する上端・下端の比率
BODY_RIGHT = None         # 本文の右端 x。None なら本文行の右端から推定 (元版は 525)
BODY_TOL_EM = 2.3         # 右端から「文字サイズの何倍」以内なら行末まで達しているとみなす
LATIN_TOL_RATIO = 0.12    # 行末が欧文のときは、本文幅に対するこの比率まで許容 (左揃え欧文対策)
CELL_PAD = 6              # 表セル右端の内側余白 (pt)
CELL_TOL_EM = 2.3         # 表セル内での許容幅 (文字サイズの倍数)
SIZE_TOL = 1.0            # 行どうしの文字サイズ差がこれを超えたら結合しない (見出し検出)
USE_GAP_RULE = True       # 行間が通常の行送りの GAP_RATIO 倍を超えたら段落の切れ目とみなす
GAP_RATIO = 1.5
DROP_FOOTNOTES = True     # ページ下部の小さい文字の連なりを脚注として除外
FOOTNOTE_SIZE_RATIO = 0.92   # 本文フォントサイズに対するこの比率以下なら小さい文字
FOOTNOTE_MIN_TOP_RATIO = 0.55  # ページ高さのこの位置より下だけを脚注の候補にする
HYPHEN_JOIN = True        # 行末ハイフン + 小文字の語を、ハイフンを除いて結合
LATIN_GAP_EM = 0.2        # 欧文どうしの字間がこの倍率を超えたら空白を補う
PREV_BOTTOM_RATIO = 0.80  # 継続表: 前ページの表がこの位置 (ページ高さ比) より下で終わっていること
FIG_NEAR_CAPTION = 40     # 図の表題が図からこの距離 (pt) 以内にあれば図とみなす
FIG_MIN_OBJS = 6          # 曲線・画像・表題が無い場合、罫線・矩形がこの数以上なら図とみなす
FIG_MAX_AREA_RATIO = 0.6  # ページ面積のこの割合を超える図形群は枠・背景・スキャン画像として無視
FIG_TEXT_PAD = 3          # 図の領域を文字の除外に使うときの余白 (pt)
# 表の罫線検出。罫線が細い矩形の集まりで描かれ、縦罫が約 5.4pt 間隔で複数本に分かれて
# 検出される PDF に合わせて 6pt にしている (pdfplumber の既定は 3)。PDF により要調整
TABLE_SETTINGS = dict(vertical_strategy="lines", horizontal_strategy="lines",
                      snap_tolerance=6, join_tolerance=6, intersection_tolerance=6)

# ---------------------------------------------------------------------------
# 正規表現
# ---------------------------------------------------------------------------
_NUM = r"[0-9０-９]+(?:[-－‐.．][0-9０-９]+)*"
_SEP = r"(?:\s*[．.:：]|[\s　])"


def _cap_re(jp, en):
    """表題: 「図1．」「図 1 」「図1-2：」「第1図 」「Fig. 1:」「Figure 1.」(欧文は句読点必須)"""
    return re.compile(
        rf"^\s*(?:{jp}[\s　]*{_NUM}{_SEP}|第[\s　]*{_NUM}[\s　]*{jp}{_SEP}|{en}\.?\s*{_NUM}\s*[．.:：])",
        re.I)


CAP_FIG_RE = _cap_re("図", "Fig(?:ure)?")
CAP_TBL_RE = _cap_re("表", "Table")
PAGENO_RE = re.compile(
    r"^(?:[-‐–—―\s]*[0-9０-９]{1,4}[-‐–—―\s]*"
    r"|[0-9０-９]{1,4}\s*/\s*[0-9０-９]{1,4}"
    r"|(?:page|p\.?|ページ)\s*[0-9０-９]+(?:\s*(?:/|of)\s*[0-9０-９]+)?"
    r"|第\s*[0-9０-９]+\s*ページ)$", re.I)
SENT_END = re.compile(r"[。．.!?！？][」』）)”’]*$")           # 文末 (閉じ括弧を許容)
COMMA_END = re.compile(r"[、，,]$")                           # 読点: 文の途中 (手動改行でも結合)
# 次行が「新しい項目・見出し」の始まりなら結合しない
MARK = re.compile(
    r"^(?:[・●○■□◆◇▪•※★☆▶▷◎]"                               # 記号の箇条書き・注記
    r"|[①-⑳⑴-⒇]"                                             # ①②…
    r"|[（(]\s*[0-9０-９a-zA-Zア-ンあ-ん一二三四五六七八九十]+\s*[）)]"   # (1) (ア)
    r"|[0-9０-９]{1,2}[.．)）](?![0-9０-９])\s*\S"                 # 1. 2) (ただし 6.1 のような小数は除く)
    r"|[0-9０-９]{1,2}[\s　]+\S"                                # 「10 プロジェクト管理」型の番号見出し
    r"|[ア-ン][\s　])")                                        # 「ア 機器仕様」

_NORM_RE = re.compile("[\u2e80-\u2fdf\ufb00-\ufb06]")          # 康熙部首・部首補助・欧文合字
_ZERO_WIDTH = dict.fromkeys(map(ord, "\u00ad\u200b\u200c\u200d\ufeff"))


def norm_text(s):
    """PDF 由来の互換文字を通常の文字へ。全角英数などの通常の文字は変更しない"""
    s = s.translate(_ZERO_WIDTH)
    return _NORM_RE.sub(lambda m: unicodedata.normalize("NFKC", m.group()), s)


def is_caption(text):
    return bool(CAP_FIG_RE.match(text) or CAP_TBL_RE.match(text))


# ---------------------------------------------------------------------------
# 文字 → 行
# ---------------------------------------------------------------------------
def _latin(t):
    return t.isascii() and t.isalnum()


def _row_text(r):
    """行内の文字を連結する。空白は PDF 内に実在する空白文字を使い、見た目の字間で
    空白を補うのは欧文どうし (語の区切りが空白文字でなく位置だけで表現される PDF 対策) に限る。
    日本語の字間では補わない (「令和 8 年」のような余計な空白を避けるため)。"""
    parts, prev = [], None
    for c in r:
        if prev is not None and _latin(prev["text"]) and _latin(c["text"]) \
                and c["x0"] - prev["x1"] > LATIN_GAP_EM * (prev.get("size") or 10):
            parts.append(" ")
        parts.append(c["text"])
        prev = c
    return re.sub(r"[ \t]+", " ", "".join(parts)).strip()


def build_lines(chars, ytol=4):
    """文字群を行に組み立てる。フォントが違うと同じ行でも top が約 2pt ずれるので、
    ytol で許容する。各行は text, x0, x1, top, bottom, size (文字サイズの中央値) を持つ。"""
    cs = sorted(chars, key=lambda c: (c["top"], c["x0"]))
    rows, cur, ref = [], [], None
    for c in cs:
        if cur and abs(c["top"] - ref) > ytol:
            rows.append(cur)
            cur = []
        if not cur:
            ref = c["top"]
        cur.append(c)
    if cur:
        rows.append(cur)

    lines = []
    for r in sorted(rows, key=lambda r: r[0]["top"]):
        r = sorted(r, key=lambda c: c["x0"])
        real = [c for c in r if not c["text"].isspace()]
        if not real:
            continue
        lines.append(dict(
            text=_row_text(r),
            x0=min(c["x0"] for c in real), x1=max(c["x1"] for c in real),
            top=min(c["top"] for c in real), bottom=max(c["bottom"] for c in real),
            size=statistics.median(c.get("size") or 0 for c in real)))
    return lines


def inside(o, box, pad=0):
    """o (文字・図形・行) の中心が box=(x0, top, x1, bottom) の内側にあるか"""
    cx, cy = (o["x0"] + o["x1"]) / 2, (o["top"] + o["bottom"]) / 2
    return box[0] - pad <= cx <= box[2] + pad and box[1] - pad <= cy <= box[3] + pad


# ---------------------------------------------------------------------------
# 継続行の結合
# ---------------------------------------------------------------------------
def merge(a, b):
    """2 行を結合。欧文どうしが接する場合は半角空白を入れる。行末ハイフンは語の分割とみなす"""
    if HYPHEN_JOIN and len(a) > 1 and a.endswith("-") and a[-2].isascii() and a[-2].isalpha() \
            and b[:1].isascii() and b[:1].islower():
        return a[:-1] + b
    if a[-1].isascii() and b[0].isascii() and a[-1] not in "(/-" and b[0] not in ")/,.;:!?":
        return a + " " + b
    return a + b


def can_join(buf, prev, cur, pitch):
    """buf (結合途中の文字列。最後の行は prev) に次の行 cur を結合してよいか"""
    if not (prev["reach"] or COMMA_END.search(buf)):
        return False                                            # 行末まで達していない
    if SENT_END.search(buf):
        return False                                            # 文末
    if MARK.match(cur["text"]) or is_caption(cur["text"]):
        return False                                            # 次行が項目・見出し・表題の始まり
    ps, cs = prev.get("size"), cur.get("size")
    if ps and cs and abs(ps - cs) > SIZE_TOL:
        return False                                            # 文字サイズが変わる (見出しなど)
    if USE_GAP_RULE and pitch and "pg" in prev and prev.get("pg") == cur.get("pg") \
            and cur["top"] - prev["top"] > GAP_RATIO * pitch:
        return False                                            # 行間が広い (段落の切れ目)
    return True


def join_lines(lines, pitch=None):
    """lines: dict(text, reach, ...) のリスト。文が続く行だけ結合して文字列のリストを返す。

    次の行へ結合する条件 (can_join の全てを満たす場合):
      ・行が右端まで達している (reach)、または読点で終わっている
      ・文末記号 (。など) で終わっていない
      ・次の行が項目記号・見出し番号・表題で始まっていない
      ・文字サイズが変わらない、行間が広がっていない
    """
    out, buf, prev = [], None, None
    for l in lines:
        if buf is not None and can_join(buf, prev, l, pitch):
            buf = merge(buf, l["text"])
        else:
            if buf is not None:
                out.append(buf)
            buf = l["text"]
        prev = l
    if buf is not None:
        out.append(buf)
    return out


# ---------------------------------------------------------------------------
# 表・図の判定
# ---------------------------------------------------------------------------
def is_real_table(page, table, fig_caps):
    """罫線だけで構成される「表」か。

    図形・画像を含む格子 (スケジュール図など) や、図の表題が直下 (40pt 以内) にある
    ものは「図」とみなして除外する。表題が表の上、図の題が図の下という配置が前提。
    """
    ex = table.extract()
    if not ex or len(ex) < 2 or max(len(r) for r in ex) < 2:
        return False
    box = table.bbox
    if any(inside(o, box) for o in page.curves + page.images):
        return False
    return not any(0 <= c["top"] - box[3] <= 40 for c in fig_caps)


def find_figures(page, real_boxes, fig_caps, all_caps, all_lines, top_lim, bot_lim):
    """表の外にある図形・画像を近接するものどうしでまとめ、「図」と判断した領域 (bbox) を返す。

    元版は「幅 30pt・高さ 20pt を超える図形群」をすべて図とみなしたため、見出しの背景帯・
    囲み枠・罫線 1 本で囲んだ段落の文字まで消えていた。ここでは次のいずれかのときだけ図とする。
      ・画像を含む
      ・曲線を含む / 図の表題が近くにある (2 個以上の図形) / 図形が FIG_MIN_OBJS 個以上
        (ただし、長い文が 3 行以上入っている「文章の枠」は除く)
    ページ面積の大半を占めるもの (ページ枠・背景・スキャン画像) は図としない。
    """
    W, H = float(page.width), float(page.height)
    cap_ranges = [(c["top"] - 3, c["bottom"] + 5) for c in all_caps]
    objs = [(o, "img") for o in page.images] + [(o, "curve") for o in page.curves] \
        + [(o, "other") for o in page.rects + page.lines]
    clusters = []
    for o, kind in objs:
        if o["top"] < top_lim or o["top"] >= bot_lim:
            continue                                                # 余白帯の飾り罫・ロゴ
        if any(inside(o, b, 1) for b in real_boxes):
            continue                                                # 表の罫線
        if any(a <= (o["top"] + o["bottom"]) / 2 <= b for a, b in cap_ranges):
            continue                                                # 表題の下線
        box = [o["x0"], o["top"], o["x1"], o["bottom"]]
        info = dict(img=kind == "img", curve=kind == "curve", n=1)
        near = [c for c in clusters
                if not (box[0] > c["box"][2] + 8 or box[2] < c["box"][0] - 8
                        or box[1] > c["box"][3] + 8 or box[3] < c["box"][1] - 8)]
        for c in near:
            clusters.remove(c)
            b = c["box"]
            box = [min(box[0], b[0]), min(box[1], b[1]), max(box[2], b[2]), max(box[3], b[3])]
            info = dict(img=info["img"] or c["img"], curve=info["curve"] or c["curve"],
                        n=info["n"] + c["n"])
        clusters.append(dict(box=box, **info))

    figs = []
    for c in clusters:
        x0, y0, x1, y1 = c["box"]
        w, h = x1 - x0, y1 - y0
        if w <= 30 or h <= 20 or w * h > FIG_MAX_AREA_RATIO * W * H:
            continue
        if c["img"]:
            figs.append(c["box"])
            continue
        inner = [l for l in all_lines if inside(l, c["box"])]
        text_box = sum(1 for l in inner if len(l["text"]) >= 20 and l["x1"] - l["x0"] >= 0.6 * w) >= 3
        near_cap = c["n"] >= 2 and any(
            not (cap["x0"] > x1 or cap["x1"] < x0)
            and (0 <= cap["top"] - y1 <= FIG_NEAR_CAPTION or 0 <= y0 - cap["bottom"] <= FIG_NEAR_CAPTION)
            for cap in fig_caps)
        if not text_box and (c["curve"] or near_cap or c["n"] >= FIG_MIN_OBJS):
            figs.append(c["box"])
    return figs


# ---------------------------------------------------------------------------
# 表 → Markdown
# ---------------------------------------------------------------------------
def extract_table(table, chars, page_index):
    """表をセル単位で読み取る"""
    x0, y0, x1, y1 = table.bbox
    tchars = [c for c in chars
              if x0 - 1 <= (c["x0"] + c["x1"]) / 2 <= x1 + 1 and y0 - 1 <= (c["top"] + c["bottom"]) / 2 <= y1 + 1]
    rows = []
    for row in table.rows:
        cells = []
        for box in row.cells:
            if box is None:                                          # 結合セルの 2 行目以降
                cells.append([])
                continue
            lines = build_lines([c for c in tchars if inside(c, box)])
            for l in lines:
                l["reach"] = l["x1"] >= box[2] - CELL_PAD - CELL_TOL_EM * l["size"]
            cells.append(lines)
        rows.append(cells)
    hdr = [re.sub(r"\s+", "", c or "") for c in table.extract()[0]]
    colsig = [round(b[0], 1) for b in table.rows[0].cells if b]
    return dict(page=page_index, top=y0, bottom=y1, rows=rows, hdr=hdr, colsig=colsig,
                cont=False, strip_header=False, root=None)


def same_cols(a, b, tol=3):
    return len(a) == len(b) and all(abs(x - y) <= tol for x, y in zip(a, b))


def link_continued_tables(pages):
    """前ページ末尾から続く表を見つけ、先頭ページの表 (root) に結びつける。

    継続表の条件: ページ内で最初の表 / 直前ページの最後の表がページ下部で終わっている /
    ページ上部に本文が無い (「表1 (続き)」の表題だけは許容) /
    見出し行が同じ、または列位置が一致する。見出し行が同じ場合のみ先頭行を取り除く。
    """
    prev = None
    for pi, p in enumerate(pages):
        for ti, t in enumerate(sorted(p["tables"], key=lambda t: t["top"])):
            above = [l for _, k, l in p["items"]
                     if k == "line" and not l.get("drop") and l["top"] < t["top"]
                     and not (CAP_TBL_RE.match(l["text"]) and re.search(r"続|continued|cont\.", l["text"], re.I))]
            same_hdr = prev is not None and t["hdr"] == prev["hdr"]
            if ti == 0 and prev and prev["page"] == pi - 1 and not above \
                    and prev["bottom"] > pages[pi - 1]["h"] * PREV_BOTTOM_RATIO \
                    and (same_hdr or same_cols(t["colsig"], prev["colsig"])):
                t.update(cont=True, strip_header=same_hdr, root=prev["root"])
            else:
                t["root"] = t
            prev = dict(page=pi, bottom=t["bottom"], hdr=t["hdr"], colsig=t["colsig"], root=t["root"])


def merge_continued_tables(pages):
    """継続表の行を、先頭ページの表へ結合する"""
    for p in pages:
        for t in sorted(p["tables"], key=lambda t: t["top"]):
            if not t["cont"]:
                continue
            parent = t["root"]
            rows = t["rows"][1:] if t["strip_header"] else t["rows"]
            if rows:
                first = rows[0]
                if all(not c for c in first[:-1]) and any(first):
                    # 行そのものがページをまたいで分割されている → 直前の行のセルの続きとして結合
                    last = parent["rows"][-1]
                    for ci, c in enumerate(first):
                        last[ci] = last[ci] + c
                    rows = rows[1:]
            parent["rows"] += rows


def table_to_markdown(t):
    ncols = max(len(r) for r in t["rows"])
    out = []
    for ri, row in enumerate(t["rows"]):
        cells = ["<br>".join(join_lines(c)).replace("|", "\\|") for c in row]
        cells += [""] * (ncols - len(cells))
        out.append("| " + " | ".join(cells) + " |")
        if ri == 0:
            out.append("|" + "|".join("---" for _ in cells) + "|")
    return out


# ---------------------------------------------------------------------------
# ページの読み取り (ページ単体で決まる処理)
# ---------------------------------------------------------------------------
def read_page(raw_page, pi, dropped):
    page = raw_page.dedupe_chars(tolerance=1)                        # 二重描画された文字を除去
    H, W = float(page.height), float(page.width)
    top_lim, bot_lim = H * BAND_RATIO, H * (1 - BAND_RATIO)

    chars = []
    for c in page.chars:
        if HEADER_BOTTOM is not None and c["top"] < HEADER_BOTTOM:
            continue
        if FOOTER_TOP is not None and c["top"] >= FOOTER_TOP:
            continue
        chars.append(dict(c, text=norm_text(c["text"])))
    all_lines = build_lines(chars)
    fig_caps = [l for l in all_lines if CAP_FIG_RE.match(l["text"])]
    all_caps = [l for l in all_lines if is_caption(l["text"])]

    # 表: 罫線だけの実表を採用。ヘッダー/フッター帯にある表は対象外 (文字は本文行として扱う)
    real = []
    for t in sorted(page.find_tables(TABLE_SETTINGS), key=lambda t: t.bbox[1]):
        cy = (t.bbox[1] + t.bbox[3]) / 2
        if top_lim <= cy <= bot_lim and is_real_table(page, t, fig_caps):
            real.append(t)
    real_boxes = [t.bbox for t in real]
    tables = [extract_table(t, chars, pi) for t in real]
    items = [(t["top"], "table", t) for t in tables]

    # 図: 本体 (領域内の文字・図形) は捨て、段落を結合しないよう区切りだけ置く
    figs = find_figures(page, real_boxes, fig_caps, all_caps, all_lines, top_lim, bot_lim)
    items += [(f[1], "break", None) for f in figs]
    fig_chars = [c for c in chars if any(inside(c, f, FIG_TEXT_PAD) for f in figs)
                 and not any(inside(c, b, 0.5) for b in real_boxes)]
    for l in build_lines(fig_chars):
        dropped.append((pi + 1, "図の中", l["text"]))

    # 本文: 表・図の外にある文字だけを行にする
    body = [c for c in chars
            if not any(inside(c, b, 0.5) for b in real_boxes)
            and not any(inside(c, f, FIG_TEXT_PAD) for f in figs)]
    for l in build_lines(body):
        l.update(pg=pi, band="top" if (l["top"] + l["bottom"]) / 2 < top_lim
                 else "bottom" if (l["top"] + l["bottom"]) / 2 > bot_lim else None)
        items.append((l["top"], "line", l))
    return dict(h=H, w=W, items=sorted(items, key=lambda x: x[0]), tables=tables)


# ---------------------------------------------------------------------------
# 文書全体の処理
# ---------------------------------------------------------------------------
def _key(text):
    return re.sub(r"[0-9０-９]+", "#", re.sub(r"\s+", "", text))


def drop_furniture(pages, dropped):
    """ヘッダー・フッター・ページ番号。上下の帯にある行のうち、ページ番号の書式のもの、
    または数字を無視して半数以上のページ (最低 2 ページ) に現れるものを除外する"""
    band = [(pi, l) for pi, p in enumerate(pages) for _, k, l in p["items"] if k == "line" and l["band"]]
    count = Counter()
    for pi in range(len(pages)):
        count.update({_key(l["text"]) for q, l in band if q == pi})
    need = max(2, math.ceil(len(pages) * 0.5))
    for pi, l in band:
        if PAGENO_RE.match(l["text"]) or count[_key(l["text"])] >= need:
            l["drop"] = "ヘッダー/フッター"
            dropped.append((pi + 1, l["drop"], l["text"]))


def body_lines(pages):
    return [l for p in pages for _, k, l in p["items"] if k == "line" and not l.get("drop")]


def drop_footnotes(pages, body_size, dropped):
    """各ページ下部で、本文より小さい文字の行が下から連続している範囲を脚注として除外する。
    表題 (図1 など) の行に当たったらそこで止める"""
    for pi, p in enumerate(pages):
        lines = sorted((l for l in (x for _, k, x in p["items"] if k == "line") if not l.get("drop")),
                       key=lambda l: l["top"])
        for l in reversed(lines):
            if l["top"] < p["h"] * FOOTNOTE_MIN_TOP_RATIO or is_caption(l["text"]) \
                    or l["size"] > body_size * FOOTNOTE_SIZE_RATIO:
                break
            l["drop"] = "脚注"
            dropped.append((pi + 1, "脚注", l["text"]))


def percentile(values, q):
    v = sorted(values)
    return v[min(len(v) - 1, int(len(v) * q))]


def estimate_layout(lines):
    """本文の左端・右端・行送りを本文行から推定する"""
    xs = [l["x1"] for l in lines if len(l["text"]) >= 10]
    if BODY_RIGHT is not None:
        right = BODY_RIGHT
    elif xs:
        bins = Counter(round(x / 2) * 2 for x in xs)
        common = [b for b, n in bins.items() if n >= max(3, int(len(xs) * 0.03))]
        right = max(common) if common else percentile(xs, 0.95)     # 複数行が揃う最も右の位置
    else:
        right = None
    left = percentile([l["x0"] for l in lines], 0.05) if lines else 0
    return left, right


def estimate_pitch(pages):
    """本文の通常の行送り (同じ文字サイズで隣り合う行の top の差の中央値)"""
    d = []
    for p in pages:
        ls = sorted((l for _, k, l in p["items"] if k == "line" and not l.get("drop")), key=lambda l: l["top"])
        d += [b["top"] - a["top"] for a, b in zip(ls, ls[1:])
              if abs(a["size"] - b["size"]) < SIZE_TOL and 0 < b["top"] - a["top"] < 3 * b["size"]]
    return statistics.median(d) if len(d) >= 5 else None


def convert_pdf(pdf_path, output_path, drop_foot=DROP_FOOTNOTES, dropped_path=None):
    """PDF をテキストへ変換して保存し、変換後のテキストを返す"""
    dropped, pages = [], []
    with pdfplumber.open(pdf_path) as pdf:
        for pi, raw in enumerate(pdf.pages):
            pages.append(read_page(raw, pi, dropped))
            raw.flush_cache()

    # 1. ヘッダー・フッター → 2. 本文サイズ → 3. 脚注
    drop_furniture(pages, dropped)
    sizes = Counter()
    for l in body_lines(pages):
        sizes[round(l["size"], 1)] += len(l["text"])
    body_size = sizes.most_common(1)[0][0] if sizes else 10.0
    if drop_foot:
        drop_footnotes(pages, body_size, dropped)

    # 4. 本文の右端・行送りの推定 → 各行の「行末まで達しているか」
    lines = body_lines(pages)
    left, right = estimate_layout(lines)
    pitch = estimate_pitch(pages)
    tol = BODY_TOL_EM * body_size
    latin_tol = max(tol, LATIN_TOL_RATIO * ((right or 0) - left))
    for p in pages:
        for _, k, l in p["items"]:
            if k == "line":
                latin_end = l["text"][-1:].isascii() and (l["text"][-1:].isalpha() or l["text"][-1:] == "-")
                l["reach"] = right is not None and l["x1"] >= right - (latin_tol if latin_end else tol)

    # 5. 継続表の結合
    link_continued_tables(pages)
    merge_continued_tables(pages)

    # 6. 出力の組み立て: 表・図で本文を区切り、区切りごとに継続行を結合する。
    #    ページ境界は区切りにしないので、ページをまたぐ文も結合される。
    out, seg = [], []

    def flush():
        out.extend(join_lines(seg, pitch))
        seg.clear()

    for p in pages:
        for _, kind, pl in p["items"]:
            if kind == "line":
                if not pl.get("drop"):
                    seg.append(pl)
            elif kind == "break":
                flush()
            elif not pl["cont"]:                                     # 先頭ページの表: 結合済みの表をここで出力
                flush()
                if out and out[-1] != "" and not CAP_TBL_RE.match(out[-1]):
                    out.append("")                                   # 表の前に空行 (表題の直下は除く)
                out.extend(table_to_markdown(pl))
                out.append("")
            else:
                flush()                                              # 継続表は出力済みなので区切りのみ
    flush()
    while out and out[-1] == "":
        out.pop()

    text = "\n".join(out) + "\n"
    Path(output_path).write_text(text, encoding="utf-8")

    # 点検用の情報
    n = Counter(reason for _, reason, _ in dropped)
    print(f"[推定値] 本文サイズ={body_size}pt 左端={left:.1f} 右端={right if right is None else round(right, 1)} "
          f"行送り={pitch if pitch is None else round(pitch, 1)}", file=sys.stderr)
    print("[除外] " + (" / ".join(f"{k} {v}行" for k, v in n.items()) or "なし"), file=sys.stderr)
    if "(cid:" in text:
        print("[警告] (cid:N) が含まれています。フォントの文字対応が無く、文字が取り出せていません。"
              "OCR が必要な PDF の可能性があります。", file=sys.stderr)
    if dropped_path:
        Path(dropped_path).write_text(
            "".join(f"p.{pg}\t{reason}\t{t}\n" for pg, reason, t in dropped), encoding="utf-8")
    return text


def main(argv=None):
    ap = argparse.ArgumentParser(description="PDF をフラットなテキスト (表のみ Markdown) へ変換する")
    ap.add_argument("pdf")
    ap.add_argument("txt", nargs="?", help="出力先 (省略時は PDF と同じ場所に .txt)")
    ap.add_argument("--keep-footnotes", action="store_true", help="脚注を除外しない")
    ap.add_argument("--dropped", metavar="FILE", help="除外した文字列を理由付きで書き出す")
    a = ap.parse_args(argv)
    src = Path(a.pdf)
    dst = Path(a.txt) if a.txt else src.with_suffix(".txt")
    convert_pdf(str(src), str(dst), drop_foot=not a.keep_footnotes, dropped_path=a.dropped)
    print(f"変換完了: {dst}")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PDF をフラットなテキスト (表のみ Markdown) へ変換する。pdfplumber 使用。

使い方:
    python pdf2txt_plumber.py XXX.pdf [XXX.txt]
    出力を省略すると、入力と同じ場所に XXX.txt を作成する。

必要なもの:
    pip install pdfplumber

出力の仕様:
    ・見出し・章・節・箇条書きは、フラットなテキストのまま (記号の付与・除去はしない)
    ・表は Markdown 表 (「|」「-」区切り)。セル内の改行は <br>、結合セルは空欄
    ・ページをまたぐ表は、繰り返される見出し行を除いて 1 つの表に結合
    ・文字修飾 (下線・太字) は無視 (テキストとして抽出するだけなので付かない)
    ・ヘッダー・フッター・ページ番号は出力しない
    ・表・図の表題 (キャプション) は出力する
    ・図・画像の本体 (図の中の文字・図形) は出力しない
    ・文が次行へ続く場合は改行を削除して結合。見出しのみの行・文末・段落末の改行は保持

【重要】判定に使う数値 (下の「調整値」) は、A4・本文 10.6pt・日本語の公文書 (行末が右端で
揃う体裁) の PDF で調整したもの。別レイアウトの PDF では調整値の見直しが必要。
"""

import re
import sys
from pathlib import Path

import pdfplumber

# ---------------------------------------------------------------------------
# 調整値 (PDF のレイアウトに依存する)
# ---------------------------------------------------------------------------
HEADER_BOTTOM = 70    # この y (pt) より上はヘッダー領域として除外
FOOTER_TOP = 762      # この y (pt) 以降はフッター (ページ番号) 領域として除外
BODY_RIGHT = 525      # 本文の右端 x (pt)。実測の最頻値
BODY_TOL = 24         # 右端からこの距離以内なら「行末まで達している」(約 2 字強。禁則処理の押し出し分)
CELL_PAD = 6          # 表セル右端の内側余白 (pt)
CELL_TOL = 24         # 表セル内での「行末まで達している」許容幅 (pt)
CONT_TOP = 100   # 継続表の判定: ページ上端からこの y 未満で始まる表を候補にする
PREV_BOTTOM = 700     # 継続表の判定: 前ページの表がこの y より下で終わっていること
# 表の罫線検出。罫線が細い矩形の集まりで描かれ、実際の縦罫が約 5.4pt 間隔で複数本に
# 分かれて検出されるため、列が増えないよう許容値を 6pt にしている
TABLE_SETTINGS = dict(vertical_strategy="lines", horizontal_strategy="lines",
                      snap_tolerance=6, join_tolerance=6, intersection_tolerance=6)

# ---------------------------------------------------------------------------
# 正規表現
# ---------------------------------------------------------------------------
CAP_RE = re.compile(r"^\s*([図表])\s*(\d+)\s*[．.]")          # 「図 1．」「表2．」で始まる表題
SENT_END = re.compile(r"[。．.!?！？][」』）)”’]*$")           # 文末 (閉じ括弧を許容)
COMMA_END = re.compile(r"[、，,]$")                           # 読点: 文の途中 (手動改行でも結合)
ASCII_AN = re.compile(r"[A-Za-z0-9]")
# 次行が「新しい項目・見出し」の始まりなら結合しない
MARK = re.compile(
    r"^(?:[・●○■□◆◇▪•※★☆▶▷◎]"                               # 記号の箇条書き・注記
    r"|[①-⑳⑴-⒇]"                                             # ①②…
    r"|[（(]\s*[0-9０-９a-zA-Zア-ンあ-ん一二三四五六七八九十]+\s*[）)]"   # (1) (ア)
    r"|[0-9０-９]{1,2}[.．)）](?![0-9０-９])\s*\S"                 # 1. 2) (ただし 6.1 のような小数は除く)
    r"|[0-9０-９]{1,2}[\s　]+\S"                                # 「10 プロジェクト管理」型の番号見出し
    r"|[ア-ン][\s　])")                                        # 「ア 機器仕様」


# ---------------------------------------------------------------------------
# 文字 → 行
# ---------------------------------------------------------------------------
def build_lines(chars, ytol=4):
    """文字群を行に組み立てる。

    空白は PDF 内に実在する空白文字だけを使い、見た目の字間では挿入しない
    (「令和 8 年」のような余計な空白を避けるため)。フォントが違うと同じ行でも
    top が約 2pt ずれるので、ytol で許容する。
    """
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
            text=re.sub(r"[ \t]+", " ", "".join(c["text"] for c in r)).strip(),
            x0=min(c["x0"] for c in real), x1=max(c["x1"] for c in real),
            top=min(c["top"] for c in real), bottom=max(c["bottom"] for c in real)))
    return lines


def inside(o, box, pad=0):
    """o (文字・図形) の中心が box=(x0, top, x1, bottom) の内側にあるか"""
    cx, cy = (o["x0"] + o["x1"]) / 2, (o["top"] + o["bottom"]) / 2
    return box[0] - pad <= cx <= box[2] + pad and box[1] - pad <= cy <= box[3] + pad


# ---------------------------------------------------------------------------
# 継続行の結合
# ---------------------------------------------------------------------------
def merge(a, b):
    """2 行を結合。英数字どうしが接する場合だけ半角空白を入れる (欧文の語区切り)"""
    if ASCII_AN.match(a[-1]) and ASCII_AN.match(b[0]):
        return a + " " + b
    return a + b


def join_lines(lines):
    """lines: dict(text, reach) のリスト。文が続く行だけ結合して文字列のリストを返す。

    次の行へ結合する条件 (すべて満たす場合):
      ・行が右端まで達している (reach)、または読点で終わっている
      ・文末記号 (。など) で終わっていない
      ・次の行が項目記号・見出し番号で始まっていない
    見出しのみの行・箇条書き項目・文末・段落末は、右端に達しないか、文末記号で終わる
    ため、この条件に当てはまらず改行が保持される。
    """
    out, buf, buf_reach = [], None, False
    for l in lines:
        t = l["text"]
        if buf is not None and (buf_reach or COMMA_END.search(buf)) \
                and not SENT_END.search(buf) and not MARK.match(t):
            buf, buf_reach = merge(buf, t), l["reach"]
        else:
            if buf is not None:
                out.append(buf)
            buf, buf_reach = t, l["reach"]
    if buf is not None:
        out.append(buf)
    return out


# ---------------------------------------------------------------------------
# 表・図の判定
# ---------------------------------------------------------------------------
def is_real_table(page, table, caps):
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
    return not any(c["text"].startswith("図") and 0 <= c["top"] - box[3] <= 40 for c in caps)


def find_figures(page, real_boxes, all_lines):
    """表の外にある図形・画像を近接するものどうしでまとめ、図の領域 (bbox) のリストを返す"""
    cap_ranges = [(c["top"] - 3, c["bottom"] + 5) for c in all_lines if CAP_RE.match(c["text"])]
    clusters = []
    for o in page.rects + page.lines + page.curves + page.images:
        if o["top"] < HEADER_BOTTOM or o["top"] >= FOOTER_TOP:
            continue
        if any(inside(o, b, 1) for b in real_boxes):
            continue                                                # 表の罫線
        if any(a <= (o["top"] + o["bottom"]) / 2 <= b for a, b in cap_ranges):
            continue                                                # 表題の下線
        box = [o["x0"], o["top"], o["x1"], o["bottom"]]
        near = [c for c in clusters
                if not (box[0] > c[2] + 8 or box[2] < c[0] - 8 or box[1] > c[3] + 8 or box[3] < c[1] - 8)]
        for c in near:
            clusters.remove(c)
            box = [min(box[0], c[0]), min(box[1], c[1]), max(box[2], c[2]), max(box[3], c[3])]
        clusters.append(box)
    return [c for c in clusters if (c[2] - c[0]) > 30 and (c[3] - c[1]) > 20]


# ---------------------------------------------------------------------------
# 表 → Markdown
# ---------------------------------------------------------------------------
def extract_table(page, table, chars, hdr, cont, prev_obj):
    """表をセル単位で読み取る。cont=True は前ページからの継続表"""
    rows = []
    for row in table.rows:
        cells = []
        for box in row.cells:
            if box is None:                                          # 結合セルの 2 行目以降
                cells.append([])
                continue
            lines = build_lines([c for c in chars if inside(c, box)])
            limit = box[2] - CELL_PAD - CELL_TOL
            cells.append([dict(text=l["text"], reach=l["x1"] >= limit) for l in lines])
        rows.append(cells)
    return dict(page=page.page_number, hdr=hdr, bottom=table.bbox[3], rows=rows,
                cont=cont, parent=prev_obj)


def merge_continued_tables(tables):
    """継続表を、先頭ページの表へ結合する"""
    for t in tables:
        if not t["cont"]:
            continue
        parent, rows = t["parent"], t["rows"][1:]                    # 繰り返された見出し行を除去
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
    out = []
    for ri, row in enumerate(t["rows"]):
        cells = ["<br>".join(join_lines(c)).replace("|", "\\|") for c in row]
        out.append("| " + " | ".join(cells) + " |")
        if ri == 0:
            out.append("|" + "|".join("---" for _ in cells) + "|")
    return out


# ---------------------------------------------------------------------------
# 変換本体
# ---------------------------------------------------------------------------
def convert_pdf(pdf_path, output_path):
    """PDF をテキストへ変換して保存し、変換後のテキストを返す"""
    pages, tables = [], []     # pages: ページごとの (top, 種別, 内容)、tables: 全ページの表
    prev = None                # 直前に見つけた実表 (継続表の判定用)

    with pdfplumber.open(pdf_path) as pdf:
        for pi, raw_page in enumerate(pdf.pages):
            page = raw_page.dedupe_chars(tolerance=1)                # 二重描画された文字を除去
            chars = [c for c in page.chars if HEADER_BOTTOM <= c["top"] < FOOTER_TOP]  # ヘッダー・フッター除外
            all_lines = build_lines(chars)
            caps = [l for l in all_lines if CAP_RE.match(l["text"])]

            # 表: 実表だけを採用。見出し行が前ページ末尾の表と同じなら継続表
            real = []
            for t in page.find_tables(TABLE_SETTINGS):
                if not is_real_table(page, t, caps):
                    continue
                hdr = [re.sub(r"\s+", "", c or "") for c in t.extract()[0]]
                cont = bool(t.bbox[1] < CONT_TOP and prev and prev["page"] == pi - 1
                            and prev["bottom"] > PREV_BOTTOM and hdr == prev["hdr"])
                real.append((t, hdr, cont))
            real_boxes = [t.bbox for t, _, _ in real]

            items = []         # (top, 種別, 内容)。種別: table / break / line
            for t, hdr, cont in real:
                obj = extract_table(page, t, chars, hdr, cont, prev["obj"] if cont else None)
                obj["obj"] = obj["parent"] if cont else obj
                prev = dict(page=pi, hdr=hdr, bottom=t.bbox[3], obj=obj["obj"])
                tables.append(obj)
                items.append((t.bbox[1], "table", obj))

            # 図: 本体 (領域内の文字・図形) は捨て、段落を結合しないよう区切りだけ置く
            figs = find_figures(page, real_boxes, all_lines)
            items += [(f[1], "break", None) for f in figs]

            # 本文: 表・図の外にある文字だけを行にする
            body = [c for c in chars
                    if not any(inside(c, b, 0.5) for b in real_boxes)
                    and not any(inside(c, f, 1) for f in figs)]
            for l in build_lines(body):
                items.append((l["top"], "line",
                              dict(text=l["text"], reach=l["x1"] >= BODY_RIGHT - BODY_TOL)))
            pages.append(sorted(items, key=lambda x: x[0]))

    merge_continued_tables(tables)

    # 出力の組み立て: 表・図で本文を区切り、区切りごとに継続行を結合する。
    # ページ境界は区切りにしないので、ページをまたぐ文も結合される。
    out, seg = [], []

    def flush():
        nonlocal seg
        out.extend(join_lines(seg))
        seg = []

    for items in pages:
        for _, kind, pl in items:
            if kind == "line":
                seg.append(pl)
            elif kind == "break":
                flush()
            elif not pl["cont"]:                                     # 先頭ページの表: 結合済みの表をここで出力
                flush()
                if out and out[-1] != "" and not re.match(r"^表\s*\d+\s*[．.]", out[-1]):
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
    return text


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("使い方: python pdf2txt_plumber.py XXX.pdf [XXX.txt]")
    src = Path(sys.argv[1])
    dst = Path(sys.argv[2]) if len(sys.argv) > 2 else src.with_suffix(".txt")
    convert_pdf(str(src), str(dst))
    print(f"変換完了: {dst}")

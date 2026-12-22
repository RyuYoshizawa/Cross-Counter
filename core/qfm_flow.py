"""
qfm_flow.py
新しい社内システム（qfm＝Question Form Maker）が出力する分岐ファイル（`<名前>_flow.json`、
format="qfm-flow"）を読み、回答者ごとに「その設問が本来表示された（＝対象だった）か」を求める
（Streamlit非依存、2026-12-22、qfm側の連携仕様書をもとに実装）。

**なぜ必要か**: 旧システムのフォームHTMLにある分岐は「選択肢Xを選ぶと次のk問を飛ばす」だけだが、
qfmには①1画面に複数の質問、②強制ジャンプ、③回答の終了（スクリーンアウト）、④表示条件
（旧「●」）があり、前提条件（condition_entry_id/condition_values、SPEC 5.4.3）の1段の形では
表せない。そこで、qfmの回答画面と同じ手順で「回答者が通った画面・見た質問」を行ごとに求め、
その結果を、行ごとの隠し列（`_elig_Q<番号>`、True=対象）としてRAWデータに持たせる。
`core.cross_execute._eligible_total`がこの列を数えて回答率の分母（対象者数）にする。
母数（base）は従来どおり「セルに回答があった数」だけで決まるので、集計値自体は変わらない。

**用語（qfm仕様）**: 見ていない画面の質問＝「非該当」、見た画面で答えが無い質問＝「無回答」。
このモジュールが決めるのは「見た（表示された）かどうか」だけ。
"""

from __future__ import annotations

import json

ELIGIBLE_PREFIX = '_elig_'
FLOW_FORMAT = 'qfm-flow'
FLOW_VERSION = 1


def eligible_col(entry_id: str) -> str:
    """設問定義エントリID（Q<番号>）に対応する、行ごとの対象判定の隠し列名"""
    return f'{ELIGIBLE_PREFIX}{entry_id}'


def parse_flow(text: str) -> dict:
    """分岐ファイル（JSON文字列）を読んで検査する。形式が違えばValueError。"""
    try:
        flow = json.loads(text.lstrip('\ufeff'))
    except ValueError as e:
        raise ValueError(f'分岐ファイルをJSONとして読めません: {e}') from e
    if not isinstance(flow, dict) or flow.get('format') != FLOW_FORMAT:
        raise ValueError('分岐ファイルの形式が違います（format が "qfm-flow" ではありません）。')
    if flow.get('version') != FLOW_VERSION:
        raise ValueError(f'分岐ファイルのバージョン（{flow.get("version")}）に未対応です（対応: {FLOW_VERSION}）。')
    for key in ('columns', 'pages'):
        if not isinstance(flow.get(key), list):
            raise ValueError(f'分岐ファイルに「{key}」がありません。')
    flow.setdefault('jumps', [])
    flow.setdefault('forced_jumps', [])
    flow.setdefault('show_if', [])
    return flow


class FlowModel:
    """分岐ファイルを、回答者ごとの判定に使いやすい形にしたもの"""

    def __init__(self, flow: dict):
        self.flow = flow
        self.columns = {c['no']: c for c in flow['columns']}
        self.page_of = {n: c['page'] for n, c in self.columns.items()}
        # 画面ごとの「質問」（記入欄の列は親の質問で判定するので除く）
        self.questions = {p['no']: [n for n in p['columns'] if 'parent' not in self.columns[n]]
                          for p in flow['pages']}
        self.n_pages = len(flow['pages'])
        self.show_if = {s['column']: s['any'] for s in flow['show_if']}
        self.forced = {f['page']: f['skip_pages'] for f in flow['forced_jumps']}
        self.jumps = flow['jumps']

    # ---- 回答者ごとの判定（qfm仕様書の visited_pages と同じ） ----

    def _page_hidden(self, page: int, ans: dict[int, set[int]]) -> bool:
        """着いたとき、画面の質問がすべて表示条件で隠れるか（前の画面の回答だけで判定）"""
        for n in self.questions[page]:
            if n not in self.show_if:
                return False
            if any(self.page_of[c['column']] < page and ans.get(c['column'], set()) & set(c['values'])
                   for c in self.show_if[n]):
                return False
        return True

    def visited_pages(self, ans: dict[int, set[int]]) -> list[int]:
        """回答者が通った画面の番号。ans: {列番号: 選んだ選択肢の番号の集合}"""
        visited: list[int] = []
        p = 1
        guard = 0
        while p <= self.n_pages and guard < 10 * self.n_pages + 10:
            guard += 1
            if self._page_hidden(p, ans):
                p += 1
                continue
            visited.append(p)
            if p in self.forced:
                p += 1 + self.forced[p]
                continue
            nxt = p + 1
            for j in self.jumps:
                if j['page'] == p and ans.get(j['column'], set()) & set(j['values']):
                    if j.get('end'):
                        return visited
                    nxt = p + 1 + j['skip_pages']
                    break
            p = nxt
        return visited

    def eligible_columns(self, ans: dict[int, set[int]]) -> dict[int, bool]:
        """列番号 → その回答者に、その質問が表示されたか（記入欄の列は親の質問と同じ）"""
        visited = set(self.visited_pages(ans))
        shown: dict[int, bool] = {}
        for n, col in self.columns.items():
            q = col.get('parent', n)
            if self.page_of.get(q) not in visited:
                shown[n] = False
                continue
            rules = self.show_if.get(q)
            shown[n] = True if not rules else any(
                ans.get(c['column'], set()) & set(c['values']) for c in rules
            )
        return shown

    # ---- 「回答条件あり」の説明文（列ごと） ----

    def conditional_columns(self) -> set[int]:
        """全員が対象にならない可能性のある列（分岐・表示条件の影響を受ける列）"""
        affected: set[int] = set()
        pages_hit: set[int] = set()
        for j in self.jumps:
            if j.get('end'):
                pages_hit.update(range(j['page'] + 1, self.n_pages + 1))
            else:
                pages_hit.update(range(j['page'] + 1, min(self.n_pages, j['page'] + j['skip_pages']) + 1))
        for page, skip in self.forced.items():
            pages_hit.update(range(page + 1, min(self.n_pages, page + skip) + 1))
        for n, col in self.columns.items():
            q = col.get('parent', n)
            if self.page_of.get(q) in pages_hit or q in self.show_if:
                affected.add(n)
        # 「質問がすべて隠れる画面を飛ばす」ため、表示条件のある質問だけの画面も含めて上で拾える
        return affected

    def note_for(self, no: int, option_label=None) -> str:
        """
        この質問が表示される条件の説明（設問定義の「n変化」欄・「回答条件あり」表示に使う）。
        option_label: (列番号, 選択肢の番号) → 選択肢の文字列。省略すると番号のまま出す。
        """
        col = self.columns[no]
        q = col.get('parent', no)
        page = self.page_of[q]
        name = lambda n: self.columns[n]['name']  # noqa: E731
        label = option_label or (lambda n, v: str(v))

        def values(column: int, vals: list[int]) -> str:
            return '」「'.join(label(column, v) for v in vals)

        parts: list[str] = []
        for j in self.jumps:
            if j.get('end'):
                if j['page'] < page:
                    parts.append(f'「{name(j["column"])}」で「{values(j["column"], j["values"])}」を選ぶと回答終了')
            elif j['page'] < page <= j['page'] + j['skip_pages']:
                parts.append(f'「{name(j["column"])}」で「{values(j["column"], j["values"])}」を選ぶとスキップ')
        for fpage, skip in self.forced.items():
            if fpage < page <= fpage + skip:
                parts.append(f'画面{fpage}の後は必ず飛ばす（強制ジャンプ）')
        if q in self.show_if:
            conds = ' または '.join(
                f'「{name(c["column"])}」が「{values(c["column"], c["values"])}」'
                for c in self.show_if[q]
            )
            parts.append(f'{conds}のときだけ表示')
        return '／'.join(parts[:4]) + ('／ほか' if len(parts) > 4 else '')

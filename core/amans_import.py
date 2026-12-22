"""
amans_import.py
社内システム（Questionary Form Maker）形式の「定義ファイル（_teigi.csv）＋回答CSV
（＋任意でフォームHTML）」を、Cross_Counterが既に扱えるGoogleフォーム相当の形（設問定義表
エントリ＋見出し付きRAWデータ）に変換する取込アダプタ（Streamlit非依存、2026-12-19、
ユーザー提供の実データP260130・P241220で形式を確認）。

**形式（実データで確認）**
- 定義ファイル: Shift-JIS、1行目は調査名、2行目以降は1行1設問で
  `設問文, 形式(SA/MA/FA), 選択肢1, 選択肢2, …`（行末は空欄で桁揃え）。先頭の「日時」はFA。
  「…_その他/具体的に」のFA列は親設問の直後に最初から独立している。マトリクス設問は選択肢が
  空欄（＝直前のSA/MAと同じ選択肢）。
- 回答CSV: ヘッダー行なし、列順は定義の行順、SA/MAは選択肢の**番号**（MAは`1,2,17`）、
  FAは文字。末尾に定義に無い列（モニターID・提供元コード）が付くが、外部の回答者を斡旋元へ
  報告するためのIDで集計には使わないため、取り込まずに無視する（ユーザーとの合意事項）。
- テスト行: 公開前の動作確認の回答は末尾の追加列が無く、列数が他と異なる（実データで確認）。
  自動削除はせず、不整合行として返し、タブ1で人が確認して除外する。
- フォームHTML（任意）: 「（必須）」表示と、分岐条件（スクリプト内の`eci`配列——「設問Nで
  選択肢[…]を選んだら次のk問をスキップ」）が機械的に読める。分岐は設問定義の前提条件
  （condition_entry_id/condition_values、SPEC 5.4.3）に自動変換する。
- 分岐ファイル（`_flow.json`、任意、新システムqfmが出力、2026-12-22）: 1画面に複数の質問・強制
  ジャンプ・回答の終了・表示条件など、HTMLの分岐では表せない動きまで含む。あればHTMLより優先し、
  回答者ごとの「その設問が表示されたか」を求めて行ごとの隠し列に持たせる（core/qfm_flow.py）。
"""

from __future__ import annotations

import csv
import io
import json
import re
from collections import Counter

import pandas as pd
from bs4 import BeautifulSoup

from core.qfm_flow import FlowModel, eligible_col, parse_flow
from core.question_definition import (
    FORMAT_FA,
    FORMAT_MA,
    FORMAT_SA,
    add_manual_entry,
    build_entries,
)

_MULTI_DELIM = ', '
_TIMESTAMP_NAMES = ('日時', 'タイムスタンプ', '回答日時')
_BR_PATTERN = re.compile(r'<\s*br\s*/?\s*>', re.IGNORECASE)


def decode_text(data: bytes) -> tuple[str, str]:
    """(テキスト, 検出した文字コード)。UTF-8を先に試し、失敗したらShift-JIS(cp932)とみなす。"""
    for enc in ('utf-8-sig', 'cp932'):
        try:
            return data.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return data.decode('utf-8', errors='replace'), 'utf-8'


def _clean_question_text(text: str) -> str:
    return _BR_PATTERN.sub(' ', text).strip()


def parse_teigi(data: bytes) -> dict:
    """
    定義ファイルを読む。戻り値: {'title': str, 'questions': [{'format','question_text',
    'short_question','options':[{'text','short'}],'n_note','required','is_timestamp',
    'inherited_options'}...]}。1つ目の設問が日時（FA）ならis_timestamp=True。
    """
    text, _ = decode_text(data)
    rows = [r for r in csv.reader(io.StringIO(text)) if any(c.strip() for c in r)]
    if len(rows) < 2:
        raise ValueError('定義ファイルに設問が見つかりません（2行以上必要です）。')
    title = rows[0][0].strip()

    questions: list[dict] = []
    prev_options: list[str] = []
    for r in rows[1:]:
        question_text = _clean_question_text(r[0])
        fmt = (r[1].strip().upper() if len(r) > 1 else '')
        if fmt not in (FORMAT_SA, FORMAT_MA, FORMAT_FA):
            raise ValueError(f'形式がSA/MA/FAではない行があります: 「{question_text[:30]}」（{r[1] if len(r) > 1 else ""}）')
        cells = [c.strip() for c in r[2:]]
        while cells and cells[-1] == '':
            cells.pop()
        options = [c if c else f'（選択肢{i}）' for i, c in enumerate(cells, 1)]
        inherited = False
        if fmt in (FORMAT_SA, FORMAT_MA):
            if not options and prev_options:
                options, inherited = list(prev_options), True
            elif options:
                prev_options = options
        else:
            options = []
        questions.append({
            'format': fmt, 'question_text': question_text, 'short_question': '',
            'options': [{'text': o, 'short': ''} for o in options],
            'n_note': '', 'required': False, 'is_timestamp': False, 'inherited_options': inherited,
        })
    if questions and questions[0]['format'] == FORMAT_FA and questions[0]['question_text'] in _TIMESTAMP_NAMES:
        questions[0]['is_timestamp'] = True
    return {'title': title, 'questions': questions}


def _unique_headers(names: list[str]) -> list[str]:
    seen: Counter = Counter()
    result = []
    for n in names:
        seen[n] += 1
        result.append(n if seen[n] == 1 else f'{n}（{seen[n]}）')
    return result


def build_raw(questions: list[dict], data: bytes, flow_model: FlowModel | None = None) -> dict:
    """
    回答CSVを、見出し付き・選択肢テキスト入りのRAWデータに変換する。
    戻り値: {'columns': [...], 'rows': [dict(_row_id付き)], 'encoding',
             'flagged': [{'row_id','timestamp','reason'}], 'warnings': [...]}。
    列数が最頻値と異なる行（公開前のテスト回答）はそのまま取り込み、flaggedとして返す
    ——除外の確定は人が行う（自動削除はしない）。
    flow_modelがあれば、回答者ごとに設問が表示されたかを求め、対象判定の隠し列（`_elig_Q<n>`、
    questionsの'_flow_no'を持つ設問のうち'_flow_eligible'のもの）を各行に足す。
    """
    text, encoding = decode_text(data)
    raw_rows = [r for r in csv.reader(io.StringIO(text)) if any(c.strip() for c in r)]
    if not raw_rows:
        raise ValueError('回答データが空です。')
    nq = len(questions)
    modal_len = Counter(len(r) for r in raw_rows).most_common(1)[0][0]
    if modal_len < nq:
        raise ValueError(
            f'回答データの列数（{modal_len}）が定義ファイルの設問数（{nq}）より少ないため、対応付けできません。'
            '定義ファイルと回答データの組み合わせを確認してください。'
        )
    # 定義に無い末尾の追加列（モニターID・提供元コード等）は取り込まず無視する。列数は
    # テスト行の検出（最頻値と異なる行）にだけ使う。
    headers = _unique_headers([q['question_text'] for q in questions])
    for q, h in zip(questions, headers):
        q['question_text'] = h  # 見出しと設問定義の設問文を一致させる（重複時の連番付与を反映）

    warnings: list[str] = []
    out_of_range = 0
    flagged: list[dict] = []
    records: list[dict] = []
    # 分岐ファイルの列番号 → questionsの添字（日時などの先頭列を除いた設問の並び）
    flow_index = {q['_flow_no']: i for i, q in enumerate(questions) if q.get('_flow_no')}
    elig_cols = {no: eligible_col(f'Q{no}') for no, i in flow_index.items() if questions[i].get('_flow_eligible')}
    for idx, r in enumerate(raw_rows):
        cells = [c.strip() for c in r]
        if len(cells) != modal_len:
            flagged.append({
                'row_id': idx, 'timestamp': cells[0] if cells else '',
                'reason': f'列数が他の行と異なります（{len(cells)}列、通常{modal_len}列）。公開前のテスト回答の可能性があります。',
            })
        cells = (cells + [''] * modal_len)[:modal_len]
        rec: dict = {}
        for i, q in enumerate(questions):
            value = cells[i]
            if q['format'] in (FORMAT_SA, FORMAT_MA) and value:
                opts = [o['text'] for o in q['options']]
                mapped = []
                for p in value.split(','):
                    p = p.strip()
                    if not p:
                        continue
                    if p.isdigit() and 1 <= int(p) <= len(opts):
                        mapped.append(opts[int(p) - 1])
                    else:
                        mapped.append(p)
                        out_of_range += 1
                value = _MULTI_DELIM.join(mapped)
            rec[headers[i]] = value
        if flow_model is not None and elig_cols:
            ans: dict[int, set[int]] = {}
            for no, i in flow_index.items():
                if questions[i]['format'] in (FORMAT_SA, FORMAT_MA):
                    ans[no] = {int(p) for p in (x.strip() for x in cells[i].split(',')) if p.isdigit()}
            shown = flow_model.eligible_columns(ans)
            for no, col in elig_cols.items():
                rec[col] = bool(shown.get(no, True))
        records.append(rec)

    if out_of_range:
        warnings.append(
            f'選択肢の範囲外の番号が{out_of_range}セルありました（番号のまま取り込みました。'
            '集計では「その他」として扱われます）。定義ファイルと回答データの対応を確認してください。'
            '（列数が異なるテスト行に由来する場合は、除外すれば解消します）'
        )
    for q in questions:
        if any(_MULTI_DELIM in o['text'] for o in q['options']):
            warnings.append(f'選択肢に「, 」を含む設問があります（複数選択の区切りと衝突します）: 「{q["question_text"][:30]}」')
    df = pd.DataFrame(records, columns=[*headers, *elig_cols.values()])
    df.insert(0, '_row_id', range(len(df)))
    return {
        'columns': headers, 'rows': df.to_dict('records'), 'encoding': encoding,
        'flagged': flagged, 'warnings': warnings,
    }


def parse_form_html(html_text: str) -> dict:
    """
    フォームHTMLから「必須」と分岐条件を読む。戻り値: {'num_questions': int|None,
    'required': {設問番号: bool}, 'skip_rules': [{'gate': int, 'values': [選択肢番号], 'skip': int,
    'targets': [設問番号]}], 'multi_question_pages': 1画面に複数設問のある画面の数}。設問番号は
    HTMLのname="Q<N>"（テキスト入力欄も1つの番号を持つ——定義ファイルのFA行と1対1に対応する）。
    """
    soup = BeautifulSoup(html_text, 'html.parser')
    num_el = soup.find('input', attrs={'name': '_num_questions'})
    num_questions = int(num_el['value']) if num_el and str(num_el.get('value', '')).isdigit() else None

    # 画面（que_block）ごとの設問番号。社内システムは1画面1設問、qfmは1画面に複数の設問が入る。
    # 「次のk問（k画面）を飛ばす」は、どちらも「後続の画面k個ぶんの設問」として同じ式で扱える。
    pages: list[list[int]] = []
    required: dict[int, bool] = {}
    for blk in soup.find_all('div', id=re.compile(r'^que_block_\d+$')):
        qnos: list[int] = []
        for dl in blk.find_all('dl', id=re.compile(r'^qno_\d+$')):
            qno = int(dl['id'].split('_')[1])
            qnos.append(qno)
            required[qno] = dl.find(class_='question_hissu') is not None
        if qnos:
            pages.append(qnos)
    page_of = {qno: pos for pos, qnos in enumerate(pages) for qno in qnos}

    rules: list[dict] = []
    m = re.search(r'var\s+eci\s*=\s*(\[.*?\]);', html_text, re.S)
    if m:
        try:
            eci = json.loads(m.group(1))
        except ValueError:
            eci = []
        for idx, entry_rules in enumerate(eci):
            gate = idx + 1
            for rule in entry_rules:
                if len(rule) != 2 or gate not in page_of:
                    continue
                values, skip = rule
                pos = page_of[gate]
                targets = [q for qnos in pages[pos + 1: pos + 1 + int(skip)] for q in qnos]
                rules.append({'gate': gate, 'values': list(values), 'skip': int(skip), 'targets': targets})
    return {'num_questions': num_questions, 'required': required, 'skip_rules': rules,
            'multi_question_pages': sum(1 for qnos in pages if len(qnos) > 1)}


def _apply_html_info(questions: list[dict], html_info: dict) -> list[str]:
    """
    HTML由来の「必須」・分岐条件を、定義ファイルの設問（日時を除く、設問番号1始まり）に反映する。
    分岐は前提条件（condition_entry_id/condition_values）に変換する——複数の規則が同じ設問に
    かかる場合は、直前の（設問番号が最大の）ゲート設問だけを使う: 上流でスキップされた回答者は
    ゲート設問自体も空欄になり、条件に一致しないため、1段で連鎖的な分岐も正しく扱える
    （SPEC 5.4.3の「再帰的な解決は不要」と同じ理由）。戻り値は警告文のリスト。
    """
    warnings: list[str] = []
    body = [q for q in questions if not q['is_timestamp']]
    n_expected = html_info.get('num_questions')
    if n_expected is not None and n_expected != len(body):
        return [f'フォームHTMLの設問数（{n_expected}）が定義ファイルの設問数（{len(body)}）と一致しないため、'
                '必須・分岐条件は反映しませんでした。']

    for qno, req in html_info['required'].items():
        if 1 <= qno <= len(body):
            body[qno - 1]['required'] = bool(req)

    best: dict[int, dict] = {}
    for rule in html_info['skip_rules']:
        for t in rule['targets']:
            if t not in best or rule['gate'] > best[t]['gate']:
                best[t] = rule
    for target, rule in best.items():
        if not (1 <= target <= len(body) and 1 <= rule['gate'] <= len(body)):
            continue
        gate_q, target_q = body[rule['gate'] - 1], body[target - 1]
        if gate_q['format'] not in (FORMAT_SA, FORMAT_MA) or not gate_q['options']:
            continue
        accepted = [o['text'] for i, o in enumerate(gate_q['options'], 1) if i not in rule['values']]
        skipped = [gate_q['options'][i - 1]['text'] for i in rule['values'] if 1 <= i <= len(gate_q['options'])]
        if not accepted:
            continue
        target_q['_condition'] = {'gate_q': rule['gate'], 'values': accepted}
        target_q['n_note'] = (
            f'フォームの分岐設定: 「{gate_q["question_text"][:30]}」で'
            f'「{"」「".join(s[:20] for s in skipped)}」を選ぶとスキップされる'
        )
    return warnings


def _apply_flow(questions: list[dict], flow: dict) -> tuple[FlowModel, int]:
    """
    分岐ファイル（qfm、core/qfm_flow.py）の「必須」と表示条件を設問に反映する。列番号は、日時を除く
    設問の並び（1始まり）と同じ。数や設問名が合わなければ、別の調査のファイルの可能性が高いので
    ValueErrorにする（黙って誤った分岐を載せない）。戻り値: (FlowModel, 条件のある設問数)。
    """
    body = [q for q in questions if not q['is_timestamp']]
    columns = flow['columns']
    if len(columns) != len(body):
        raise ValueError(
            f'分岐ファイルの列数（{len(columns)}）が定義ファイルの設問数（{len(body)}）と一致しません。'
            '同じ調査のファイルか確認してください。'
        )
    for c, q in zip(columns, body):
        if _clean_question_text(c.get('name', '')) != q['question_text']:
            raise ValueError(
                f'分岐ファイルの{c.get("no")}番目の設問名「{c.get("name", "")[:30]}」が、定義ファイルの'
                f'「{q["question_text"][:30]}」と違います。同じ調査のファイルか確認してください。'
            )
    model = FlowModel(flow)

    def option_label(no: int, value: int) -> str:
        opts = body[no - 1]['options']
        return opts[value - 1]['text'][:20] if 1 <= value <= len(opts) else str(value)

    conditional = model.conditional_columns()
    for c, q in zip(columns, body):
        no = c['no']
        q['_flow_no'] = no
        q['required'] = bool(c.get('required', False))
        if no in conditional:
            q['_flow_eligible'] = True
            q['eligible_note'] = model.note_for(no, option_label)
            q['n_note'] = f'フォームの分岐設定: {q["eligible_note"]}'
    return model, len(conditional)


def build_entries_from_form(questions: list[dict]) -> list[dict]:
    """
    parse_teigiで得た設問（短縮ラベル・必須・分岐を反映済み）から設問定義表のエントリを作る。
    日時（タイムスタンプ）は既存のGoogleフォーム取込と同じく固定ID 'time' で先頭に置き、残りは
    Q1, Q2, …（＝フォームHTMLのQ番号と同じ番号）を振る。
    """
    body = [q for q in questions if not q['is_timestamp']]
    llm_questions = [
        {k: q[k] for k in ('format', 'question_text', 'short_question', 'options', 'n_note', 'required')}
        for q in body
    ]
    entries = build_entries(llm_questions)
    for i, q in enumerate(body):
        cond = q.get('_condition')
        if cond:
            entries[i]['condition_entry_id'] = f'Q{cond["gate_q"]}'
            entries[i]['condition_values'] = list(cond['values'])
        if q.get('_flow_eligible'):
            # 行ごとの対象判定（RAWの隠し列）で回答率の分母を数える（core/qfm_flow.py）
            entries[i]['eligible_col'] = eligible_col(entries[i]['id'])
            entries[i]['eligible_note'] = q['eligible_note']
    for q in questions:
        if q['is_timestamp']:
            entries = add_manual_entry(
                entries, question_text=q['question_text'], format=FORMAT_FA,
                short_question=q['question_text'], option_texts=[], at_start=True, entry_id='time',
            )
            break
    return entries


def import_amans(teigi_bytes: bytes, data_bytes: bytes, html_text: str | None = None,
                 short_label_fn=None, flow_text: str | None = None) -> dict:
    """
    取込のまとめ。short_label_fn（任意）は (設問リスト) -> (設問リスト, 警告リスト) の関数
    （LLMによる短縮ラベル作成、UI側から渡す——coreはLLMに依存しない）。
    flow_text（任意）は新システムqfmの分岐ファイル（_flow.json）の中身。あれば必須・分岐はこちらを使い
    （HTMLは使わない）、回答者ごとの対象判定を行う。形式・設問数・設問名が合わなければValueError。
    戻り値: {'entries','columns','rows','encoding','flagged','warnings','title','n_questions',
             'n_rows','n_conditions','html_used','flow_used'}。
    """
    form = parse_teigi(teigi_bytes)
    questions = form['questions']
    warnings: list[str] = []

    html_used = False
    flow_model = None
    n_flow_conditions = 0
    if flow_text:
        flow_model, n_flow_conditions = _apply_flow(questions, parse_flow(flow_text))
        if html_text:
            warnings.append('分岐ファイル（_flow.json）を使ったので、フォームHTMLの必須・分岐は使いませんでした。')
    elif html_text:
        try:
            info = parse_form_html(html_text)
        except Exception as e:  # noqa: BLE001 — HTMLは補助情報なので、失敗しても取込自体は続ける
            warnings.append(f'フォームHTMLの解析に失敗したため、必須・分岐条件は反映しませんでした: {e}')
        else:
            html_warnings = _apply_html_info(questions, info)
            warnings.extend(html_warnings)
            html_used = not html_warnings
            if info.get('multi_question_pages'):
                warnings.append(
                    'このHTMLは1画面に複数の設問があります（新システムqfm形式）。表示条件・強制ジャンプ・回答の終了は'
                    'HTMLに含まれないため、分岐ファイル（_flow.json）も取り込むと、対象者数と回答率が正確になります。'
                )

    raw = build_raw(questions, data_bytes, flow_model)
    warnings.extend(raw['warnings'])
    if short_label_fn is not None:
        body = [q for q in questions if not q['is_timestamp']]
        shortened, label_warnings = short_label_fn(body)
        for orig, new in zip(body, shortened):
            orig['short_question'] = new.get('short_question', '')
            orig['options'] = new.get('options', orig['options'])
        warnings.extend(label_warnings)

    entries = build_entries_from_form(questions)
    return {
        'entries': entries, 'columns': raw['columns'], 'rows': raw['rows'], 'encoding': raw['encoding'],
        'flagged': raw['flagged'], 'warnings': warnings, 'title': form['title'],
        'n_questions': len(questions), 'n_rows': len(raw['rows']),
        'n_conditions': sum(1 for e in entries if e.get('condition_entry_id')) + n_flow_conditions,
        'html_used': html_used, 'flow_used': flow_model is not None,
    }

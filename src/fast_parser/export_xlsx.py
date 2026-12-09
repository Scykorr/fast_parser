"""Stream news to a human- and machine-friendly Excel workbook."""

from __future__ import annotations

import csv
import logging
import re
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from sqlalchemy import select
from sqlalchemy.orm import Session

from fast_parser.models import Article, Source
from fast_parser.search_filters import ArticleFilters, apply_article_filters

log = logging.getLogger(__name__)

# Excel limits
EXCEL_MAX_ROWS = 1_048_576
EXCEL_MAX_DATA_ROWS = EXCEL_MAX_ROWS - 1  # header takes one row
EXCEL_MAX_CELL_CHARS = 32_767
EXCEL_MAX_URLS = 65_530

# Soft risk colours (same as web)
FILL_POSSIBLE = "#FFF6E8"
FILL_REVIEW = "#F3F6FB"
FILL_HEADER = "#241C16"
FONT_HEADER = "#F6F1E7"

# Below this row count we also register an Excel Table (needs non-constant mode).
TABLE_ROW_LIMIT = 50_000

CHANNEL_LABEL = {
    "rss": "RSS",
    "extracted": "RSS",
    "telegram": "Telegram",
    "vk": "VK",
    "x": "X",
}

SENTIMENT_LABEL = {
    "positive": "положительная",
    "neutral": "нейтральная",
    "negative": "отрицательная",
}

RISK_LABEL = {
    "possible": "возможно фейк",
    "review": "требует проверки",
}

# (header_ru, key_en, type_ru, description, example)
COLUMNS: list[tuple[str, str, str, str, str]] = [
    ("ID", "id", "целое", "Стабильный идентификатор статьи в базе", "42"),
    ("Источник (id)", "source_id", "текст", "Технический id источника в каталоге", "kommersant"),
    ("Источник", "source_name", "текст", "Человекочитаемое имя источника", "Коммерсантъ"),
    ("Тип источника", "source_type", "текст", "Тип из каталога (агентство, газета, …)", "газета"),
    ("Роль", "role", "текст", "media / authority / public", "media"),
    ("Регион", "region", "текст", "Субъект РФ источника (пусто у федеральных)", "Город Москва"),
    ("Код региона", "region_code", "текст", "Код субъекта РФ", "77"),
    ("Федеральный округ", "federal_district", "текст", "Федеральный округ", "Центральный"),
    ("Канал", "channel", "текст", "RSS, Telegram, VK или X", "RSS"),
    ("Заголовок", "title", "текст", "Заголовок новости", "Открыли станцию метро"),
    ("Текст", "text", "текст", "Полный текст (обрезан до 32767 символов Excel)", "В Москве…"),
    ("Текст обрезан", "text_truncated", "да/нет", "Да, если текст длиннее лимита ячейки Excel", "нет"),
    ("Дата публикации", "published_at", "дата Excel", "Дата/время публикации (UTC, как дата Excel)", ""),
    ("Дата публикации (UTC ISO)", "published_at_iso", "текст", "Та же дата в ISO-8601 UTC", "2026-11-28T12:00:00+00:00"),
    ("Дата сбора", "fetched_at", "дата Excel", "Когда статья попала в базу (UTC)", ""),
    ("Дата сбора (UTC ISO)", "fetched_at_iso", "текст", "Сбор в ISO-8601 UTC", "2026-11-28T12:05:00+00:00"),
    ("Рубрика", "category", "текст", "Рубрика пайплайна", "экономика"),
    ("Уверенность рубрики", "category_confidence", "число", "0…1, уверенность классификатора", "0.82"),
    ("Тональность", "sentiment", "текст", "положительная / нейтральная / отрицательная", "нейтральная"),
    ("Тональность (число)", "sentiment_score", "число", "Числовая оценка тональности", "0.15"),
    ("Уровень риска", "risk_level", "текст", "возможно фейк / требует проверки / без пометки", "без пометки"),
    ("Риск (число)", "fake_score", "число", "Числовая оценка риска недостоверности", "0.12"),
    ("URL", "url", "ссылка", "Канонический адрес новости", "https://example.ru/n/1"),
    ("Язык", "language", "текст", "Код языка", "ru"),
    ("Авторы", "authors", "текст", "Авторы через «; »", "Редакция"),
    ("Домен", "domain", "текст", "Домен страницы", "example.ru"),
    ("Полный текст", "fulltext_status", "текст", "Статус догрузки полного текста", "ok"),
    ("ID события", "event_id", "текст", "Идентификатор кластера похожих новостей", "a1b2c3d4e5f60718"),
    ("Источников в событии", "event_sources", "целое", "Сколько разных источников в том же событии", "3"),
]

HEADERS = [col[0] for col in COLUMNS]
HEADER_KEYS = [col[1] for col in COLUMNS]

COLUMN_WIDTHS = {
    "A": 10,
    "B": 14,
    "C": 22,
    "D": 14,
    "E": 10,
    "F": 22,
    "G": 12,
    "H": 16,
    "I": 10,
    "J": 40,
    "K": 50,
    "L": 12,
    "M": 18,
    "N": 24,
    "O": 18,
    "P": 24,
    "Q": 16,
    "R": 14,
    "S": 14,
    "T": 14,
    "U": 16,
    "V": 12,
    "W": 36,
    "X": 8,
    "Y": 18,
    "Z": 16,
    "AA": 12,
    "AB": 18,
    "AC": 14,
}


@dataclass
class ExportXlsxReport:
    paths: list[Path]
    rows: int
    sheets: int
    truncated_cells: int
    elapsed_seconds: float
    peak_rss_mb: float | None = None
    csv_paths: list[Path] = field(default_factory=list)

    def summary(self) -> str:
        files = ", ".join(str(path) for path in self.paths)
        lines = [
            f"Excel: {self.rows} строк → {files}",
            f"  листов новостей: {self.sheets}, обрезано ячеек текста: {self.truncated_cells}",
            f"  время: {self.elapsed_seconds:.2f} с",
        ]
        if self.peak_rss_mb is not None:
            lines.append(f"  пик RSS: {self.peak_rss_mb:.1f} МБ")
        if self.csv_paths:
            lines.append("  CSV: " + ", ".join(str(path) for path in self.csv_paths))
        return "\n".join(lines)


@dataclass
class _Stats:
    regions: Counter = field(default_factory=Counter)
    categories: Counter = field(default_factory=Counter)
    sentiments: Counter = field(default_factory=Counter)
    risks: Counter = field(default_factory=Counter)
    channels: Counter = field(default_factory=Counter)
    truncated: int = 0


def count_matching_articles(session: Session, filters: ArticleFilters) -> int:
    """How many articles match filters, ignoring limit/offset."""
    from sqlalchemy import func

    work = replace(filters, limit=10**9, offset=0)
    stmt = select(Article.id).join(Source, Source.id == Article.source_id)
    stmt = apply_article_filters(session, stmt, work)
    return int(session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)


def count_filtered_articles(session: Session, filters: ArticleFilters) -> int:
    """How many rows the export will write (filters + optional limit)."""
    total = count_matching_articles(session, filters)
    if filters.limit and filters.limit < 10**9:
        return min(total, int(filters.limit))
    return total


def iter_filtered_articles(
    session: Session,
    filters: ArticleFilters,
    *,
    batch_size: int = 500,
) -> Iterator[tuple[Article, Source]]:
    """Yield (article, source) without loading the whole result set."""
    cap = filters.limit if filters.limit and filters.limit < 10**9 else None
    work = replace(filters, limit=10**9, offset=0)
    stmt = select(Article, Source).join(Source, Source.id == Article.source_id)
    stmt = apply_article_filters(session, stmt, work)
    sort_key = (work.sort or "date").lower()
    if sort_key == "risk":
        from sqlalchemy import func

        order = (
            func.coalesce(Article.fake_score, -1.0).desc(),
            Article.published_at.desc(),
            Article.id.desc(),
        )
    else:
        order = (Article.published_at.desc(), Article.id.desc())
    stmt = stmt.order_by(*order)
    if cap is not None:
        stmt = stmt.limit(cap)
    result = session.execute(stmt.execution_options(yield_per=batch_size))
    for article, source in result:
        yield article, source


def estimate_export(rows: int, *, include_text: bool = True) -> dict:
    """Rough size/time from the 200k bench (~0.19 ms/row, ~120 B/row xlsx)."""
    per_row_sec = 0.00019
    per_row_bytes = 180 if include_text else 90
    seconds = max(0.1, rows * per_row_sec)
    size_mb = max(0.01, rows * per_row_bytes / (1024 * 1024))
    return {
        "rows": rows,
        "seconds": round(seconds, 1),
        "size_mb": round(size_mb, 2),
        "label": f"≈ {seconds:.0f} с, ≈ {size_mb:.1f} МБ" if rows else "пусто",
    }


def export_filename(filters: ArticleFilters, *, fmt: str = "xlsx") -> str:
    parts = ["export"]
    if filters.date_from:
        parts.append(filters.date_from.isoformat())
    if filters.date_to and filters.date_to != filters.date_from:
        parts.append(filters.date_to.isoformat())
    if filters.period and filters.period not in {"custom", "all"}:
        parts.append(filters.period)
    for region in (filters.regions or [])[:2]:
        parts.append(_slug(region))
    for category in (filters.categories or [])[:1]:
        parts.append(_slug(category))
    if filters.channels:
        parts.append("+".join(filters.channels[:3]))
    if filters.roles:
        parts.append("+".join(filters.roles[:3]))
    if filters.fake_view:
        parts.append(filters.fake_view)
    if filters.limit and filters.limit < 10**9:
        parts.append(f"n{filters.limit}")
    if filters.text:
        parts.append(_slug(filters.text)[:24])
    name = "_".join(parts)[:120].rstrip("_") or "export"
    return f"{name}.{fmt}"


def _slug(value: str) -> str:
    text = re.sub(r"[^\w\-]+", "_", value.strip(), flags=re.UNICODE)
    return text.strip("_")[:40] or "x"


def export_xlsx(
    session: Session,
    *,
    out: Path,
    filters: ArticleFilters | None = None,
    also_csv: bool = False,
    include_text: bool = True,
    fmt: str = "xlsx",
    max_rows_per_sheet: int = EXCEL_MAX_DATA_ROWS,
    table_row_limit: int = TABLE_ROW_LIMIT,
    measure_memory: bool = False,
    progress_callback=None,
) -> ExportXlsxReport:
    import time

    import xlsxwriter

    filters = filters or ArticleFilters(limit=10**9)
    fmt = "csv" if fmt == "csv" else "xlsx"
    out = Path(out)
    if fmt == "csv" and out.suffix.lower() != ".csv":
        out = out.with_suffix(".csv")
    if fmt == "xlsx" and out.suffix.lower() != ".xlsx":
        out = out.with_suffix(".xlsx")
    out.parent.mkdir(parents=True, exist_ok=True)
    started = time.perf_counter()
    rss0 = _rss_mb() if measure_memory else None
    peak = rss0

    if fmt == "csv":
        return _export_csv_only(
            session,
            out=out,
            filters=filters,
            include_text=include_text,
            measure_memory=measure_memory,
            progress_callback=progress_callback,
            started=started,
            rss0=rss0,
        )

    rows_iter = iter_filtered_articles(session, filters)
    # Buffer first N+1 to decide styled vs constant_memory without two DB passes.
    preview: list[tuple[Article, Source]] = []
    for item in rows_iter:
        preview.append(item)
        if len(preview) > table_row_limit:
            break

    use_table = len(preview) <= table_row_limit
    constant_memory = not use_table
    event_sources = _event_source_map(session)

    def remaining() -> Iterator[tuple[Article, Source]]:
        yield from preview
        if len(preview) > table_row_limit:
            # preview held table_row_limit+1; continue stream
            yield from rows_iter

    paths: list[Path] = []
    csv_paths: list[Path] = []
    total_rows = 0
    total_sheets = 0
    stats = _Stats()

    # One workbook can hold many news sheets; start a new file every 10 sheets
    # (≈10M rows) to keep files manageable.
    sheets_per_file = 10
    file_index = 0
    sheet_in_file = 0
    workbook = None
    formats = None

    def open_book(path: Path):
        nonlocal workbook, formats
        if workbook is not None:
            workbook.close()
        workbook = xlsxwriter.Workbook(
            str(path),
            {
                "constant_memory": constant_memory,
                "strings_to_urls": False,
                "nan_inf_to_errors": True,
            },
        )
        formats = _formats(workbook)
        paths.append(path)
        _write_dictionary_sheet(workbook, formats)
        return workbook

    def next_news_sheet():
        nonlocal sheet_in_file, file_index, total_sheets
        if workbook is None or sheet_in_file >= sheets_per_file:
            file_index += 1
            sheet_in_file = 0
            path = out if file_index == 1 else _part_path(out, file_index)
            open_book(path)
        sheet_in_file += 1
        total_sheets += 1
        title = "Новости" if sheet_in_file == 1 and file_index == 1 else f"Новости {total_sheets}"
        # Sheet name max 31 chars
        return workbook.add_worksheet(title[:31])

    ws = None
    row_on_sheet = 0
    sheet_rows_for_filter = 0
    urls_on_sheet = 0

    def start_sheet():
        nonlocal ws, row_on_sheet, sheet_rows_for_filter, urls_on_sheet
        ws = next_news_sheet()
        _setup_news_sheet(ws, formats)
        _write_header(ws, formats)
        row_on_sheet = 1
        sheet_rows_for_filter = 0
        urls_on_sheet = 0

    start_sheet()
    assert formats is not None

    csv_writer = None
    csv_file = None
    if also_csv:
        csv_path = out.with_suffix(".csv")
        csv_file = csv_path.open("w", encoding="utf-8-sig", newline="")
        csv_writer = csv.writer(csv_file)
        csv_writer.writerow(HEADERS)
        csv_paths.append(csv_path)

    try:
        for article, source in remaining():
            if row_on_sheet > max_rows_per_sheet:
                if not constant_memory:
                    ws.autofilter(0, 0, sheet_rows_for_filter, len(HEADERS) - 1)
                    if use_table and sheet_rows_for_filter > 0:
                        _add_table(workbook, ws, sheet_rows_for_filter)
                start_sheet()
            values, meta = _row_values(
                article, source, include_text=include_text, event_sources=event_sources
            )
            if meta["truncated"]:
                stats.truncated += 1
            _accumulate(stats, meta)
            as_link = urls_on_sheet < EXCEL_MAX_URLS
            wrote_link = _write_data_row(
                ws, row_on_sheet, values, meta["risk_key"], formats, as_hyperlink=as_link
            )
            if wrote_link:
                urls_on_sheet += 1
            if csv_writer is not None:
                csv_writer.writerow(_csv_row(values))
            row_on_sheet += 1
            sheet_rows_for_filter += 1
            total_rows += 1
            if progress_callback and total_rows % 500 == 0:
                progress_callback(total_rows)
            if measure_memory and total_rows % 5000 == 0:
                now = _rss_mb()
                if now is not None and (peak is None or now > peak):
                    peak = now

        if not constant_memory and sheet_rows_for_filter > 0:
            ws.autofilter(0, 0, sheet_rows_for_filter, len(HEADERS) - 1)
            if use_table:
                _add_table(workbook, ws, sheet_rows_for_filter)

        _write_summary_sheet(
            workbook,
            formats,
            filters=filters,
            rows=total_rows,
            stats=stats,
            out=out,
            include_text=include_text,
            fmt=fmt,
        )
        if progress_callback:
            progress_callback(total_rows)
    finally:
        if csv_file is not None:
            csv_file.close()
        if workbook is not None:
            workbook.close()

    if measure_memory:
        now = _rss_mb()
        if now is not None and (peak is None or now > peak):
            peak = now
    elapsed = time.perf_counter() - started
    peak_delta = None
    if measure_memory and peak is not None and rss0 is not None:
        peak_delta = max(0.0, peak - rss0)
    elif measure_memory and peak is not None:
        peak_delta = peak

    return ExportXlsxReport(
        paths=paths,
        rows=total_rows,
        sheets=total_sheets,
        truncated_cells=stats.truncated,
        elapsed_seconds=elapsed,
        peak_rss_mb=peak_delta,
        csv_paths=csv_paths,
    )


def _formats(workbook):
    header = workbook.add_format(
        {
            "bold": True,
            "text_wrap": True,
            "fg_color": FILL_HEADER,
            "font_color": FONT_HEADER,
            "valign": "vcenter",
            "border": 0,
        }
    )
    text = workbook.add_format({"text_wrap": False, "valign": "top"})
    text_wrap = workbook.add_format({"text_wrap": True, "valign": "top"})
    date_fmt = workbook.add_format({"num_format": "yyyy-mm-dd hh:mm:ss", "valign": "top"})
    number = workbook.add_format({"num_format": "0.000", "valign": "top"})
    link = workbook.add_format({"font_color": "#7A2424", "underline": True, "valign": "top"})
    possible = workbook.add_format({"fg_color": FILL_POSSIBLE, "valign": "top"})
    review = workbook.add_format({"fg_color": FILL_REVIEW, "valign": "top"})
    possible_date = workbook.add_format(
        {"num_format": "yyyy-mm-dd hh:mm:ss", "fg_color": FILL_POSSIBLE, "valign": "top"}
    )
    review_date = workbook.add_format(
        {"num_format": "yyyy-mm-dd hh:mm:ss", "fg_color": FILL_REVIEW, "valign": "top"}
    )
    possible_num = workbook.add_format({"num_format": "0.000", "fg_color": FILL_POSSIBLE, "valign": "top"})
    review_num = workbook.add_format({"num_format": "0.000", "fg_color": FILL_REVIEW, "valign": "top"})
    possible_link = workbook.add_format(
        {"font_color": "#7A2424", "underline": True, "fg_color": FILL_POSSIBLE, "valign": "top"}
    )
    review_link = workbook.add_format(
        {"font_color": "#7A2424", "underline": True, "fg_color": FILL_REVIEW, "valign": "top"}
    )
    label = workbook.add_format({"bold": True})
    return {
        "header": header,
        "text": text,
        "text_wrap": text_wrap,
        "date": date_fmt,
        "number": number,
        "link": link,
        "possible": possible,
        "review": review,
        "possible_date": possible_date,
        "review_date": review_date,
        "possible_num": possible_num,
        "review_num": review_num,
        "possible_link": possible_link,
        "review_link": review_link,
        "label": label,
    }


def _setup_news_sheet(ws, formats) -> None:
    ws.freeze_panes(1, 0)
    ws.set_row(0, 36)
    for letter, width in COLUMN_WIDTHS.items():
        ws.set_column(f"{letter}:{letter}", width)


def _write_header(ws, formats) -> None:
    for col, title in enumerate(HEADERS):
        ws.write(0, col, title, formats["header"])


def _write_data_row(
    ws, row: int, values: list, risk_key: str | None, formats, *, as_hyperlink: bool = True
) -> bool:
    """Write one data row. Returns True if a hyperlink was stored."""
    base = formats["text"]
    date_fmt = formats["date"]
    num_fmt = formats["number"]
    link_fmt = formats["link"]
    if risk_key == "possible":
        base = formats["possible"]
        date_fmt = formats["possible_date"]
        num_fmt = formats["possible_num"]
        link_fmt = formats["possible_link"]
    elif risk_key == "review":
        base = formats["review"]
        date_fmt = formats["review_date"]
        num_fmt = formats["review_num"]
        link_fmt = formats["review_link"]

    wrote_link = False
    for col, value in enumerate(values):
        key = HEADER_KEYS[col]
        if key in {"published_at", "fetched_at"}:
            if isinstance(value, datetime):
                # xlsxwriter wants naive datetime for Excel serials
                naive = value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value
                ws.write_datetime(row, col, naive, date_fmt)
            else:
                ws.write_blank(row, col, None, base)
        elif key in {"category_confidence", "sentiment_score", "fake_score"}:
            if value is None or value == "":
                ws.write_blank(row, col, None, base)
            else:
                ws.write_number(row, col, float(value), num_fmt)
        elif key == "url" and value:
            url = str(value)
            if as_hyperlink:
                try:
                    ws.write_url(row, col, url, link_fmt, string=url[:255])
                    wrote_link = True
                except Exception:
                    ws.write(row, col, url, base)
            else:
                ws.write(row, col, url, base)
        elif key == "id":
            ws.write_number(row, col, int(value), base)
        else:
            if value is None or value == "":
                ws.write_blank(row, col, None, base)
            else:
                ws.write(row, col, value, base)
    return wrote_link


def _add_table(workbook, ws, data_rows: int) -> None:
    if data_rows <= 0:
        return
    last_col = _col_letter(len(HEADERS) - 1)
    ref = f"A1:{last_col}{data_rows + 1}"
    try:
        ws.add_table(
            ref,
            {
                "name": f"News_{abs(hash(ws.name)) % 10_000_000}",
                "style": "TableStyleMedium2",
                "columns": [{"header": title} for title in HEADERS],
            },
        )
    except Exception as exc:
        log.debug("Excel table skipped: %s", exc)


def _write_dictionary_sheet(workbook, formats) -> None:
    ws = workbook.add_worksheet("Словарь полей")
    ws.freeze_panes(1, 0)
    headers = ["Колонка", "Ключ", "Тип", "Описание", "Пример"]
    for col, title in enumerate(headers):
        ws.write(0, col, title, formats["header"])
    ws.set_column("A:A", 28)
    ws.set_column("B:B", 22)
    ws.set_column("C:C", 14)
    ws.set_column("D:D", 55)
    ws.set_column("E:E", 28)
    for row, (ru, key, typ, desc, example) in enumerate(COLUMNS, start=1):
        ws.write(row, 0, ru)
        ws.write(row, 1, key)
        ws.write(row, 2, typ)
        ws.write(row, 3, desc)
        ws.write(row, 4, example)


def _write_summary_sheet(
    workbook,
    formats,
    *,
    filters: ArticleFilters,
    rows: int,
    stats: _Stats,
    out: Path,
    include_text: bool = True,
    fmt: str = "xlsx",
) -> None:
    ws = workbook.add_worksheet("Сводка")
    ws.set_column("A:A", 28)
    ws.set_column("B:B", 48)
    r = 0
    ws.write(r, 0, "Параметр", formats["header"])
    ws.write(r, 1, "Значение", formats["header"])
    r += 1
    order = "по риску" if (filters.sort or "") == "risk" else "свежие первыми"
    limit_label = "все" if not filters.limit or filters.limit >= 10**9 else str(filters.limit)
    pairs = [
        ("Файл", str(out)),
        ("Формат", fmt),
        ("Строк новостей", rows),
        ("Лимит", limit_label),
        ("Порядок", order),
        ("Полный текст в файле", "да" if include_text else "нет"),
        ("Обрезано текстов", stats.truncated),
        ("Дата выгрузки (UTC)", datetime.now(timezone.utc).isoformat(timespec="seconds")),
    ]
    query = filters.to_query()
    if query:
        for key, value in sorted(query.items()):
            pairs.append((f"Фильтр: {key}", value if not isinstance(value, list) else ", ".join(map(str, value))))
    else:
        pairs.append(("Фильтры", "без фильтра"))
    for key, value in pairs:
        ws.write(r, 0, key, formats["label"])
        ws.write(r, 1, value if not isinstance(value, (dict, list)) else str(value))
        r += 1

    def section(title: str, counter: Counter):
        nonlocal r
        r += 1
        ws.write(r, 0, title, formats["label"])
        r += 1
        if not counter:
            ws.write(r, 0, "—")
            ws.write(r, 1, 0)
            r += 1
            return
        for name, count in counter.most_common():
            ws.write(r, 0, name)
            ws.write_number(r, 1, int(count))
            r += 1

    section("По регионам", stats.regions)
    section("По рубрикам", stats.categories)
    section("По тональности", stats.sentiments)
    section("По уровню риска", stats.risks)
    section("По каналам", stats.channels)


def _export_csv_only(
    session: Session,
    *,
    out: Path,
    filters: ArticleFilters,
    include_text: bool,
    measure_memory: bool,
    progress_callback,
    started: float,
    rss0: float | None,
) -> ExportXlsxReport:
    import time

    peak = rss0
    total_rows = 0
    truncated = 0
    event_sources = _event_source_map(session)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(HEADERS)
        for article, source in iter_filtered_articles(session, filters):
            values, meta = _row_values(
                article, source, include_text=include_text, event_sources=event_sources
            )
            if meta["truncated"]:
                truncated += 1
            writer.writerow(_csv_row(values))
            total_rows += 1
            if progress_callback and total_rows % 500 == 0:
                progress_callback(total_rows)
            if measure_memory and total_rows % 5000 == 0:
                now = _rss_mb()
                if now is not None and (peak is None or now > peak):
                    peak = now
    if progress_callback:
        progress_callback(total_rows)
    elapsed = time.perf_counter() - started
    peak_delta = None
    if measure_memory and peak is not None and rss0 is not None:
        peak_delta = max(0.0, peak - rss0)
    elif measure_memory and peak is not None:
        peak_delta = peak
    return ExportXlsxReport(
        paths=[out],
        rows=total_rows,
        sheets=1,
        truncated_cells=truncated,
        elapsed_seconds=elapsed,
        peak_rss_mb=peak_delta,
        csv_paths=[out],
    )


def _event_source_map(session: Session) -> dict[str, int]:
    from sqlalchemy import func

    rows = session.execute(
        select(Article.event_id, func.count(func.distinct(Article.source_id)))
        .where(Article.event_id.is_not(None))
        .group_by(Article.event_id)
    ).all()
    return {str(eid): int(count) for eid, count in rows}


def _row_values(
    article: Article,
    source: Source,
    *,
    include_text: bool = True,
    event_sources: dict[str, int] | None = None,
) -> tuple[list, dict]:
    raw_text = (article.text or "") if include_text else (article.summary or "")
    text, truncated = _clip_text(raw_text)
    if not include_text:
        truncated = False
    channel = CHANNEL_LABEL.get(article.content_origin or "rss", article.content_origin or "RSS")
    sentiment_key = article.sentiment or ""
    sentiment = SENTIMENT_LABEL.get(sentiment_key, sentiment_key or "")
    risk_key = article.fake_label if article.fake_label in RISK_LABEL else None
    risk_level = RISK_LABEL.get(article.fake_label or "", "без пометки")
    authors = "; ".join(str(item) for item in (article.authors or []) if item)
    published = article.published_at
    fetched = article.fetched_at
    eid = article.event_id or ""
    sources_in_event = int((event_sources or {}).get(eid, 1 if eid else 0)) if eid else 0
    values = [
        article.id,
        source.id,
        source.name,
        source.type,
        source.role or "",
        source.region or "",
        source.region_code or "",
        source.federal_district or "",
        channel,
        article.title or "",
        text,
        "да" if truncated else "нет",
        published,
        _iso(published),
        fetched,
        _iso(fetched),
        article.category or "",
        article.category_confidence,
        sentiment,
        article.sentiment_score,
        risk_level,
        article.fake_score,
        article.canonical_url or article.url or "",
        article.language or "",
        authors,
        article.domain or "",
        article.fulltext_status or "",
        eid,
        sources_in_event or "",
    ]
    meta = {
        "truncated": truncated,
        "risk_key": risk_key,
        "region": source.region or "федеральные / без региона",
        "category": article.category or "без рубрики",
        "sentiment": sentiment or "не указана",
        "risk": risk_level,
        "channel": channel,
    }
    return values, meta


def _accumulate(stats: _Stats, meta: dict) -> None:
    stats.regions[meta["region"]] += 1
    stats.categories[meta["category"]] += 1
    stats.sentiments[meta["sentiment"]] += 1
    stats.risks[meta["risk"]] += 1
    stats.channels[meta["channel"]] += 1


def _clip_text(text: str) -> tuple[str, bool]:
    if len(text) <= EXCEL_MAX_CELL_CHARS:
        return text, False
    marker = "… [обрезано]"
    keep = EXCEL_MAX_CELL_CHARS - len(marker)
    return text[:keep] + marker, True


def _iso(value: datetime | None) -> str:
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def _csv_row(values: list) -> list:
    out = []
    for value in values:
        if isinstance(value, datetime):
            out.append(_iso(value))
        elif value is None:
            out.append("")
        else:
            out.append(value)
    return out


def _part_path(path: Path, index: int) -> Path:
    return path.with_name(f"{path.stem}_part{index}{path.suffix}")


def _col_letter(index: int) -> str:
    n = index + 1
    letters = []
    while n:
        n, rem = divmod(n - 1, 26)
        letters.append(chr(65 + rem))
    return "".join(reversed(letters))


def _rss_mb() -> float | None:
    try:
        import resource

        usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # Linux: kilobytes; macOS: bytes
        if usage > 10**7:
            return usage / (1024 * 1024)
        return usage / 1024
    except Exception:
        return None


def filter_description(filters: ArticleFilters) -> str:
    payload = filters.to_query()
    if not payload:
        return "без фильтра"
    return ", ".join(f"{key}={value}" for key, value in sorted(payload.items()))

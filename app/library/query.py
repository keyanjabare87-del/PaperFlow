"""元数据检索：把「按标题/作者/年份/领域/方法/关键词/分类」翻译成一条 SQL。

为什么集中在这里而不是散在 service 里：

- 12 个筛选条件两两组合有上千种，只有一处 SQL 构造才可能保证
  「加一个条件不影响其他条件」；
- 检索是只读操作，和向量库、文件系统无关，因此可以完全离线测试。

关于多表：``papers`` 是主表，``paper_analysis`` / ``paper_classification`` /
``paper_tags`` 是阶段 3、4 建的卫星表。**卫星表可能不存在**（例如只跑过阶段 1-2
的库），所以 join 与 EXISTS 都按"实际存在的表"动态拼装，而不是假定表齐全。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

#: 结果排序方式
SORTS = ("created", "year", "title", "confidence")

_SORT_SQL = {
    "created": "p.created_at DESC",
    "year": "COALESCE(p.year, 0) DESC, p.created_at DESC",
    "title": "p.title COLLATE NOCASE ASC",
    "confidence": "COALESCE(c.confidence, -1) DESC, p.created_at DESC",
}

#: 标签过滤可用的类型（与 paper_tags.tag_type 取值一致）
TAG_TYPES = ("keyword", "method", "application")


@dataclass
class LibraryQuery:
    """文献库检索条件。

    语义：所有已填条件之间为 **AND**；同一条件内的多个取值（如 tags）为 **OR**。
    """

    #: 标题模糊匹配
    title: str = ""
    #: 标题精确匹配（忽略大小写与首尾空白）
    title_exact: bool = False
    #: 作者（部分姓名即可，大小写不敏感）
    author: str = ""
    #: 年份等于
    year: int | None = None
    year_from: int | None = None
    year_to: int | None = None
    #: 研究领域：匹配分类的一/二/三级名称，或 papers.category 自由文本
    category: str = ""
    #: 方法标签
    method: str = ""
    #: 关键词：匹配关键词标签或 papers.keywords
    keyword: str = ""
    #: 任意类型的标签
    tag: str = ""
    #: 元数据全文（标题/摘要/关键词）
    text: str = ""
    #: 向量索引状态：pending / processing / indexed / failed
    index_status: str = ""
    #: 是否有结构化分析 / 是否有分类
    has_analysis: bool | None = None
    has_classification: bool | None = None
    #: 限定在给定 paper_id 集合内（语义检索与条件过滤组合时用）
    paper_ids: list[str] | None = None

    sort: str = "created"
    limit: int = 20
    offset: int = 0

    def __post_init__(self) -> None:
        if self.sort not in SORTS:
            raise ValueError(f"未知排序方式 {self.sort!r}，可选：{', '.join(SORTS)}")
        self.limit = max(1, min(int(self.limit), 500))
        self.offset = max(0, int(self.offset))
        for name in ("year", "year_from", "year_to"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, int):
                setattr(self, name, int(value))
        if (
            self.year_from is not None
            and self.year_to is not None
            and self.year_from > self.year_to
        ):
            self.year_from, self.year_to = self.year_to, self.year_from

    @property
    def is_empty(self) -> bool:
        """是否没有任何筛选条件（用于判断"全库浏览"）。"""
        return not any(
            [
                self.title,
                self.author,
                self.year is not None,
                self.year_from is not None,
                self.year_to is not None,
                self.category,
                self.method,
                self.keyword,
                self.tag,
                self.text,
                self.index_status,
                self.has_analysis is not None,
                self.has_classification is not None,
                self.paper_ids,
            ]
        )

    def describe(self) -> dict[str, Any]:
        data = {
            "title": self.title,
            "title_exact": self.title_exact,
            "author": self.author,
            "year": self.year,
            "year_from": self.year_from,
            "year_to": self.year_to,
            "category": self.category,
            "method": self.method,
            "keyword": self.keyword,
            "tag": self.tag,
            "text": self.text,
            "index_status": self.index_status,
            "has_analysis": self.has_analysis,
            "has_classification": self.has_classification,
            "sort": self.sort,
            "limit": self.limit,
            "offset": self.offset,
        }
        return {key: value for key, value in data.items() if value not in ("", None, False)}


# --------------------------------------------------------------------------- #
# SQL 构造
# --------------------------------------------------------------------------- #

_SELECT = """
SELECT
    p.paper_id, p.title, p.authors, p.year, p.abstract, p.keywords,
    p.category, p.file_path, p.file_hash, p.total_pages, p.index_status,
    p.created_at, p.updated_at
"""

#: 卫星表提供的附加列（表不存在时留空字符串，保持列数一致）
_EXTRA_WITH_SATELLITES = """,
    c.l1 AS class_l1, c.l2 AS class_l2, c.l3 AS class_l3,
    c.path_names AS class_path, c.confidence AS class_confidence,
    c.needs_review AS class_needs_review, c.status AS class_status,
    a.parse_status AS parse_status, a.analysis_status AS analysis_status,
    a.filled_fields AS filled_fields, a.evidence_valid AS evidence_valid
"""

_EXTRA_WITHOUT = """,
    NULL AS class_l1, NULL AS class_l2, NULL AS class_l3,
    NULL AS class_path, NULL AS class_confidence,
    NULL AS class_needs_review, NULL AS class_status,
    NULL AS parse_status, NULL AS analysis_status,
    NULL AS filled_fields, NULL AS evidence_valid
"""


def _like(value: str) -> str:
    return f"%{value.strip()}%"


def build_sql(
    query: LibraryQuery,
    tables: Iterable[str],
) -> tuple[str, str, list[Any]]:
    """返回 ``(列表 SQL, 计数 SQL, 参数)``。

    Args:
        query: 检索条件。
        tables: 目标库里实际存在的表名集合（用于决定 join 与 EXISTS）。
    """
    existing = set(tables)
    has_class = "paper_classification" in existing
    has_analysis = "paper_analysis" in existing
    has_tags = "paper_tags" in existing

    select = _SELECT + (_EXTRA_WITH_SATELLITES if (has_class or has_analysis) else _EXTRA_WITHOUT)
    from_clause = "FROM papers p"
    if has_class:
        from_clause += " LEFT JOIN paper_classification c ON c.paper_id = p.paper_id"
    if has_analysis:
        from_clause += " LEFT JOIN paper_analysis a ON a.paper_id = p.paper_id"

    where: list[str] = ["1=1"]
    params: list[Any] = []

    if query.title:
        if query.title_exact:
            where.append("lower(trim(p.title)) = lower(trim(?))")
            params.append(query.title)
        else:
            where.append("p.title LIKE ?")
            params.append(_like(query.title))

    if query.author:
        where.append("p.authors LIKE ?")
        params.append(_like(query.author))

    if query.year is not None:
        where.append("p.year = ?")
        params.append(query.year)
    if query.year_from is not None:
        where.append("p.year >= ?")
        params.append(query.year_from)
    if query.year_to is not None:
        where.append("p.year <= ?")
        params.append(query.year_to)

    if query.category:
        pattern = _like(query.category)
        if has_class:
            # 分类名称可能是一/二/三级；papers.category 是导入时的自由文本，
            # 两者都算命中——旧数据没有分类表，不能因此搜不到
            where.append(
                "(c.l1 LIKE ? OR c.l2 LIKE ? OR c.l3 LIKE ? OR p.category LIKE ?)"
            )
            params.extend([pattern, pattern, pattern, pattern])
        else:
            where.append("p.category LIKE ?")
            params.append(pattern)

    def tag_clause(tag_value: str, tag_type: str | None) -> tuple[str, list[Any]]:
        """构造「存在某标签」的 EXISTS 子句。

        用 EXISTS 而不是 JOIN paper_tags：JOIN 会让同一篇论文因多个标签命中而
        出现多行，导致分页与总数失真。
        """
        clause = (
            "EXISTS (SELECT 1 FROM paper_tags t WHERE t.paper_id = p.paper_id "
            "AND lower(t.tag) LIKE lower(?)"
        )
        args: list[Any] = [_like(tag_value)]
        if tag_type:
            clause += " AND t.tag_type = ?"
            args.append(tag_type)
        return clause + ")", args

    if query.method:
        if has_tags:
            clause, args = tag_clause(query.method, "method")
            where.append(clause)
            params.extend(args)
        else:
            # 没有标签表时退化为关键字文本匹配，避免条件被静默忽略
            where.append("p.keywords LIKE ?")
            params.append(_like(query.method))

    if query.keyword:
        if has_tags:
            # 关键词按"宽松"处理：论文关键词文本或任意类型标签都算命中。
            # 用户搜「contrastive」时不该因为内部把它归成 method 标签就搜不到；
            # 需要严格按方法筛选请用 --method。
            clause, args = tag_clause(query.keyword, None)
            where.append("(p.keywords LIKE ? OR " + clause + ")")
            params.append(_like(query.keyword))
            params.extend(args)
        else:
            where.append("p.keywords LIKE ?")
            params.append(_like(query.keyword))

    if query.tag:
        if has_tags:
            clause, args = tag_clause(query.tag, None)
            where.append(clause)
            params.extend(args)
        else:
            where.append("p.keywords LIKE ?")
            params.append(_like(query.tag))

    if query.text:
        pattern = _like(query.text)
        where.append("(p.title LIKE ? OR p.abstract LIKE ? OR p.keywords LIKE ?)")
        params.extend([pattern, pattern, pattern])

    if query.index_status:
        where.append("p.index_status = ?")
        params.append(query.index_status)

    if query.has_analysis is not None:
        if has_analysis:
            where.append(
                "a.analysis_status = 'ok'" if query.has_analysis else "(a.analysis_status IS NULL OR a.analysis_status != 'ok')"
            )
        elif query.has_analysis:
            # 表都没有，却要求"有分析"——直接返回空集，而不是给出全部结果
            where.append("0=1")

    if query.has_classification is not None:
        if has_class:
            where.append(
                "c.paper_id IS NOT NULL" if query.has_classification else "c.paper_id IS NULL"
            )
        elif query.has_classification:
            where.append("0=1")

    if query.paper_ids is not None:
        ids = [str(item) for item in query.paper_ids]
        if not ids:
            where.append("0=1")
        else:
            where.append("p.paper_id IN (" + ", ".join("?" for _ in ids) + ")")
            params.extend(ids)

    where_sql = " WHERE " + " AND ".join(where)
    order_sql = f" ORDER BY {_SORT_SQL[query.sort]}"
    limit_sql = " LIMIT ? OFFSET ?"

    list_sql = select + from_clause + where_sql + order_sql + limit_sql
    count_sql = "SELECT COUNT(*) AS total " + from_clause + where_sql

    return list_sql, count_sql, list(params)


def row_to_dict(row: Any) -> dict[str, Any]:
    """把 sqlite3.Row 转成普通 dict，并把分类路径 JSON 解析开。

    分类路径存在 ``path_names`` 列里（JSON 数组字符串）。直接回传字符串会让
    调用方对字符串做 join，得到逐字符拼接的结果——这个坑在阶段 4 踩过一次，
    所以解析收在这里，而不是指望每个调用方都记得。
    """
    from .library_service import decode_json_list

    record = dict(row)
    record["class_path"] = decode_json_list(record.get("class_path"))
    if record.get("class_needs_review") is not None:
        record["class_needs_review"] = bool(record["class_needs_review"])
    if record.get("evidence_valid") is not None:
        record["evidence_valid"] = bool(record["evidence_valid"])
    return record

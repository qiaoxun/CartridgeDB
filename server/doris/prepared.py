"""Per-connection state for the supported MySQL prepared-statement subset."""
from __future__ import annotations

from dataclasses import dataclass, field

from .sql import DorisError, _tokens

MAX_PREPARED_PARAMETERS = 65_535


@dataclass
class PreparedStatement:
    statement_id: int
    sql: str
    parameter_count: int
    parameter_types: list[tuple[int, bool]] = field(default_factory=list)
    long_data: dict[int, bytearray] = field(default_factory=dict)
    long_data_error: bool = False

    @property
    def sql_size(self) -> int:
        return len(self.sql.encode("utf-8"))

    def reset(self) -> None:
        self.long_data.clear()
        self.long_data_error = False


def count_parameters(statement: str) -> int:
    """Count anonymous MySQL markers outside strings and comments."""
    text = statement.strip().removesuffix(";").rstrip()
    if not text:
        raise DorisError("空 SQL 语句", code=1064, sqlstate="42000")
    tokens = _tokens(text)
    if any(token.kind == "symbol" and token.value == ";" for token in tokens):
        raise DorisError("一次只支持一条 SQL 语句", code=1064, sqlstate="42000")
    count = sum(token.kind == "symbol" and token.value == "?" for token in tokens)
    if count > MAX_PREPARED_PARAMETERS:
        raise DorisError("预处理参数数量超过 MySQL 协议上限", code=1235,
                         sqlstate="42000")
    for index, token in enumerate(tokens[:-1]):
        if (token.kind == "symbol" and token.value == "?"
                and tokens[index + 1].start == token.end
                and tokens[index + 1].kind == "word"
                and tokens[index + 1].value.isdigit()):
            raise DorisError("DorisCompat v1 不支持编号参数标记", code=1235,
                             sqlstate="42000")
    return count


__all__ = ["PreparedStatement", "count_parameters"]

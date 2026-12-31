import ast
import re
import sys
import tokenize
import typing as _t
from ast import *  # noqa: F401,F403
from collections.abc import Iterable


class _NodeIntervalInfo(_t.TypedDict):
    intervals: _t.List[_t.Tuple[int, int, str]]
    node: ast.AST


_TreeIntervals = _t.Dict[_t.Tuple[int, int], _NodeIntervalInfo]


class Comment(ast.AST):
    if sys.version_info >= (3, 10):
        __match_args__ = ("value", "inline")
    _attributes = ["lineno", "col_offset", "end_lineno", "end_col_offset"]
    value: str
    inline: bool
    _fields = (
        "value",
        "inline",
    )


_CONTAINER_ATTRS = ["body", "handlers", "orelse", "finalbody", "cases"]


def parse(source: _t.Union[str, bytes, ast.AST], *args, **kwargs) -> ast.AST:
    # Python 3.14 validates AST inputs and rejects the extra Comment nodes.
    if isinstance(source, ast.AST) and any(isinstance(n, Comment) for n in ast.walk(source)):
        return source
    tree = ast.parse(source, *args, **kwargs)
    if isinstance(source, (str, bytes)):
        _enrich(source, tree)
    return tree


def _extract_comments(source: str) -> _t.List[Comment]:
    lines_iter = iter(source.splitlines(keepends=True))
    tokens = tokenize.generate_tokens(lambda: next(lines_iter))

    comment_nodes = []
    for t in tokens:
        if t.type != tokenize.COMMENT:
            continue
        lineno, col_offset = t.start
        end_lineno, end_col_offset = t.end
        c = Comment(
            value=t.string,
            inline=t.string != t.line.strip("\n").lstrip(" "),
            lineno=lineno,
            col_offset=col_offset,
            end_lineno=end_lineno,
            end_col_offset=end_col_offset,
        )
        comment_nodes.append(c)
    return comment_nodes


def _enrich(source: _t.Union[str, bytes], tree: ast.AST) -> None:
    if isinstance(source, bytes):
        source = source.decode()

    comment_nodes = _extract_comments(source)
    if not comment_nodes:
        return

    tree_intervals = _build_tree_intervals(tree, source)
    for c_node in comment_nodes:
        _place_comment(c_node, tree, tree_intervals)


def _place_comment(
    comment: Comment,
    tree: ast.AST,
    tree_intervals: _TreeIntervals,
) -> None:
    c_lineno = comment.lineno
    possible_intervals = [(x, y) for x, y in tree_intervals if x <= c_lineno <= y]

    if possible_intervals:
        target_interval = tree_intervals[
            max(possible_intervals, key=lambda item: (item[0], -item[1]))
        ]

        target_node = target_interval["node"]
        sub_intervals = target_interval["intervals"]

        # Falls back to the last sub-interval (loc=-1) when the comment line
        # is beyond all sub-intervals.
        loc = -1
        for i, (low, high, _) in enumerate(sub_intervals):
            if low <= c_lineno <= high or c_lineno < low:
                loc = i
                break

        *_, target_attr = sub_intervals[loc]
    else:
        target_node = tree
        target_attr = "body"

    attr = getattr(target_node, target_attr)
    attr.append(comment)
    attr.sort(key=lambda x: (_get_end_lineno(x), isinstance(x, Comment)))

    # NOTE:
    # Due to some issues it's possible for comment nodes to go outside of their initial place
    # after the parse-unparse roundtip:
    #   before parse/unparse:
    #   ```
    #   # comment 0
    #   some_code  # comment 1
    #   ```
    #   after parse/unparse:
    #   ```
    #   # comment 0  # comment 1
    #   some_code
    #   ```
    # As temporary workaround I decided to correct inline attributes here so they don't
    # overlap with each other. This place should be revisited after solving following issues:
    # - https://github.com/t3rn0/ast-comments/issues/10
    # - https://github.com/t3rn0/ast-comments/issues/13
    for left, right in zip(attr[:-1], attr[1:]):
        if isinstance(left, Comment) and isinstance(right, Comment):
            right.inline = False


def _build_tree_intervals(node: ast.AST, source: str) -> _TreeIntervals:
    """NOTE: mutates lineno, end_lineno, end_col_offset on nodes that have them."""
    res = {}
    for node in ast.walk(node):
        attr_intervals = []
        for attr in _CONTAINER_ATTRS:
            if items := getattr(node, attr, None):
                if not isinstance(items, Iterable):
                    continue
                attr_intervals.append(
                    (*_extend_interval(_get_interval(items), source), attr)
                )
        if attr_intervals:
            # If the parent node hast lineno and end_lineno we extend them too, because there
            # could be comments at the end not covered by the intervals gathered in the attributes
            if hasattr(node, "lineno") and hasattr(node, "end_lineno"):
                low, high = _extend_interval((node.lineno, node.end_lineno), source)
                node.lineno = low
                node.end_lineno = high
                # also update the end col offset corresponding to the new line
                node.end_col_offset = len(source.split("\n")[high - 1])
            else:
                candidates_low = [min(attr_intervals)[0]]
                candidates_high = [max(attr_intervals)[1]]
                if hasattr(node, "lineno"):
                    candidates_low.append(node.lineno)
                if hasattr(node, "end_lineno"):
                    candidates_high.append(node.end_lineno)
                for child in ast.iter_child_nodes(node):
                    if hasattr(child, "lineno"):
                        candidates_low.append(child.lineno)
                    if hasattr(child, "end_lineno"):
                        candidates_high.append(child.end_lineno)
                low = min(candidates_low)
                high = max(candidates_high)

            res[(low, high)] = {"intervals": attr_intervals, "node": node}
    return res


def _extend_interval(interval: _t.Tuple[int, int], code: str) -> _t.Tuple[int, int]:
    """Expand interval bounds to capture surrounding lines at the same (or deeper) indentation."""
    lines = code.split("\n")
    # 1-indexed to match ast lineno
    lines.insert(0, "")

    low, high = interval
    skip_lower = False

    if low == high:
        start_indentation = _get_indentation_lvl(lines[low])
    else:
        lower_bound = _get_indentation_lvl(lines[low])
        start_indentation = max(
            lower_bound,
            _get_indentation_lvl(_get_first_line_not_comment(lines[low + 1 :])),
        )
        if start_indentation != lower_bound:
            skip_lower = True

    if not skip_lower:
        low = _extend_lower(low, lines, start_indentation)
    high = _extend_upper(high, lines, start_indentation)

    return low, high


def _extend_lower(low: int, lines: _t.List[str], indentation: int) -> int:
    while low - 1 > 0:
        if re.match(r"^ *#.*", lines[low - 1]) or indentation <= _get_indentation_lvl(
            lines[low - 1]
        ):
            low -= 1
        else:
            break
    return low


def _extend_upper(high: int, lines: _t.List[str], indentation: int) -> int:
    while high + 1 < len(lines):
        if indentation <= _get_indentation_lvl(lines[high + 1]):
            high += 1
        else:
            break
    return high


# Searches for the first line not being a comment
# In each block there must be at least one, otherwise the code is not valid
def _get_first_line_not_comment(lines: _t.List[str]):
    for line in lines:
        if not line.strip():
            continue
        if not re.match(r"^ *#.*", line):
            return line
    return ""


def _get_indentation_lvl(line: str) -> int:
    line = line.replace("\t", "    ")
    res = re.findall(r"^ *", line)
    indentation = 0
    if len(res) > 0:
        indentation = len(res[0])
    return indentation


def _get_end_lineno(node: ast.AST) -> int:
    if hasattr(node, "end_lineno"):
        return node.end_lineno
    end_linenos = [
        child.end_lineno
        for child in ast.iter_child_nodes(node)
        if hasattr(child, "end_lineno")
    ]
    if not end_linenos:
        raise ValueError(f"Cannot determine end_lineno for {type(node).__name__}")
    return max(end_linenos)


def _get_interval(items: _t.List[ast.AST]) -> _t.Tuple[int, int]:
    linenos, end_linenos = [], []
    for item in items:
        if hasattr(item, "lineno"):
            linenos.append(item.lineno)
        if hasattr(item, "end_lineno"):
            end_linenos.append(item.end_lineno)
        if not hasattr(item, "lineno") or not hasattr(item, "end_lineno"):
            for child in ast.iter_child_nodes(item):
                if hasattr(child, "lineno"):
                    linenos.append(child.lineno)
                if hasattr(child, "end_lineno"):
                    end_linenos.append(child.end_lineno)
    return min(linenos), max(end_linenos)


# `unparse` has been introduced in Python 3.9
if sys.version_info >= (3, 9):
    if sys.version_info < (3, 14):
        from ast import _Unparser as _AstUnparser
    else:
        from _ast_unparse import Unparser as _AstUnparser

    class _Unparser(_AstUnparser):
        def visit_Comment(self, node: Comment) -> None:
            if node.inline:
                self.write(f"  {node.value}")
            else:
                self.fill(node.value)

        def visit_If(self, node: ast.If) -> None:
            def _get_first_not_comment_idx(orelse: list[ast.stmt]) -> int:
                i = 0
                while i < len(orelse) and isinstance(orelse[i], Comment):
                    i += 1
                return i

            self.fill("if ")
            self.traverse(node.test)
            with self.block():
                self.traverse(node.body)
            # collapse nested ifs into equivalent elifs.
            while node.orelse:
                i = _get_first_not_comment_idx(node.orelse)
                if len(node.orelse[i:]) != 1 or not isinstance(node.orelse[i], ast.If):
                    break
                for c_node in node.orelse[:i]:
                    self.traverse(c_node)
                node = node.orelse[i]
                self.fill("elif ")
                self.traverse(node.test)
                with self.block():
                    self.traverse(node.body)
            # final else
            if node.orelse:
                self.fill("else")
                with self.block():
                    self.traverse(node.orelse)

    def unparse(ast_obj: ast.AST) -> str:
        return _Unparser().visit(ast_obj)


def pre_compile_fixer(tree: ast.AST) -> ast.AST:
    """
    The parse output from ast_comments cannot compile (see issue #23). This function can be
    run to fix the output so that it can compile.  This transformer strips out Comment nodes.
    """

    class RewriteComments(ast.NodeTransformer):
        def visit_Comment(self, node: ast.AST) -> ast.AST:
            return None

    return RewriteComments().visit(tree)

#!/usr/bin/env python3
from _ast import Expr
from _ast import ImportFrom
import ast
import copy
import os
from typing import Callable
from typing import Optional
from typing import TypedDict
from typing import TypeVar
from typing import Union

from ddtrace.internal.compat import is_at_least_py

from .._constants import IAST
from .._metrics import _set_metric_iast_instrumented_propagation
from ..constants import DEFAULT_COMMAND_INJECTION_FUNCTIONS
from ..constants import DEFAULT_PATH_TRAVERSAL_FUNCTIONS
from ..constants import DEFAULT_SOURCE_IO_FUNCTIONS
from ..constants import DEFAULT_SSRF_FUNCTIONS
from ..constants import DEFAULT_WEAK_RANDOMNESS_FUNCTIONS


_PREFIX = IAST.PATCH_ADDED_SYMBOL_PREFIX
_AVOID_CONVERT = "avoid_convert"
_ORIGINAL_EXPR_TEXT = "_original_expr_text"
_AstNode = TypeVar("_AstNode", bound=ast.AST)
CODE_TYPE_FIRST_PARTY = "first_party"
CODE_TYPE_DD = "datadog"
CODE_TYPE_SITE_PACKAGES = "site_packages"
CODE_TYPE_STDLIB = "stdlib"
TAINT_SINK_FUNCTION_REPLACEMENT = _PREFIX + "taint_sinks.ast_function"
SOURCES_FUNCTION_REPLACEMENT = _PREFIX + "sources.ast_function"


def _mark_avoid_convert_recursively(node: Optional[ast.AST]) -> None:
    if node is not None:
        setattr(node, _AVOID_CONVERT, True)
        for child in ast.iter_child_nodes(node):
            _mark_avoid_convert_recursively(child)


class _TaintSinkSpec(TypedDict):
    weak_randomness: set[str]
    path_traversal: dict[str, set[str]]
    cmd_injection: dict[str, set[str]]
    ssrf: dict[str, set[str]]
    disabled: set[str]


class _AspectsSpec(TypedDict):
    definitions_module: str
    alias_module: str
    functions: dict[str, str]
    stringalike_methods: dict[str, str]
    slices: dict[str, str]
    module_functions: dict[str, dict[str, str]]
    operators: dict[Union[type[ast.operator], str], str]
    excluded_from_patching: dict[str, dict[str, tuple[str, ...]]]
    taint_sinks: _TaintSinkSpec
    sources: dict[str, dict[str, set[str]]]


_ASPECTS_SPEC: _AspectsSpec = {
    "definitions_module": "ddtrace.appsec._iast._taint_tracking.aspects",
    "alias_module": _PREFIX + "aspects",
    "functions": {
        "StringIO": _PREFIX + "aspects.stringio_aspect",
        "BytesIO": _PREFIX + "aspects.bytesio_aspect",
        "str": _PREFIX + "aspects.str_aspect",
        "bytes": _PREFIX + "aspects.bytes_aspect",
        "bytearray": _PREFIX + "aspects.bytearray_aspect",
        "ddtrace_iast_flask_patch": _PREFIX + "aspects.empty_func",  # To avoid recursion
    },
    "stringalike_methods": {
        "StringIO": _PREFIX + "aspects.stringio_aspect",
        "BytesIO": _PREFIX + "aspects.bytesio_aspect",
        "decode": _PREFIX + "aspects.decode_aspect",
        "join": _PREFIX + "aspects.join_aspect",
        "encode": _PREFIX + "aspects.encode_aspect",
        "extend": _PREFIX + "aspects.bytearray_extend_aspect",
        "upper": _PREFIX + "aspects.upper_aspect",
        "lower": _PREFIX + "aspects.lower_aspect",
        "replace": _PREFIX + "aspects.replace_aspect",
        "swapcase": _PREFIX + "aspects.swapcase_aspect",
        "title": _PREFIX + "aspects.title_aspect",
        "capitalize": _PREFIX + "aspects.capitalize_aspect",
        "casefold": _PREFIX + "aspects.casefold_aspect",
        "translate": _PREFIX + "aspects.translate_aspect",
        "format": _PREFIX + "aspects.format_aspect",
        "format_map": _PREFIX + "aspects.format_map_aspect",
        "zfill": _PREFIX + "aspects.zfill_aspect",
        "ljust": _PREFIX + "aspects.ljust_aspect",
        "split": _PREFIX + "aspects.split_aspect",  # Both regular split and re.split
        "rsplit": _PREFIX + "aspects.rsplit_aspect",
        "splitlines": _PREFIX + "aspects.splitlines_aspect",
        "lstrip": _PREFIX + "aspects.lstrip_aspect",
        "rstrip": _PREFIX + "aspects.rstrip_aspect",
        "strip": _PREFIX + "aspects.strip_aspect",
        # re module and re.Match methods
        "findall": _PREFIX + "aspects.re_findall_aspect",
        "finditer": _PREFIX + "aspects.re_finditer_aspect",
        "fullmatch": _PREFIX + "aspects.re_fullmatch_aspect",
        "expand": _PREFIX + "aspects.re_expand_aspect",
        "group": _PREFIX + "aspects.re_group_aspect",
        "groups": _PREFIX + "aspects.re_groups_aspect",
        "match": _PREFIX + "aspects.re_match_aspect",
        "search": _PREFIX + "aspects.re_search_aspect",
        "sub": _PREFIX + "aspects.re_sub_aspect",
        "subn": _PREFIX + "aspects.re_subn_aspect",
    },
    # Replacement function for indexes and ranges
    "slices": {
        "index": _PREFIX + "aspects.index_aspect",
        "slice": _PREFIX + "aspects.slice_aspect",
    },
    # Replacement functions for modules
    "module_functions": {
        "json": {
            "loads": _PREFIX + "aspects.json_loads_aspect",
        },
        "os.path": {
            "basename": _PREFIX + "aspects.ospathbasename_aspect",
            "dirname": _PREFIX + "aspects.ospathdirname_aspect",
            "join": _PREFIX + "aspects.ospathjoin_aspect",
            "normcase": _PREFIX + "aspects.ospathnormcase_aspect",
            "split": _PREFIX + "aspects.ospathsplit_aspect",
            "splitext": _PREFIX + "aspects.ospathsplitext_aspect",
        },
    },
    "operators": {
        ast.Add: _PREFIX + "aspects.add_aspect",
        "INPLACE_ADD": _PREFIX + "aspects.add_inplace_aspect",
        "FORMAT_VALUE": _PREFIX + "aspects.format_value_aspect",
        ast.Mod: _PREFIX + "aspects.modulo_aspect",
        "BUILD_STRING": _PREFIX + "aspects.build_string_aspect",
        "TEMPLATE_STRING": _PREFIX + "aspects.template_string_aspect",
    },
    "excluded_from_patching": {
        # Key: module being patched
        # Value: dict with more info
        "django.utils.formats": {
            # Key: called functions that won't be patched. E.g.: for this module
            # not a single call for format on any function will be patched.
            #
            # Value: function definitions. E.g.: we won't patch any Call node inside
            # the iter_format_modules(). If we, for example, had 'foo': ('bar', 'baz')
            # it would mean that we wouldn't patch any call to foo() done inside the
            # bar() or baz() function definitions.
            "format": ("",),
            "": ("iter_format_modules",),
        },
        "django.utils.log": {
            "": ("",),
        },
        "django.utils.html": {"": ("format_html", "format_html_join")},
        "sqlalchemy.sql.compiler": {"": ("_requires_quotes",)},
        # Our added functions
        "": {"": (f"{_PREFIX}dir", f"{_PREFIX}set_dir_filter")},
    },
    # This is a set since all functions will be replaced by taint_sink_functions
    "taint_sinks": {
        "weak_randomness": DEFAULT_WEAK_RANDOMNESS_FUNCTIONS,
        "path_traversal": DEFAULT_PATH_TRAVERSAL_FUNCTIONS,
        "cmd_injection": DEFAULT_COMMAND_INJECTION_FUNCTIONS,
        "ssrf": DEFAULT_SSRF_FUNCTIONS,
        # These explicitly WON'T be replaced by taint_sink_function:
        "disabled": {
            "__new__",
            "__init__",
            "__dir__",
            "__repr__",
            "super",
        },
    },
    "sources": {"io": DEFAULT_SOURCE_IO_FUNCTIONS, "disabled": {}},
}


if is_at_least_py(3, 12):
    _ASPECTS_SPEC["module_functions"]["os.path"]["splitroot"] = _PREFIX + "aspects.ospathsplitroot_aspect"

if is_at_least_py(3, 12) or os.name == "nt":
    _ASPECTS_SPEC["module_functions"]["os.path"]["splitdrive"] = _PREFIX + "aspects.ospathsplitdrive_aspect"


class AstVisitor(ast.NodeTransformer):
    _current_function_name: Optional[str] = None

    def __init__(
        self,
        filename: str = "",
        module_name: str = "",
    ) -> None:
        self._sinkpoints_spec = {
            "definitions_module": "ddtrace.appsec._iast.taint_sinks",
            "alias_module": _PREFIX + "taint_sinks",
        }
        self._source_spec = {
            "definitions_module": "ddtrace.appsec._iast.sources",
            "alias_module": _PREFIX + "sources",
        }

        self._aspect_index = _ASPECTS_SPEC["slices"]["index"]
        self._aspect_slice = _ASPECTS_SPEC["slices"]["slice"]
        self._aspect_functions = _ASPECTS_SPEC["functions"]
        self._aspect_operators = _ASPECTS_SPEC["operators"]
        self._aspect_methods = _ASPECTS_SPEC["stringalike_methods"]
        self._aspect_modules = _ASPECTS_SPEC["module_functions"]
        self._aspect_format_value = _ASPECTS_SPEC["operators"]["FORMAT_VALUE"]
        self._aspect_build_string = _ASPECTS_SPEC["operators"]["BUILD_STRING"]
        self._aspect_template_string = _ASPECTS_SPEC["operators"]["TEMPLATE_STRING"]

        # Sink points
        self._taint_sink_replace_any = self._merge_dicts(
            _ASPECTS_SPEC["taint_sinks"]["weak_randomness"],
            *[functions for module, functions in _ASPECTS_SPEC["taint_sinks"]["path_traversal"].items()],
            *[functions for module, functions in _ASPECTS_SPEC["taint_sinks"]["cmd_injection"].items()],
            *[functions for module, functions in _ASPECTS_SPEC["taint_sinks"]["ssrf"].items()],
        )
        self._source_replace_any = self._merge_dicts(
            *[functions for module, functions in _ASPECTS_SPEC["sources"]["io"].items()],
        )

        self._taint_sink_replace_disabled = _ASPECTS_SPEC["taint_sinks"]["disabled"]

        self.update_location(filename, module_name)
        self.allowed_replacements = {CODE_TYPE_FIRST_PARTY, CODE_TYPE_SITE_PACKAGES}

    def update_location(self, filename: str = "", module_name: str = "") -> None:
        self.filename = filename
        self.module_name = module_name
        self.ast_modified = False

        excluded_from_patching = _ASPECTS_SPEC["excluded_from_patching"]
        self.excluded_functions = excluded_from_patching.get(self.module_name, {})
        self.dont_patch_these_functionsdefs = set()
        for _, v in self.excluded_functions.items():
            if v:
                for i in v:
                    self.dont_patch_these_functionsdefs.add(i)

        # This will be enabled when we find a module and function where we avoid doing
        # replacements and enabled again on all the others
        self.replacements_disabled_for_functiondef = False
        self._current_function_name = None

        self.codetype = CODE_TYPE_FIRST_PARTY
        if "ast/tests/fixtures" in self.filename:
            self.codetype = CODE_TYPE_FIRST_PARTY
        elif "ddtrace" in self.filename and ("site-packages" in self.filename or "dist-packages" in self.filename):
            self.codetype = CODE_TYPE_DD
        elif "site-packages" in self.filename or "dist-packages" in self.filename:
            self.codetype = CODE_TYPE_SITE_PACKAGES
        elif "lib/python" in self.filename:
            self.codetype = CODE_TYPE_STDLIB

    @staticmethod
    def _merge_dicts(*args_functions: set[str]) -> set[str]:
        merged_set = set()

        for functions in args_functions:
            merged_set.update(functions)

        return merged_set

    @staticmethod
    def _is_string_node(node: ast.AST) -> bool:
        if isinstance(node, ast.Constant) and isinstance(node.value, IAST.TEXT_TYPES):
            return True

        return False

    @staticmethod
    def _is_numeric_node(node: ast.AST) -> bool:
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return True

        return False

    def _is_node_constant_or_binop(self, node: ast.AST) -> bool:
        return self._is_string_node(node) or self._is_numeric_node(node) or isinstance(node, ast.BinOp)

    def _is_call_excluded(self, func_name_node: str) -> bool:
        if not self.excluded_functions:
            return False
        excluded_for_caller = self.excluded_functions.get(func_name_node, tuple()) + self.excluded_functions.get(
            "", tuple()
        )
        return "" in excluded_for_caller or (
            self._current_function_name is not None and self._current_function_name in excluded_for_caller
        )

    def _is_string_format_with_literals(self, call_node: ast.Call, func: ast.Attribute) -> bool:
        return (
            self._is_string_node(func.value)
            and func.attr == "format"
            and all(map(self._is_node_constant_or_binop, call_node.args))
            and all(self._is_node_constant_or_binop(keyword.value) for keyword in call_node.keywords)
        )

    def _should_replace_with_taint_sink(self, function_name: str) -> bool:
        return function_name not in self._taint_sink_replace_disabled and function_name in self._taint_sink_replace_any

    @staticmethod
    def _node(type_: Callable[..., _AstNode], pos_from_node: ast.AST, **kwargs: object) -> _AstNode:
        """
        Abstract some basic differences in node structure between versions
        """

        # Some nodes (like Module) dont have position
        lineno = getattr(pos_from_node, "lineno", 1)
        col_offset = getattr(pos_from_node, "col_offset", 0)

        # Py38+
        end_lineno = getattr(pos_from_node, "end_lineno", 1)
        end_col_offset = getattr(pos_from_node, "end_col_offset", 0)

        return type_(
            lineno=lineno, end_lineno=end_lineno, col_offset=col_offset, end_col_offset=end_col_offset, **kwargs
        )

    def _name_node(self, from_node: ast.AST, _id: str, ctx: ast.expr_context = ast.Load()) -> ast.Name:  # noqa: B008
        return self._node(
            ast.Name,
            from_node,
            id=_id,
            ctx=ctx,
        )

    def _attr_node(self, from_node: ast.AST, attr: str, ctx: ast.expr_context = ast.Load()) -> ast.Attribute:  # noqa: B008
        attr_attr = ""
        name_attr = ""
        if attr:
            aspect_split = attr.split(".")
            if len(aspect_split) > 1:
                attr_attr = aspect_split[1]
                name_attr = aspect_split[0]

        name_node = self._name_node(from_node, name_attr, ctx=ctx)
        return self._node(ast.Attribute, from_node, attr=attr_attr, ctx=ctx, value=name_node)

    @staticmethod
    def find_insert_position(module_node: ast.Module) -> int:
        insert_position = 0
        from_future_import_found = False
        import_found = False

        # Check all nodes that are "from __future__ import...", as we must insert after them.
        #
        # Caveat:
        # - body_node.lineno doesn't work because a large docstring changes the lineno
        #   but not the position in the nodes (i.e. this can happen: lineno==52, position==2)
        # TODO: Test and implement cases with docstrings before future imports, etc.
        for body_node in module_node.body:
            insert_position += 1
            if isinstance(body_node, ImportFrom) and body_node.module == "__future__":
                import_found = True
                from_future_import_found = True
            # As soon as we start a non-futuristic import we can stop looking
            elif isinstance(body_node, ImportFrom):
                import_found = True
            elif isinstance(body_node, Expr) and not import_found:
                continue
            elif from_future_import_found:
                insert_position -= 1
                break
            else:
                break

        if not from_future_import_found:
            # No futuristic import found, reset the position to 0
            insert_position = 0

        return insert_position

    @staticmethod
    def _none_constant(from_node: ast.expr) -> ast.Constant:  # noqa: B008
        return ast.Constant(
            lineno=from_node.lineno,
            col_offset=from_node.col_offset,
            end_lineno=from_node.end_lineno,
            end_col_offset=from_node.end_col_offset,
            value=None,
            kind=None,
        )

    @staticmethod
    def _int_constant(from_node: ast.expr, value: int) -> ast.Constant:
        return ast.Constant(
            lineno=from_node.lineno,
            col_offset=from_node.col_offset,
            end_lineno=getattr(from_node, "end_lineno", from_node.lineno),
            end_col_offset=from_node.col_offset + 1,
            value=value,
            kind=None,
        )

    def _call_node(self, from_node: ast.AST, func: ast.expr, args: list[ast.expr]) -> ast.Call:
        return self._node(ast.Call, from_node, func=func, args=args, keywords=[])

    def visit_Module(self, node: ast.Module) -> ast.Module:
        """
        Insert the import statement for the replacements module
        """
        insert_position = self.find_insert_position(node)

        definitions_module = _ASPECTS_SPEC["definitions_module"]
        replacements_import = self._node(
            ast.Import,
            node,
            names=[
                ast.alias(
                    lineno=1,
                    col_offset=0,
                    name=definitions_module,
                    asname=_ASPECTS_SPEC["alias_module"],
                )
            ],
        )
        node.body.insert(insert_position, replacements_import)

        definitions_module = self._sinkpoints_spec["definitions_module"]
        replacements_import = self._node(
            ast.Import,
            node,
            names=[
                ast.alias(
                    lineno=1,
                    col_offset=0,
                    name=definitions_module,
                    asname=self._sinkpoints_spec["alias_module"],
                )
            ],
        )
        node.body.insert(insert_position, replacements_import)

        definitions_module = self._source_spec["definitions_module"]
        replacements_import = self._node(
            ast.Import,
            node,
            names=[
                ast.alias(
                    lineno=1,
                    col_offset=0,
                    name=definitions_module,
                    asname=self._source_spec["alias_module"],
                )
            ],
        )
        node.body.insert(insert_position, replacements_import)
        # Must be called here instead of the start so the line offset is already
        # processed
        self.generic_visit(node)
        return node

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.FunctionDef:
        """
        Special case for some tests which would enter in a patching
        loop otherwise when visiting the check functions
        """
        if f"{_PREFIX}dir" in node.name or f"{_PREFIX}set_dir_filter" in node.name:
            return node

        self.replacements_disabled_for_functiondef = node.name in self.dont_patch_these_functionsdefs

        if hasattr(node.args, "vararg") and node.args.vararg:
            if node.args.vararg.annotation:
                _mark_avoid_convert_recursively(node.args.vararg.annotation)

        if hasattr(node.args, "kwarg") and node.args.kwarg:
            if node.args.kwarg.annotation:
                _mark_avoid_convert_recursively(node.args.kwarg.annotation)

        if hasattr(node, "returns"):
            _mark_avoid_convert_recursively(node.returns)

        for i in node.args.args:
            if hasattr(i, "annotation"):
                _mark_avoid_convert_recursively(i.annotation)

        if hasattr(node.args, "kwonlyargs"):
            for i in node.args.kwonlyargs:
                if hasattr(i, "annotation"):
                    _mark_avoid_convert_recursively(i.annotation)

        if hasattr(node.args, "posonlyargs"):
            for i in node.args.posonlyargs:
                if hasattr(i, "annotation"):
                    _mark_avoid_convert_recursively(i.annotation)

        self.generic_visit(node)
        self._current_function_name = None

        return node

    def visit_Call(self, node: ast.Call) -> ast.Call:
        """
        Replace a call or method
        """
        self.generic_visit(node)
        func_member = node.func
        call_modified = False
        if self.replacements_disabled_for_functiondef:
            return node

        if isinstance(func_member, ast.Name) and func_member.id:
            # Normal function call with func=Name(...), just change the name
            func_name_node = func_member.id
            aspect = self._aspect_functions.get(func_name_node)
            if aspect:
                # Send 0 as flag_added_args value
                node.args.insert(0, self._int_constant(node, 0))
                # Insert original function name as first parameter
                node.args.insert(0, self._name_node(node, func_name_node, ctx=ast.Load()))
                # Substitute function call
                node.func = self._attr_node(node, aspect)
                self.ast_modified = call_modified = True

        # Call [attr] -> Attribute [value]-> Attribute [value]-> Attribute
        # a.b.c.method()
        # replaced_method(a.b.c)
        elif isinstance(func_member, ast.Attribute):
            # Method call:
            method_name = func_member.attr

            if self._is_call_excluded(method_name):
                # Early return if method is excluded
                return node

            if self._is_string_format_with_literals(node, func_member):
                return node

            # This resolve moduleparent.modulechild.name
            # TODO: use the better Hdiv method with a decorator
            func_value = func_member.value
            key = None
            if isinstance(func_value, ast.Name):
                key = func_value.id
            elif isinstance(func_value, ast.Attribute) and func_value.attr:
                if isinstance(func_value.value, ast.Name) and func_value.value.id:
                    # e.g. "os.path"
                    key = func_value.value.id + "." + func_value.attr
                else:
                    key = method_name

            module_aspects = self._aspect_modules.get(key) if key else None
            # An empty mapping still identifies a module symbol and prevents a string method rewrite.
            if module_aspects is not None:
                aspect = module_aspects.get(method_name)
                if aspect:
                    node.func = self._attr_node(node, aspect)
                    self.ast_modified = call_modified = True
            else:
                # Not a module symbol, check if it's a known string method
                aspect = self._aspect_methods.get(method_name)

                if aspect:
                    # Move the Attribute.value to 'args'
                    new_arg = func_member.value
                    node.args.insert(0, new_arg)
                    # Send 1 as flag_added_args value
                    node.args.insert(0, self._int_constant(node, 1))

                    # Insert None as first parameter instead of a.b.c.method
                    # to avoid unexpected side effects such as a.b.read(4).method
                    node.args.insert(0, self._none_constant(node))

                    # Create a new Name node for the replacement and set it as node.func
                    node.func = self._attr_node(node, aspect)
                    self.ast_modified = call_modified = True
                elif method_name in self._source_replace_any:
                    # Send 0 as flag_added_args value
                    node.args.insert(0, self._int_constant(node, 0))
                    node.args.insert(0, copy.copy(node.func))
                    node.func = self._attr_node(node, SOURCES_FUNCTION_REPLACEMENT)
                    self.ast_modified = call_modified = True

        if self.codetype in self.allowed_replacements:
            func = node.func
            if isinstance(func, (ast.Name, ast.Attribute)):
                function_name = func.id if isinstance(func, ast.Name) else func.attr
                if self._should_replace_with_taint_sink(function_name):
                    # Send 0 as flag_added_args value
                    node.args.insert(0, self._int_constant(node, 0))
                    node.args.insert(0, copy.copy(func))
                    node.func = self._attr_node(node, TAINT_SINK_FUNCTION_REPLACEMENT)
                    self.ast_modified = call_modified = True

        if call_modified:
            _set_metric_iast_instrumented_propagation()

        return node

    def visit_BinOp(self, node: ast.BinOp) -> Union[ast.BinOp, ast.Call]:
        """
        Replace a binary operator
        """
        self.generic_visit(node)
        operator = node.op

        aspect = self._aspect_operators.get(operator.__class__)
        if aspect:
            self.ast_modified = True
            _set_metric_iast_instrumented_propagation()

            return ast.Call(self._attr_node(node, aspect), [node.left, node.right], [])

        return node

    def visit_AugAssign(self, node: ast.AugAssign) -> Union[ast.AugAssign, ast.Assign]:
        """
        Replace an inplace add or multiply (+= / *=)
        """
        self.generic_visit(node)

        if node.op.__class__ == ast.Add:
            # Optimization: ignore augassigns where the right side term is an integer since
            # they can't apply to strings
            if self._is_numeric_node(node.value):
                return node

            replacement_func = self._aspect_operators["INPLACE_ADD"]

            # Regular inplace add for non-subscript targets
            func_arg1 = copy.deepcopy(node.target)
            func_arg1.ctx = ast.Load()
            func_arg2 = copy.deepcopy(node.value)
            if isinstance(func_arg2, (ast.Attribute, ast.List, ast.Name, ast.Starred, ast.Subscript, ast.Tuple)):
                func_arg2.ctx = ast.Load()

            call_node = self._call_node(
                node,
                func=self._attr_node(node, replacement_func),
                args=[func_arg1, func_arg2],
            )

            self.ast_modified = True
            return self._node(
                ast.Assign,
                node,
                targets=[node.target],
                value=call_node,
                type_comment=None,
            )

        return node

    def visit_FormattedValue(self, node: ast.FormattedValue) -> Union[ast.FormattedValue, ast.Call]:
        """
        Visit a FormattedValue node which are the constituent atoms for the
        JoinedStr which are used to implement f-strings.
        """

        self.generic_visit(node)

        if hasattr(node, "value") and self._is_node_constant_or_binop(node.value):
            return node

        func_name_node = self._attr_node(node, self._aspect_format_value)

        options_int = self._node(
            ast.Constant,
            node,
            value=node.conversion,
            kind=None,
        )

        format_spec = node.format_spec if node.format_spec else self._none_constant(node)
        call_node = self._call_node(
            node,
            func=func_name_node,
            args=[node.value, options_int, format_spec],
        )

        self.ast_modified = True
        _set_metric_iast_instrumented_propagation()
        return call_node

    def visit_JoinedStr(self, node: ast.JoinedStr) -> Union[ast.JoinedStr, ast.Call]:
        """
        Replaced the JoinedStr AST node with a Call to the replacement function. Most of
        the work inside fstring is done by visit_FormattedValue above.
        """
        self.generic_visit(node)

        if all(
            map(
                lambda x: isinstance(x, ast.FormattedValue) or self._is_node_constant_or_binop(x),
                node.values,
            )
        ):
            return node

        func_name_node = self._attr_node(
            node,
            self._aspect_build_string,
            ctx=ast.Load(),
        )
        call_node = self._call_node(
            node,
            func=func_name_node,
            args=node.values,
        )

        self.ast_modified = True
        _set_metric_iast_instrumented_propagation()
        return call_node

    def visit_TemplateStr(self, node: ast.expr) -> ast.Call:
        """
        Replace the TemplateStr AST node (PEP-750 template strings) with a Call to the replacement function.
        Template strings contain Interpolation nodes and Constant nodes.
        We pass enough information to reconstruct the Template object with correct metadata.
        """
        # This method is dispatched for TemplateStr nodes on Python 3.14+.
        values: list[ast.expr] = getattr(node, "values")  # noqa: B009
        # IMPORTANT: Extract original expression texts BEFORE transforming the AST
        # Store them as attributes on the nodes so we can access them after transformation
        for part in values:
            value = getattr(part, "value", None)
            if not isinstance(part, ast.Constant) and isinstance(value, ast.expr):
                # This is an Interpolation node - save the original expression text
                setattr(part, _ORIGINAL_EXPR_TEXT, ast.unparse(value))

        # Now transform the AST (this will wrap expressions with aspect calls)
        self.generic_visit(node)

        # Build args for the aspect call:
        # - String constants: passed as-is (ast.Constant nodes)
        # - Interpolations: pass as ast.Tuple with (value_expr, expr_text, conversion, format_spec)
        args: list[ast.expr] = []
        for part in values:
            value = getattr(part, "value", None)
            if not isinstance(part, ast.Constant) and isinstance(value, ast.expr):
                # This is an Interpolation node
                # Use the original expression text we saved earlier
                expr_text = getattr(part, _ORIGINAL_EXPR_TEXT, ast.unparse(value))

                # Get conversion: -1 means no conversion, otherwise 's', 'r', or 'a'
                conversion_value = getattr(part, "conversion", -1)
                if not isinstance(conversion_value, int) or conversion_value == -1:
                    conversion_node = ast.Constant(value=None)
                else:
                    # Convert integer to character: 115='s', 114='r', 97='a'
                    conversion_char = chr(conversion_value)
                    conversion_node = ast.Constant(value=conversion_char)

                # Get format_spec
                format_spec_node = getattr(part, "format_spec", None)
                format_spec_ast: ast.expr
                if not isinstance(format_spec_node, ast.expr):
                    format_spec_ast = ast.Constant(value="")
                else:
                    # format_spec could be an expression, we'll evaluate it at runtime
                    format_spec_ast = format_spec_node

                # Create a tuple: (value_expr, expr_text, conversion, format_spec)
                interp_tuple = ast.Tuple(
                    elts=[
                        value,  # The expression to evaluate
                        ast.Constant(value=expr_text),  # Expression text
                        conversion_node,  # Conversion
                        format_spec_ast,  # Format spec
                    ],
                    ctx=ast.Load(),
                )
                args.append(interp_tuple)
            else:
                # This is a Constant node (string part)
                args.append(part)

        func_name_node = self._attr_node(
            node,
            self._aspect_template_string,
            ctx=ast.Load(),
        )
        call_node = self._call_node(
            node,
            func=func_name_node,
            args=args,
        )

        self.ast_modified = True
        _set_metric_iast_instrumented_propagation()
        return call_node

    def visit_Assign(self, node: ast.Assign) -> ast.Assign:
        """
        Add the ignore marks for left-side subscripts or list/tuples to avoid problems
        later with the visit_Subscript node.
        """
        if isinstance(node.value, ast.Subscript):
            if hasattr(node.value, "value") and hasattr(node.value.value, "id"):
                # Best effort to avoid converting type definitions
                # Support both typing module style (Dict, List, Tuple) and Python 3.9+ style (dict, list, tuple)
                if node.value.value.id in (
                    "Callable",
                    "Dict",
                    "dict",
                    "Generator",
                    "List",
                    "list",
                    "Optional",
                    "Sequence",
                    "Tuple",
                    "tuple",
                    "Type",
                    "TypeVar",
                    "Union",
                ):
                    _mark_avoid_convert_recursively(node.value)

        for target in node.targets:
            if isinstance(target, ast.Subscript):
                # We can't assign to a function call, which is anyway going to rewrite
                # the index destination so we just ignore that target
                setattr(target, _AVOID_CONVERT, True)
            elif isinstance(target, (ast.List, ast.Tuple)):
                # Same for lists/tuples on the left side of the assignment
                for element in target.elts:
                    if isinstance(element, ast.Subscript):
                        setattr(element, _AVOID_CONVERT, True)

            # Create a normal assignment. This way we decompose multiple assignments
        self.generic_visit(node)
        return node

    def visit_Delete(self, node: ast.Delete) -> ast.Delete:
        # del replaced_index(foo, bar) would fail so avoid converting the right hand side
        # since it's going to be deleted anyway

        for target in node.targets:
            if isinstance(target, ast.Subscript):
                setattr(target, _AVOID_CONVERT, True)

        self.generic_visit(node)
        return node

    def visit_AnnAssign(self, node: ast.AnnAssign) -> ast.AnnAssign:
        # AnnAssign is a type annotation, we don't need to convert it
        # and we avoid converting any subscript inside it.
        _mark_avoid_convert_recursively(node)
        self.generic_visit(node)
        return node

    def visit_ClassDef(self, node: ast.ClassDef) -> ast.ClassDef:
        for i in node.bases:
            _mark_avoid_convert_recursively(i)

        self.generic_visit(node)
        return node

    def visit_Subscript(self, node: ast.Subscript) -> Union[ast.Subscript, ast.Call]:
        """
        Turn an indexes[1] and slices[0:1:2] into the replacement function call
        Optimization: dont convert if the indexes are strings
        """
        self.generic_visit(node)

        # We mark nodes to avoid_convert (check visit_Delete, visit_AugAssign, visit_Assign) due to complex
        # expressions that raise errors when try to replace with index aspects
        if hasattr(node, _AVOID_CONVERT):
            return node

        # We only want to convert subscript nodes that are being used as a load.
        # That means, no Delete or Store contexts.
        if not isinstance(node.ctx, ast.Load):
            return node

        # Optimization: String literal slices and indexes are not patched
        if self._is_string_node(node.value):
            return node

        if isinstance(node.slice, ast.Slice):
            # Slice[0:1:2]. The other cases in this if are Indexes[0]
            aspect = self._aspect_slice
            none_node = self._none_constant(node)
            lower = none_node if node.slice.lower is None else node.slice.lower
            upper = none_node if node.slice.upper is None else node.slice.upper
            step = none_node if node.slice.step is None else node.slice.step
            args = [node.value, lower, upper, step]
        else:
            # Index case: node.slice is directly an unwrapped value
            # (e.g. Constant for a number, Name for a var, etc)
            if self._is_string_node(node.slice):
                return node
            aspect = self._aspect_index
            args = [node.value, node.slice]

        self.ast_modified = True
        return self._call_node(node, func=self._attr_node(node, aspect), args=args)

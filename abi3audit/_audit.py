"""
Core auditing logic for shared objects.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from abi3info import DATAS, FUNCTIONS
from abi3info.models import Data, Function, PyVersion, Symbol
from rich.console import Console, ConsoleOptions, RenderResult
from rich.table import Table

from abi3audit._object import SharedObject
from abi3audit._state import status

logger = logging.getLogger(__name__)


class AuditError(Exception):
    pass


@dataclass(frozen=True, eq=True)
class AuditResult:
    so: SharedObject
    baseline: PyVersion
    computed: PyVersion
    non_abi3_symbols: set[Symbol]
    future_abi3_objects: set[Function | Data]
    missing_modexports: set[Symbol]

    def is_abi3(self) -> bool:
        return len(self.non_abi3_symbols) == 0

    def is_abi3_baseline_compatible(self) -> bool:
        # TODO(ww): Why does PyVersion.__le__ not typecheck as bool?
        return bool(self.baseline >= self.computed)

    def json(self) -> dict[str, Any]:
        return {
            "is_abi3": self.is_abi3(),
            "is_abi3_baseline_compatible": self.is_abi3_baseline_compatible(),
            "baseline": str(self.baseline),
            "computed": str(self.computed),
            "non_abi3_symbols": [sym.name for sym in self.non_abi3_symbols],
            "future_abi3_objects": {
                obj.symbol.name: str(obj.added) for obj in self.future_abi3_objects
            },
            "missing_modexports": self.missing_modexports,
        }

    def __bool__(self) -> bool:
        return (
            self.is_abi3()
            and self.is_abi3_baseline_compatible()
            and len(self.missing_modexports) == 0
        )

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        """
        The rich representation of an audit result.

        If problems are found, renders a table of ABI3 violations/mismatches with
        the name and ABI3 version (or a "not ABI3" marker) of each offending symbol.

        If no problems are found, renders a short "OK" message.
        """
        has_violations = (
            self.non_abi3_symbols or self.computed > self.baseline or self.missing_modexports
        )
        if has_violations:
            table = Table()
            table.add_column("Symbol")
            table.add_column("Version")

            if self.non_abi3_symbols:
                yield f"[red]:thumbs_down: [green]{self.so}[/green] has non-ABI3 symbols"
            if self.computed > self.baseline:
                yield (
                    f"[yellow]:thumbs_down: [green]{self.so}[/green] uses the Python "
                    f"[blue]{self.computed}[/blue] ABI, but is tagged for the Python "
                    f"[red]{self.baseline}[/red] ABI"
                )
            for sym in self.non_abi3_symbols:
                table.add_row(sym.name, "not ABI3")
            for obj in self.future_abi3_objects:
                table.add_row(obj.symbol.name, str(obj.added))
            for sym in self.missing_modexports:
                table.add_row(sym.name, "no matching PyModExport function")
            yield table
        else:
            yield f"[green]:thumbs_up: {self.so}"


def _check_init_functions(init_function_symbols: set[Symbol], is_abi3t: bool) -> set[Symbol]:
    if not is_abi3t:
        return set()
    missing_modexports = set()
    symbol_names = {sym.name for sym in init_function_symbols}
    for symbol in init_function_symbols:
        name = symbol.name
        if name.startswith(("PyInit_", "PyInitU_")):
            expected_name = "PyModExport" + name[len("PyInit") :]
            if expected_name not in symbol_names:
                missing_modexports.add(symbol)
    return missing_modexports


def audit(
    so: SharedObject,
    assume_minimum_abi3: PyVersion | None = PyVersion(3, 2),
    is_abi3t: bool | None = None,
) -> AuditResult:
    # We might fail to retrieve a minimum abi3 baseline if our context
    # (the shared object or its containing wheel) isn't actually tagged
    # as abi3 compatible.
    baseline = so.abi3_version(assume_lowest=assume_minimum_abi3)
    is_abi3t = so.is_abi3t() if is_abi3t is None else is_abi3t
    if baseline is None:
        raise AuditError("failed to determine ABI version baseline: not abi3 tagged?")

    # In principle, our computed abi3 version could be lower than our baseline version,
    # if for example an abi3-py36 wheel only used interfaces present in abi3-py35.
    # But this wouldn't actually *make* the wheel abi3-py35, since CPython
    # does not guarantee backwards compatibility between abi3 versions.
    computed = baseline
    non_abi3_symbols = set()
    future_abi3_objects = set()
    init_functions = set()

    status.update(f"{so}: analyzing symbols")
    logger.debug(f"auditing {so}")
    try:
        for sym in so:
            maybe_abi3 = FUNCTIONS.get(sym)
            if maybe_abi3 is None:
                maybe_abi3 = DATAS.get(sym)

            if maybe_abi3 is not None and sym.visibility != "local":
                # Local symbols are fine, since they are inlined functions
                # from the CPython limited API.
                if maybe_abi3.added > computed:
                    computed = maybe_abi3.added
                if maybe_abi3.added > baseline:
                    future_abi3_objects.add(maybe_abi3)
            elif sym.name.startswith(("Py", "_Py")):
                # Exclude module initialization and export hooks. The suffix
                # normally matches the filename, but there can
                # be multiple if a shared object contains multiple extensions;
                # see https://github.com/pypa/abi3audit/issues/111.
                if sym.name.startswith(("PyInit_", "PyInitU_", "PyModExport_", "PyModExportU_")):
                    init_functions.add(sym)
                    continue
                # Local symbols are fine, since they are inlined functions
                # from the CPython limited API.
                if sym.visibility != "local":
                    non_abi3_symbols.add(sym)
        missing_modexports = _check_init_functions(init_functions, is_abi3t)
    except Exception as exc:
        raise AuditError(f"failed to collect symbols in shared object: {exc}") from exc

    return AuditResult(
        so, baseline, computed, non_abi3_symbols, future_abi3_objects, missing_modexports
    )

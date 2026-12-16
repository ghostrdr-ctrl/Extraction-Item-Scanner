"""Parse Passport POS extraction files (JSON / XML) into a searchable item index.

Besides items, a full-store extraction also carries the department
(merchandise code) and tax tables, which :func:`load_extraction` returns so
the register can show department names and charge the right tax.

Two extraction formats are supported, auto-detected by content:

* JSON  -- ``{"Items": {"count": N, "data": [ {ItemId, Description,
           UnitPrice, ScanCodes[...] , ...}, ... ]}}``
* XML   -- Gilbarco Passport ``PassportDataMaintenance`` documents.  Each item
           is an ``<ITTDetail>`` element carrying an ``<ItemCode>`` (the scan
           barcode + its ``POSCodeFormat``) and an ``<ITTData>`` block with the
           description and ``RegularSellPrice``.  This covers both the small
           ``Items.xml`` export and the big full-store export, which embeds the
           same ``<ITTDetail>`` elements among many other sections.

The module has no GUI dependencies so it can be unit-tested on its own.
"""

from __future__ import annotations

import codecs
import io
import json
import re
from dataclasses import dataclass, field
from typing import Iterable
import xml.etree.ElementTree as ET


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class Item:
    """A single sellable item, normalized across extraction formats."""

    item_id: str
    description: str
    price: float
    scan_codes: list[str] = field(default_factory=list)
    department: str = ""
    active: bool = True
    code_format: str = ""
    tax_id: str = ""  # item-level tax strategy ("" / "0" = use the department's)

    @property
    def primary_code(self) -> str:
        """Best code to show the user: first real barcode, else the item id."""
        return self.scan_codes[0] if self.scan_codes else self.item_id

    @property
    def all_codes(self) -> list[str]:
        """Every code this item can be found by (barcodes + internal id)."""
        codes = list(self.scan_codes)
        if self.item_id and self.item_id not in codes:
            codes.append(self.item_id)
        return codes


@dataclass
class TaxLevel:
    """One tax (a rate) inside a tax strategy."""

    level_id: str
    description: str
    rate: float  # fraction, e.g. 0.085 for 8.5 %
    minimum_taxable: float = 0.0


@dataclass
class TaxStrategy:
    """A Passport tax strategy: one or more tax levels charged together."""

    tax_id: str
    description: str
    levels: list[TaxLevel] = field(default_factory=list)

    @property
    def rate(self) -> float:
        """Combined rate of every level (levels are not compounded)."""
        return round(sum(lv.rate for lv in self.levels), 6)

    @property
    def label(self) -> str:
        pct = f"{self.rate * 100:.4f}".rstrip("0").rstrip(".")
        name = self.description or "Tax"
        return f"{self.tax_id} - {name} ({pct}%)"


@dataclass
class Department:
    """A Passport department (merchandise code)."""

    code: str
    name: str
    tax_id: str = ""
    active: bool = True
    in_file: bool = True  # False for a placeholder made from item references

    @property
    def label(self) -> str:
        return f"{self.code} - {self.name}" if self.name else str(self.code)


@dataclass
class Extraction:
    """Everything the app uses from one extraction file."""

    items: list[Item] = field(default_factory=list)
    departments: dict[str, Department] = field(default_factory=dict)
    taxes: dict[str, TaxStrategy] = field(default_factory=dict)
    store: str = ""
    repaired_bytes: int = 0  # non-UTF-8 bytes read as Windows-1252

    @property
    def is_full(self) -> bool:
        """True when the file carried department or tax tables, not just items."""
        return bool(self.taxes) or any(d.in_file for d in self.departments.values())

    @property
    def defined_department_count(self) -> int:
        return sum(1 for d in self.departments.values() if d.in_file)

    def department_name(self, code: str) -> str:
        dept = self.departments.get(str(code))
        return dept.name if dept else ""

    def tax_id_for(self, item: Item) -> str:
        """Tax strategy id an item is charged: its own, else its department's."""
        tax_id = _clean_id(item.tax_id)
        if not tax_id:
            dept = self.departments.get(item.department)
            tax_id = _clean_id(dept.tax_id) if dept else ""
        return tax_id

    def tax_for(self, item: Item) -> TaxStrategy | None:
        tax_id = self.tax_id_for(item)
        return self.taxes.get(tax_id) if tax_id else None

    def tax_ids_in_use(self) -> list[str]:
        """Every tax id the file defines or any item/department refers to."""
        ids = set(self.taxes)
        ids.update(d.tax_id for d in self.departments.values() if d.tax_id)
        ids.update(i.tax_id for i in self.items if i.tax_id)
        return sorted(ids, key=_sort_key)

    def fill_missing_departments(self) -> None:
        """Add a placeholder for each department code items use but the file
        does not define (every department, in an items-only export). Its tax
        is the one most of its items carry."""
        counts: dict[str, dict[str, int]] = {}
        for it in self.items:
            if it.department and it.department not in self.departments:
                per = counts.setdefault(it.department, {})
                if it.tax_id:
                    per[it.tax_id] = per.get(it.tax_id, 0) + 1
        for code, per in counts.items():
            tax_id = max(per, key=per.get) if per else ""
            self.departments[code] = Department(code=code, name="", tax_id=tax_id,
                                                in_file=False)

    def sorted_departments(self) -> list[Department]:
        return sorted(self.departments.values(), key=lambda d: _sort_key(d.code))


def _sort_key(code: str):
    """Numeric codes in number order, then anything else alphabetically."""
    return (0, int(code), "") if str(code).isdigit() else (1, 0, str(code))


# ---------------------------------------------------------------------------
# Format detection + parsing
# ---------------------------------------------------------------------------

_XML_ENCODING = re.compile(rb"""^\s*<\?xml[^>]*encoding=["']([^"']+)["']""")


def _read_utf8(path: str) -> tuple[bytes, int]:
    """File bytes as valid UTF-8, plus how many bytes had to be repaired.

    Passport writes ``encoding="UTF-8"`` in its header but can put raw
    Windows-1252 bytes in item descriptions (an accented letter such as the
    "e" in "Cafe"). One such byte makes a strict parser reject the whole
    file, so those bytes are read as Windows-1252 and re-encoded.
    """
    with open(path, "rb") as fh:
        data = fh.read()
    if data.startswith(codecs.BOM_UTF8):
        data = data[len(codecs.BOM_UTF8):]
    declared = _XML_ENCODING.match(data[:200])
    if declared and declared.group(1).decode("ascii", "replace").lower() not in ("utf-8", "utf8"):
        return data, 0  # another declared encoding: leave it to the parser
    pieces: list[str] = []
    repaired = 0
    pos = 0
    while True:
        try:
            pieces.append(data[pos:].decode("utf-8"))
            break
        except UnicodeDecodeError as err:
            bad = pos + err.start
            pieces.append(data[pos:bad].decode("utf-8"))
            pieces.append(data[bad:bad + 1].decode("cp1252", errors="replace"))
            repaired += 1
            pos = bad + 1
    if not repaired:
        return data, 0
    return "".join(pieces).encode("utf-8"), repaired


def load_extraction(path: str) -> Extraction:
    """Load *path* (items, departments, taxes), auto-detecting JSON vs XML."""
    data, repaired = _read_utf8(path)
    head = data[:64].lstrip()
    if head.startswith(b"{") or head.startswith(b"["):
        ext = _parse_json(data)
        ext.repaired_bytes = repaired
        return ext
    if head.startswith(b"<"):
        ext = _parse_xml(data)
        ext.repaired_bytes = repaired
        ext.store = store_name(path)
        ext.fill_missing_departments()
        return ext
    raise ValueError(
        "Unrecognized extraction file. Expected a JSON object or an XML document."
    )


def load_items(path: str) -> list[Item]:
    """Load only the items from *path* (kept for callers that need just items)."""
    return load_extraction(path).items


def _clean_id(value) -> str:
    """Normalize an id; "0" and blanks mean "not set" in these files."""
    text = str(value if value is not None else "").strip()
    return "" if text in ("", "0", "None") else text


def _to_float(value) -> float:
    try:
        return round(float(value), 4)
    except (TypeError, ValueError):
        return 0.0


def _pick(row: dict, *names, default=None):
    """First present key of *names* in *row*, case-insensitive."""
    lower = {str(k).lower(): v for k, v in row.items()}
    for name in names:
        if name.lower() in lower and lower[name.lower()] is not None:
            return lower[name.lower()]
    return default


def _rows(container) -> list:
    """Rows of a JSON table that is either a bare list or {"data": [...]}."""
    if isinstance(container, dict):
        container = _pick(container, "data", "rows", "items", default=container)
    return container if isinstance(container, list) else []


def _find_table(data: dict, *names) -> list:
    """Find a top-level table by any of *names* (case-insensitive)."""
    lower = {str(k).lower(): v for k, v in data.items()}
    for name in names:
        if name.lower() in lower:
            rows = _rows(lower[name.lower()])
            if rows:
                return rows
    return []


def _parse_json(raw: bytes) -> Extraction:
    data = json.loads(raw.decode("utf-8"))

    # Tolerate a couple of shapes: {"Items": {"data": [...]}} or a bare list.
    if isinstance(data, dict):
        rows = _find_table(data, "Items")
        if not rows and "data" in data:
            rows = _rows(data)
    else:
        rows = data
    if not isinstance(rows, list):
        raise ValueError("JSON file did not contain an item list.")

    ext = Extraction()
    for row in rows:
        if not isinstance(row, dict):
            continue
        scan_codes = [str(c).strip() for c in row.get("ScanCodes", []) or [] if str(c).strip()]
        ext.items.append(
            Item(
                item_id=str(row.get("ItemId", "") or "").strip(),
                description=str(row.get("Description", "") or "").strip(),
                price=_to_float(row.get("UnitPrice")),
                scan_codes=scan_codes,
                department=_clean_id(row.get("DepartmentId")),
                active=bool(row.get("Active", True)),
                code_format="",
                tax_id=_clean_id(_pick(row, "TaxGroupId", "TaxStrategyId", "TaxId")),
            )
        )

    if isinstance(data, dict):
        _parse_json_departments(data, ext)
        _parse_json_taxes(data, ext)
    ext.fill_missing_departments()
    return ext


def _parse_json_departments(data: dict, ext: Extraction) -> None:
    for row in _find_table(data, "Departments", "Department", "MerchandiseCodes"):
        if not isinstance(row, dict):
            continue
        code = _clean_id(_pick(row, "DepartmentId", "MerchandiseCode", "Id", "Code"))
        if not code:
            continue
        ext.departments[code] = Department(
            code=code,
            name=str(_pick(row, "Description", "Name", "DepartmentName", default="")).strip(),
            tax_id=_clean_id(_pick(row, "TaxGroupId", "TaxStrategyId", "TaxId")),
            active=bool(_pick(row, "Active", default=True)),
        )


def _rate_fraction(value) -> float:
    """A tax rate as a fraction. Values above 1 are taken as percentages."""
    rate = _to_float(value)
    return round(rate / 100, 6) if rate > 1 else rate


def _parse_json_taxes(data: dict, ext: Extraction) -> None:
    for row in _find_table(data, "TaxGroups", "Taxes", "TaxStrategies", "Tax"):
        if not isinstance(row, dict):
            continue
        tax_id = _clean_id(_pick(row, "TaxGroupId", "TaxStrategyId", "Id"))
        if not tax_id:
            continue
        levels: list[TaxLevel] = []
        for lv in _pick(row, "Taxes", "TaxLevels", "Levels", "Rates", default=[]) or []:
            if isinstance(lv, dict):
                levels.append(TaxLevel(
                    level_id=_clean_id(_pick(lv, "TaxId", "TaxLevelId", "Id")) or tax_id,
                    description=str(_pick(lv, "Description", "Name", default="")).strip(),
                    rate=_rate_fraction(_pick(lv, "Rate", "TaxRate", "Percent")),
                    minimum_taxable=_to_float(_pick(lv, "MinimumTaxableAmount", default=0)),
                ))
        if not levels and _pick(row, "Rate", "TaxRate", "Percent") is not None:
            levels.append(TaxLevel(
                level_id=tax_id,
                description=str(_pick(row, "Description", "Name", default="")).strip(),
                rate=_rate_fraction(_pick(row, "Rate", "TaxRate", "Percent")),
            ))
        ext.taxes[tax_id] = TaxStrategy(
            tax_id=tax_id,
            description=str(_pick(row, "Description", "Name", default="")).strip(),
            levels=levels,
        )


# XML tag helper: strip any namespace prefix (these files are un-namespaced,
# but this keeps us safe if that ever changes).
def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _parse_xml(raw: bytes) -> Extraction:
    """Stream the document so the 29 MB full export stays cheap.

    Items come from ``<ITTDetail>``, departments from ``<MCTDetail>`` and tax
    strategies from ``<TaxMaintenanceDetail>``.  An items-only export simply
    has no department or tax sections.
    """
    ext = Extraction()
    depth = 0
    for event, elem in ET.iterparse(io.BytesIO(raw), events=("start", "end")):
        if event == "start":
            depth += 1
            continue
        depth -= 1
        tag = _local(elem.tag)
        if tag == "ITTDetail":
            item = _xml_item(elem)
            if item is not None:
                ext.items.append(item)
            elem.clear()  # free memory as we stream
        elif tag == "MCTDetail":
            dept = _xml_department(elem)
            if dept is not None:
                ext.departments[dept.code] = dept
            elem.clear()
        elif tag == "TaxMaintenanceDetail":
            tax = _xml_tax(elem)
            if tax is not None:
                ext.taxes[tax.tax_id] = tax
            elem.clear()
        elif depth == 1:
            elem.clear()  # a finished top-level section we don't use
    return ext


def _text(elem, tag: str) -> str:
    for child in elem:
        if _local(child.tag) == tag:
            return (child.text or "").strip()
    return ""


def _xml_item(elem) -> Item | None:
    pos_code = ""
    code_format = ""
    description = ""
    item_id = ""
    price = 0.0
    active = True
    department = ""
    tax_id = ""

    for child in elem.iter():
        tag = _local(child.tag)
        if tag == "POSCode":
            pos_code = (child.text or "").strip()
        elif tag == "POSCodeFormat":
            code_format = child.get("format", "")
        elif tag == "Description" and not description:
            description = (child.text or "").strip()
        elif tag == "ItemID":
            item_id = (child.text or "").strip()
        elif tag == "RegularSellPrice":
            price = _to_float(child.text)
        elif tag == "ActiveFlag":
            active = child.get("value", "yes").lower() != "no"
        elif tag == "MerchandiseCode":
            department = _clean_id(child.text)
        elif tag == "TaxStrategyID":
            tax_id = _clean_id(child.text)

    if not item_id:
        item_id = pos_code
    # A "plu" POSCode is a manual key, not a scannable barcode.
    scan_codes = []
    if pos_code and code_format and code_format != "plu":
        scan_codes.append(pos_code)

    if not (item_id or description):
        return None
    return Item(
        item_id=item_id,
        description=description,
        price=price,
        scan_codes=scan_codes,
        department=department,
        active=active,
        code_format=code_format,
        tax_id=tax_id,
    )


def _xml_department(elem) -> Department | None:
    code = _clean_id(_text(elem, "MerchandiseCode"))
    if not code:
        return None
    active = True
    for child in elem:
        if _local(child.tag) == "ActiveFlag":
            active = child.get("value", "yes").lower() != "no"
    return Department(
        code=code,
        name=_text(elem, "MerchandiseCodeDescription"),
        tax_id=_clean_id(_text(elem, "TaxStrategyID")),
        active=active,
    )


def _xml_tax(elem) -> TaxStrategy | None:
    tax_id = _clean_id(_text(elem, "TaxStrategyID"))
    if not tax_id:
        return None
    levels: list[TaxLevel] = []
    for lv in elem:
        if _local(lv.tag) != "TaxLevelDetail":
            continue
        rate = _to_float(_text(lv, "TaxRate"))
        rate_type = _text(lv, "TaxRateType") or "0"
        if rate_type != "0" and rate == 0:
            continue  # a "No Tax" placeholder level
        levels.append(TaxLevel(
            level_id=_clean_id(_text(lv, "TaxLevelID")) or tax_id,
            description=_text(lv, "TaxReceiptDescription") or _text(lv, "TaxDescription"),
            rate=rate,
            minimum_taxable=_to_float(_text(lv, "MinimumTaxableAmount")),
        ))
    return TaxStrategy(
        tax_id=tax_id,
        description=_text(elem, "TaxDescription") or _text(elem, "TaxReceiptDescription"),
        levels=levels,
    )


def store_name(path: str) -> str:
    """Best-effort store name from an XML header; "" for JSON / on any error."""
    try:
        with open(path, "r", encoding="utf-8-sig", errors="replace") as fh:
            head = fh.read(2048)
        start = head.find("<Name>")
        if start != -1:
            end = head.find("</Name>", start)
            if end != -1:
                return head[start + 6 : end].replace("&apos;", "'").strip()
    except OSError:
        pass
    return ""


# ---------------------------------------------------------------------------
# Search index
# ---------------------------------------------------------------------------

def _norm_code(code: str) -> str:
    """Normalize a barcode for tolerant matching: strip spaces & leading zeros."""
    code = code.strip().lstrip("0")
    return code or "0"


class ItemIndex:
    """Fast exact-code lookup + substring search over descriptions/codes/ids."""

    def __init__(self, items: Iterable[Item]):
        self.items: list[Item] = list(items)
        self._by_code: dict[str, Item] = {}
        # (description_lower, item, blob_lower) rows for substring search.
        self._rows: list[tuple[str, Item, str]] = []

        for it in self.items:
            for code in it.all_codes:
                # index both the raw code and its zero-stripped form
                self._by_code.setdefault(code, it)
                self._by_code.setdefault(_norm_code(code), it)
            blob = " ".join([it.description, it.item_id, *it.scan_codes]).lower()
            self._rows.append((it.description.lower(), it, blob))

    def __len__(self) -> int:
        return len(self.items)

    def lookup_code(self, code: str) -> Item | None:
        """Exact scan lookup (what a USB scanner produces). Zero-tolerant."""
        code = code.strip()
        if not code:
            return None
        return self._by_code.get(code) or self._by_code.get(_norm_code(code))

    def search(self, query: str, limit: int = 300, department: str = "") -> list[Item]:
        """Ranked substring search over description, item id and scan codes.

        With *department* set, only that department's items are returned, and
        an empty query lists the department.
        """
        query = query.strip().lower()
        if department:
            rows = [r for r in self._rows if r[1].department == department]
            if not query:
                return [r[1] for r in rows[:limit]]
        else:
            rows = self._rows
            if not query:
                return []

        exact = self.lookup_code(query)
        if exact is not None and department and exact.department != department:
            exact = None
        starts: list[Item] = []
        contains: list[Item] = []
        seen: set[int] = set()

        if exact is not None:
            seen.add(id(exact))

        for desc_lower, item, blob in rows:
            if id(item) in seen:
                continue
            if query in blob:
                if desc_lower.startswith(query):
                    starts.append(item)
                else:
                    contains.append(item)
                seen.add(id(item))
                if len(starts) + len(contains) >= limit:
                    break

        result: list[Item] = []
        if exact is not None:
            result.append(exact)
        result.extend(starts)
        result.extend(contains)
        return result[:limit]

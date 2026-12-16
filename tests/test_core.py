"""Parser and register tests on small, made-up extractions (no store data).

    python -m unittest discover -s tests
"""

import json
import os
import sys
import tempfile
import unittest
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import item_index as ix  # noqa: E402
import register as reg  # noqa: E402

FULL_XML = """<?xml version="1.0" encoding="UTF-8" ?>
<PassportDataMaintenance>
 <Header><Store><Name>Test Store</Name></Store></Header>
 <TaxMaintenance>
  <TaxMaintenanceDetail><TaxStrategyID>1</TaxStrategyID><TaxDescription>Low</TaxDescription>
   <TaxLevelDetail><TaxLevelID>1</TaxLevelID><TaxReceiptDescription>T1</TaxReceiptDescription>
    <TaxRateType>0</TaxRateType><MinimumTaxableAmount>0</MinimumTaxableAmount><TaxRate>0.05</TaxRate></TaxLevelDetail>
  </TaxMaintenanceDetail>
  <TaxMaintenanceDetail><TaxStrategyID>2</TaxStrategyID><TaxDescription>Low+High</TaxDescription>
   <TaxLevelDetail><TaxLevelID>1</TaxLevelID><TaxReceiptDescription>T1</TaxReceiptDescription>
    <TaxRateType>0</TaxRateType><TaxRate>0.05</TaxRate></TaxLevelDetail>
   <TaxLevelDetail><TaxLevelID>2</TaxLevelID><TaxReceiptDescription>T2</TaxReceiptDescription>
    <TaxRateType>0</TaxRateType><TaxRate>0.02</TaxRate></TaxLevelDetail>
  </TaxMaintenanceDetail>
  <TaxMaintenanceDetail><TaxStrategyID>99</TaxStrategyID><TaxDescription>No Tax</TaxDescription>
   <TaxLevelDetail><TaxLevelID>99</TaxLevelID><TaxRateType>12592</TaxRateType><TaxRate>0</TaxRate></TaxLevelDetail>
  </TaxMaintenanceDetail>
 </TaxMaintenance>
 <MerchandiseCodeMaintenance>
  <MCTDetail><MerchandiseCode>10</MerchandiseCode><ActiveFlag value="yes" />
   <MerchandiseCodeDescription>WIDGETS</MerchandiseCodeDescription><TaxStrategyID>2</TaxStrategyID></MCTDetail>
  <MCTDetail><MerchandiseCode>20</MerchandiseCode><ActiveFlag value="yes" />
   <MerchandiseCodeDescription>FREE</MerchandiseCodeDescription><TaxStrategyID>99</TaxStrategyID></MCTDetail>
 </MerchandiseCodeMaintenance>
 <ItemMaintenance>
  <ITTDetail><ItemCode><POSCodeFormat format="upcA" /><POSCode>000111222333</POSCode></ItemCode>
   <ITTData><ActiveFlag value="yes" /><MerchandiseCode>10</MerchandiseCode>
    <RegularSellPrice>1.00</RegularSellPrice><Description>Test Widget</Description>
    <ItemID>000111222333</ItemID><TaxStrategyID>1</TaxStrategyID></ITTData></ITTDetail>
  <ITTDetail><ItemCode><POSCodeFormat format="plu" /><POSCode>42</POSCode></ItemCode>
   <ITTData><ActiveFlag value="yes" /><MerchandiseCode>10</MerchandiseCode>
    <RegularSellPrice>3.10</RegularSellPrice><Description>Dept Taxed Gadget</Description>
    <ItemID>42</ItemID><TaxStrategyID>0</TaxStrategyID></ITTData></ITTDetail>
  <ITTDetail><ItemCode><POSCodeFormat format="ean13" /><POSCode>4000000000001</POSCode></ItemCode>
   <ITTData><ActiveFlag value="no" /><MerchandiseCode>77</MerchandiseCode>
    <RegularSellPrice>2.00</RegularSellPrice><Description>Orphan</Description>
    <ItemID>4000000000001</ItemID><TaxStrategyID>99</TaxStrategyID></ITTData></ITTDetail>
 </ItemMaintenance>
</PassportDataMaintenance>
"""


class ExtractionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def _write(self, name, text):
        path = os.path.join(self.tmp.name, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def test_full_xml(self):
        ext = ix.load_extraction(self._write("full.xml", FULL_XML))
        self.assertEqual(ext.store, "Test Store")
        self.assertTrue(ext.is_full)
        self.assertEqual(len(ext.items), 3)
        self.assertEqual(ext.defined_department_count, 2)
        self.assertFalse(ext.departments["77"].in_file)  # placeholder
        self.assertEqual(ext.taxes["2"].rate, 0.07)
        self.assertEqual(ext.taxes["99"].levels, [])
        widget, gadget, orphan = ext.items
        self.assertEqual(ext.tax_for(widget).tax_id, "1")  # item's own tax wins
        self.assertEqual(ext.tax_for(gadget).tax_id, "2")  # falls back to dept
        self.assertEqual(gadget.scan_codes, [])  # plu is not a barcode
        self.assertFalse(orphan.active)

        index = ix.ItemIndex(ext.items)
        self.assertIs(index.lookup_code("111222333"), widget)
        self.assertEqual(index.search("", department="10"), [widget, gadget])
        self.assertEqual(index.search("orphan", department="10"), [])

    def test_windows_1252_byte_in_utf8_file(self):
        # Passport declares UTF-8 but can write a raw cp1252 byte (0xE9 = e-acute).
        raw = FULL_XML.encode("utf-8").replace(b"Test Widget", b"Caf\xe9 Widget")
        path = os.path.join(self.tmp.name, "bad.xml")
        with open(path, "wb") as fh:
            fh.write(raw)
        ext = ix.load_extraction(path)
        self.assertEqual(ext.repaired_bytes, 1)
        self.assertEqual(ext.items[0].description, "Caf\u00e9 Widget")
        self.assertEqual(len(ext.taxes), 3)

    def test_items_only_json(self):
        rows = {"Items": {"count": 2, "data": [
            {"ItemId": "A1", "Description": "Alpha", "UnitPrice": 2.5,
             "ScanCodes": ["123"], "DepartmentId": 3, "TaxGroupId": 7, "Active": True},
            {"ItemId": "B2", "Description": "Beta", "UnitPrice": 1.0,
             "ScanCodes": [], "DepartmentId": 3, "TaxGroupId": 7, "Active": True},
        ]}}
        ext = ix.load_extraction(self._write("items.json", json.dumps(rows)))
        self.assertFalse(ext.is_full)
        self.assertEqual(ext.departments["3"].tax_id, "7")
        self.assertEqual(ext.tax_ids_in_use(), ["7"])
        self.assertIsNone(ext.tax_for(ext.items[0]))

    def test_register_totals(self):
        ext = ix.load_extraction(self._write("full.xml", FULL_XML))
        widget, gadget, _ = ext.items
        sale = reg.Sale()
        sale.add_item(widget, ext.tax_for(widget))
        sale.add_item(widget, ext.tax_for(widget))  # merges into qty 2
        sale.add_item(gadget, ext.tax_for(gadget))
        sale.add_department(ext.departments["20"], 5, ext.taxes["99"])
        self.assertEqual(len(sale), 3)
        self.assertEqual(sale.lines[0].qty, 2)

        t = sale.totals()
        self.assertEqual(t.subtotal, Decimal("10.10"))
        # T1 5% on 2.00 + 3.10 = 5.10 -> 0.255 -> 0.26 (half-up, once per tax)
        # T2 2% on 3.10 -> 0.062 -> 0.06; the no-tax department adds nothing
        self.assertEqual([(x.label, x.amount) for x in t.taxes],
                         [("T1 5%", Decimal("0.26")), ("T2 2%", Decimal("0.06"))])
        self.assertEqual(t.total, Decimal("10.42"))
        self.assertEqual(sale.totals(charge_tax=False).total, Decimal("10.10"))

        sale.set_qty(0, 0)  # qty 0 voids the line
        self.assertEqual(len(sale), 2)
        sale.clear()
        self.assertEqual(sale.totals().total, Decimal("0.00"))


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

from pathlib import Path

from openpyxl import Workbook


def create_messy_seed_workbook(output_path: Path) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook()

    # ------------------------------------------------------------------
    # Sheet 1: Sales_Q1 (Banners, merged cells, PII, mixed formats, dupes, footers)
    # ------------------------------------------------------------------
    ws1 = wb.active
    ws1.title = "Sales_Q1"
    ws1["A1"] = "ACME GLOBAL ERP - Q1 SALES EXPORT"
    ws1.merge_cells("A1:K1")
    ws1["A2"] = "CONFIDENTIAL - INTERNAL FINANCE USE ONLY"
    ws1.merge_cells("A2:K2")
    ws1.append([])  # blank row 3

    # True header on row 4 (with messy spacing, symbols, and an empty spacer column)
    ws1.append([
        "Order ID",
        " Order Date ",
        "Customer ID",
        "Customer Name",
        "Customer Email",
        "Phone #",
        "Region",
        "Product SKU",
        "Gross Sales ($)",
        "Discount %",
        "Is Paid?",
        None,
        "Notes",
    ])

    q1_rows = [
        ["ORD-1001", "2026-01-05", "C001", "Alice Smith", "alice.smith@acme.com", "555-234-5678", "North America", "SKU-10", "$1,250.50", "10%", "Yes", None, None],
        ["ORD-1002", "01/12/2026", "C002", "Bob Jones", "bob.jones@globex.io", "(555) 876-5432", "Europe", "SKU-20", "€890.00", "0%", "Y", None, None],
        ["ORD-1003", "18-Jan-2026", "C001", "Alice Smith", "alice.smith@acme.com", "555-234-5678", "North America", "SKU-30", "(145.00)", "5%", "No", None, "Refund"],
        # Exact duplicate of ORD-1003
        ["ORD-1003", "18-Jan-2026", "C001", "Alice Smith", "alice.smith@acme.com", "555-234-5678", "North America", "SKU-30", "(145.00)", "5%", "No", None, "Refund"],
        # Excel serial date (46068 = 2026-02-15) & N/A tokens
        ["ORD-1004", 46068, "C003", "Carol Danvers", "carol@stark.com", "555-111-2222", "APAC", "SKU-10", "$2,400", "N/A", "true", None, None],
        ["ORD-1005", "2026-02-28", "C004", "David Kim", "david.k@initech.com", "555-333-4444", "APAC", "SKU-20", "$675.25", "15.5%", "Yes", None, None],
        ["ORD-1006", "03/14/2026", "C002", "Bob Jones", "bob.jones@globex.io", "(555) 876-5432", "Europe", "SKU-10", "$1,980.00", "-", "N", None, None],
        # Outlier unparseable date & currency
        ["ORD-1007", "2026-03-25", "C005", "Eva Chen", "eva@wayne.org", "555-999-0000", "North America", "SKU-30", "$3,120.75", "12%", "Yes", None, None],
    ]
    for r in q1_rows:
        ws1.append(r)

    # Trailing summary footer rows
    ws1.append(["Subtotal", None, None, None, None, None, None, None, "$10,171.50", None, None, None, None])
    ws1.append(["Grand Total", None, None, None, None, None, None, None, "$10,171.50", None, None, None, None])

    # ------------------------------------------------------------------
    # Sheet 2: Sales_Q2 (Same grain for vertical union + 1 null PK row for quarantine)
    # ------------------------------------------------------------------
    ws2 = wb.create_sheet("Sales_Q2")
    ws2["A1"] = "Q2 SALES - PRELIMINARY"
    ws2.merge_cells("A1:F1")
    ws2.append([
        "Order ID",
        "Order Date",
        "Customer ID",
        "Customer Name",
        "Customer Email",
        "Phone #",
        "Region",
        "Product SKU",
        "Gross Sales ($)",
        "Discount %",
        "Is Paid?",
    ])
    q2_rows = [
        ["ORD-2001", "2026-04-03", "C001", "Alice Smith", "alice.smith@acme.com", "555-234-5678", "North America", "SKU-20", "$1,540.00", "5%", "Yes"],
        ["ORD-2002", "2026-04-19", "C003", "Carol Danvers", "carol@stark.com", "555-111-2222", "APAC", "SKU-30", "$2,890.50", "10%", "Yes"],
        ["ORD-2003", "05/08/2026", "C006", "Frank Castle", "frank@punish.net", "555-444-5555", "Europe", "SKU-10", "$420.00", "0%", "No"],
        # Missing Order ID (tests quarantine when Order ID is PK)
        [None, "2026-05-15", "C004", "David Kim", "david.k@initech.com", "555-333-4444", "APAC", "SKU-10", "$99.00", "0%", "Yes"],
    ]
    for r in q2_rows:
        ws2.append(r)
    ws2.append(["Total", None, None, None, None, None, None, None, "$4,949.50", None, None])

    # ------------------------------------------------------------------
    # Sheet 3: Products_Master (Dimension table)
    # ------------------------------------------------------------------
    ws3 = wb.create_sheet("Products_Master")
    ws3["A1"] = "PRODUCT CATALOG"
    ws3.merge_cells("A1:E1")
    ws3.append(["Product SKU", "Product Name", "Category", "Unit Cost ($)", "Active"])
    ws3.append(["SKU-10", "Enterprise Analytics Suite", "Software", "$450.00", "Yes"])
    ws3.append(["SKU-20", "Cloud Data Connector", "Software", "$220.00", "Yes"])
    ws3.append(["SKU-30", "On-Premises Gateway", "Hardware", "$610.00", "No"])

    # ------------------------------------------------------------------
    # Sheet 4: README_Notes (Should be ignored by classifier)
    # ------------------------------------------------------------------
    ws4 = wb.create_sheet("README_Notes")
    ws4.append(["Report Instructions", "Owner"])
    ws4.append(["Exported from ERP on 1st of month. Do not edit manually.", "Finance Ops"])

    wb.save(output_path)
    wb.close()
    return output_path


if __name__ == "__main__":
    dest = Path(__file__).resolve().parent.parent / "data" / "messy_erp_seed.xlsx"
    create_messy_seed_workbook(dest)
    print(f"Created messy seed workbook at: {dest}")

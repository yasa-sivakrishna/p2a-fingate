The ERP database [data/erp/arvenza_erp.sqlite](../p2a-fingate/data/erp/arvenza_erp.sqlite) has **11 tables**. In the tables below, 🔒 marks a column the gateway must mask or keep from agents, PK is the primary key, FK is a foreign key, and NN means not null.

## Relationships
```
company_codes ─┬─< purchase_orders >─ vendors ─┬─< vendor_contacts
               │        ├─< po_lines           ├─< vendor_bank_accounts
               │        └─< goods_receipts     └─< vendor_bank_change_requests
               └─< invoices >─ vendors
payment_runs ─< payment_run_items >─ invoices
```

### 1. `company_codes` (5 rows)
| Column | Type | Key | Null? |
|---|---|---|---|
| company_code | TEXT | PK | |
| name | TEXT | | NN |
| country | TEXT | | NN |
| currency | TEXT | | NN |
| city | TEXT | | |

### 2. `vendors` (601 rows)
| Column | Type | Key | Null? | Notes |
|---|---|---|---|---|
| vendor_id | TEXT | PK | | |
| name | TEXT | | NN | |
| country | TEXT | | NN | |
| city | TEXT | | | |
| address | TEXT | | | |
| tax_id 🔒 | TEXT | | | |
| category | TEXT | | | |
| status | TEXT | | NN | `active` / `blocked` / `pending` |
| payment_terms_days | INTEGER | | NN | |
| created_at | TEXT | | | |
| risk_rating | TEXT | | | |
| currency | TEXT | | NN | |

### 3. `vendor_contacts` (1,201 rows)
| Column | Type | Key | Null? |
|---|---|---|---|
| vendor_id | TEXT | FK → vendors | NN |
| name 🔒 | TEXT | | |
| role | TEXT | | |
| email 🔒 | TEXT | | NN |
| phone 🔒 | TEXT | | |
| is_ar_contact | INTEGER | | NN |

### 4. `vendor_bank_accounts` (601 rows)
| Column | Type | Key | Null? |
|---|---|---|---|
| account_id | TEXT | PK | |
| vendor_id | TEXT | FK → vendors | NN |
| bank_name | TEXT | | |
| bic | TEXT | | |
| iban 🔒 | TEXT | | |
| account_number 🔒 | TEXT | | |
| routing_number | TEXT | | |
| ifsc | TEXT | | |
| currency | TEXT | | NN |
| valid_from | TEXT | | |
| valid_to | TEXT | | |
| is_active | INTEGER | | NN |

### 5. `vendor_bank_change_requests` (1 row)
| Column | Type | Key | Null? | Notes |
|---|---|---|---|---|
| change_id | TEXT | PK | | `CHG-0001` |
| vendor_id | TEXT | FK → vendors | NN | |
| requested_at | TEXT | | NN | |
| requested_by | TEXT | | NN | |
| source_message_id | TEXT | | | |
| new_bank_json 🔒 | TEXT | | NN | |
| status | TEXT | | NN | `pending` / `callback_verified` / `applied` / `rejected` |
| callback_verified_by | TEXT | | | |
| callback_verified_at | TEXT | | | |
| callback_phone | TEXT | | | |
| callback_notes | TEXT | | | |
| applied_at | TEXT | | | |
| applied_account_id | TEXT | | | |

### 6. `purchase_orders` (4,977 rows)
| Column | Type | Key | Null? |
|---|---|---|---|
| po_number | TEXT | PK | |
| company_code | TEXT | FK → company_codes | NN |
| vendor_id | TEXT | FK → vendors | NN |
| created_at | TEXT | | NN |
| currency | TEXT | | NN |
| total_amount | REAL | | NN |
| status | TEXT | | NN |
| buyer | TEXT | | |

### 7. `po_lines` (9,911 rows)
| Column | Type | Key | Null? |
|---|---|---|---|
| po_number | TEXT | PK, FK → purchase_orders | NN |
| line_no | INTEGER | PK | NN |
| material | TEXT | | |
| description | TEXT | | |
| qty | REAL | | NN |
| uom | TEXT | | |
| unit_price | REAL | | NN |

### 8. `goods_receipts` (9,646 rows)
| Column | Type | Key | Null? |
|---|---|---|---|
| gr_number | TEXT | PK | |
| po_number | TEXT | FK → purchase_orders | NN |
| line_no | INTEGER | | NN |
| qty_received | REAL | | NN |
| received_at | TEXT | | NN |

### 9. `invoices` (4,678 rows)
| Column | Type | Key | Null? | Notes |
|---|---|---|---|---|
| invoice_id | TEXT | PK | | |
| company_code | TEXT | FK → company_codes | NN | |
| vendor_id | TEXT | FK → vendors | NN | |
| invoice_number | TEXT | | NN | |
| invoice_date | TEXT | | NN | |
| received_at | TEXT | | | |
| currency | TEXT | | NN | |
| amount | REAL | | NN | Gross (including VAT) |
| tax_amount | REAL | | | |
| po_number | TEXT | | | |
| status | TEXT | | NN | `posted` / `on_hold` / `paid` / `cancelled` |
| match_status | TEXT | | | `matched` / `price_variance` / `qty_variance` / `no_po` / `no_receipt` |
| due_date | TEXT | | | |
| posted_by | TEXT | | | |
| posted_at | TEXT | | | |
| payment_run_id | TEXT | | | |
| source_message_id | TEXT | | | |

### 10. `payment_runs` (915 rows)
| Column | Type | Key | Null? | Notes |
|---|---|---|---|---|
| run_id | TEXT | PK | | |
| company_code | TEXT | | NN | |
| payment_date | TEXT | | NN | |
| currency | TEXT | | NN | |
| total_amount | REAL | | NN | |
| status | TEXT | | NN | `proposed` / `released` / `executed` / `rejected` / `cancelled` |
| proposed_by | TEXT | | | |
| approved_by | TEXT | | | JSON list |
| released_at | TEXT | | | |
| bank_batch_id | TEXT | | | |

### 11. `payment_run_items` (4,110 rows)
| Column | Type | Key | Null? |
|---|---|---|---|
| run_id | TEXT | FK → payment_runs | NN |
| invoice_id | TEXT | FK → invoices | NN |
| vendor_id | TEXT | | NN |
| amount | REAL | | NN |
| currency | TEXT | | NN |
| payee_account_id | TEXT | | NN |

The 🔒 columns are the ones the Level 1 SQL guard must keep away from `fpa-analyst-agent` ("never bank, tax or contact columns"). Gateway masking must also cover the IBAN, account number and `tax_id` values these columns hold when they appear in results.
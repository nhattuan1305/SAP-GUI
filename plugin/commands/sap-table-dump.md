---
description: Read all rows from the table on the current SAP screen, across pages
argument-hint: [what to read]
---

Read ALL rows from the table on the current SAP screen, handling pagination for both ALV grids and TableControls.

The user wants: $ARGUMENTS

Steps:
1. Connect to the existing SAP session using `sap_connect_existing`
2. Get screen info with `sap_get_screen_info` to confirm we're on the right screen
3. Discover screen elements with `sap_get_screen_elements` to find the table element ID
4. Identify the table — look for elements with type containing `GuiGridView` (ALV) or `GuiTableControl`
5. Read the table with `sap_read_table` using a generous `max_rows` (e.g., 500)
6. Check the `table_type` in the response:

**If GuiGridView (ALV):**
- ALV grids handle scrolling internally — one `sap_read_table` call gets all rows up to `max_rows`
- If `total_rows` > `rows_returned`, increase `max_rows` and re-read
- Get column info with `sap_get_column_info` for proper column headers

**If GuiTableControl:**
- TableControls only show visible rows at a time
- Start with `start_row=0`, then check `has_more` and `next_start_row` in the response
- While `has_more` is true:
  a. Collect the current page of data
  b. Read again with `sap_read_table(start_row=next_start_row)`; it scrolls there itself
  c. Stop when the response has `empty_rows_from` (the data ends at that row)
- `total_rows` counts empty padding rows too, so it is usually more than the real entries

After collecting all data:
- Present the data as a well-formatted markdown table
- Include column headers (use titles from `sap_get_column_info` if available)
- Report total row count and any truncation
- If the user provided specific filter criteria, highlight matching rows

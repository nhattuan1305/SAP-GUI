---
name: sap-tables
description: Reads and edits tabular data in SAP GUI through the sap-gui MCP tools - ALV grids (report output), TableControls (SM30/SM34 maintenance views, SPRO customizing tables), classic ABAP lists (WRITE output, SE16 standard list) and F4 hit lists. Use whenever an SAP screen shows rows and columns, the user wants to read, export, page through, filter, select, sort or edit table entries, or mentions ALV, SE16, SM30, table control, grid, hit list or "read all rows".
---

# SAP tables: read, page, select, edit

SAP shows tabular data in three different ways, and each needs different tools.
Work out which one you have before reading anything, because the wrong tool
either fails or reads a fraction of the data. For the general screen loop
(connect, discover, check status bar and popups) see the `sap-gui-basics` skill.

## 1. Identify the table type

1. Discover the screen: `sap_get_screen_elements(type_filter="GuiGridView,GuiTableControl")`.
   Never build a table ID by hand; IDs differ between systems.
2. Decide by what discovery reports:
   - `GuiGridView`: an ALV grid (reports, list displays, monitor results).
   - `GuiTableControl`: a classic table control (SM30, SM34, IMG activities).
     Discovery lists it as ONE element, not one per cell.
   - Nothing found, but the response has `lists`: a classic ABAP list (report
     WRITE output, program SAPMSSY0 screen 120, SE16 standard list). Use
     `sap_read_list`, not `sap_read_table`.
   - An F4 hit list in a popup is also a classic list: `sap_read_list(window_id="wnd[1]")`.
     The `sap-popups-and-save` skill covers the popup side.
3. `sap_read_table` reports `table_type` in every response. It decides which
   type-specific tools fit: ALV-only tools fail on a TableControl and the reverse.

## 2. Read: schema first, then only the columns you need

```
sap_read_table(table_id, columns_only=true)          # names, titles, total_rows, table_type
sap_read_table(table_id, columns="COL_A,COL_B", max_rows=100)
```

Wide tables waste tokens, so fetch only the columns the task needs.
`max_rows` has a server cap; when it lowers your request the response says
`capped_to`. Use `sap_get_column_info` only when you need data types or key
flags; `columns_only=true` is lighter.

For a full paginated export, `sap_get_workflow_guide("table_export", table_id)`
returns the step-by-step guide. Follow it rather than improvising the loop.

## 3. Page through all rows

**ALV grid**: page with `start_row` (0, 100, 200, ...) until you reach
`total_rows`. If the response has `unread_from_row` and a `note`, the grid
would not scroll (read-only scripting), so only the rows on screen were read.
Tell the user the read is incomplete instead of presenting it as the whole table.

**TableControl**: one read returns at most the visible rows.
- Pass the previous response's `next_start_row` as `start_row`, and stop when
  `has_more` is false. `sap_read_table` scrolls by itself; do not page with
  `sap_scroll_table_control` for reading.
- `total_rows` counts empty padding lines (SM30 pads the view), so it is not
  the entry count. When the response has `empty_rows_from`, the data ends there.
- `first_visible_row` is where the page really started; `start_row_note`
  explains a clamped or failed scroll.
- Without `start_row` the read starts where the table is scrolled now, which
  is what you want right after the "Position..." dialog.
- To jump to one entry in SM30-style maintenance, use the screen's
  "Position..." toolbar button (find it with `sap_get_toolbar_buttons`) instead
  of paging through hundreds of rows.
- An empty view has no cells yet, so columns are flagged `name_is_title`. Read
  the schema again once a row exists.

**Classic list**: `sap_read_list` reads one page. When the response has
`scroll`, the next page is `scroll_to=position+page_size`. `truncated` means
more lines than `max_lines`.

## 4. Select rows and drill down

All row indices are zero-based absolute rows, not visible-row offsets.
- One row: `sap_select_table_row`. Several: `sap_select_multiple_rows`.
  All rows of an ALV grid: `sap_select_all_rows` (ALV only; on a TableControl
  use `sap_select_multiple_rows` or the screen's own Select All button).
- On a TableControl, confirm what is selected with `sap_get_table_control_row_info`,
  since selection scrolls to the row on a best-effort basis.
- Drill down: `sap_double_click_cell(table_id, row, column)`, then check the
  returned `screen` to see where you landed. For a classic list line, read with
  `sap_read_list(with_ids=true)`, `sap_set_focus` that line ID, then F2 via `sap_send_key`.
- An ALV cell that is a hotspot or link shows it in `sap_get_cell_info`.

## 5. ALV toolbar and menus

- `sap_get_alv_toolbar(grid_id)` lists the grid's own buttons (sort, filter,
  export, layout). These are not the screen toolbar (`sap_get_toolbar_buttons`).
- `sap_press_alv_toolbar_button` presses one. A Menu / ButtonAndMenu button
  returns `menu_items`; pick one with `sap_select_alv_context_menu_item`, or pass
  `toolbar_button_id` there to open and select in one call (more reliable).
- Sorting by one column: `sap_press_column_header` is enough.
- An ALV toolbar Save button is NOT covered by the Save confirmation gate. Get
  the user's explicit OK before pressing one.

## 6. Edit cells

Edit only when the user asked for a change, and only on a test or trial system.

**ALV grid**: cells have no element IDs, so `sap_modify_cell` is the only way.
Check `changeable` with `sap_get_cell_info` first; afterwards its `state` tells
why a value was rejected.

**TableControl** (SM30 New Entries, customizing tables):
- Get the cell ID templates from `sap_read_table(columns_only=true)`
  (`column_info[*].cell_id`). They carry the right txt/ctxt/cmb prefix per column.
- Fill many cells with `sap_set_batch_fields`, replacing `{row}` with the
  VISIBLE row (0 = top row on screen), not the absolute row. Use
  `validate=true` and check `failed == 0` and `message_type` before filling more.
- Only visible rows can be filled. When they are used up, scroll with
  `sap_scroll_table_control`, then read the schema again: scrolling re-renders
  the table and earlier cell IDs now point at other rows.
- One cell by absolute row: `sap_modify_cell` (it scrolls first and errors if
  the row is still not visible).
- In table maintenance F5 means New Entries, not refresh.

Offer `sap_preview` before saving a larger batch. Saving (F11) always asks the
user first, and SM30 usually follows with a customizing-request popup: see the
`sap-popups-and-save` skill. For the full SM30/SM34 walkthrough call
`sap_get_transaction_guide("SM30", task)`.

## Example: read an SM30 view completely

```
sap_get_screen_elements(type_filter="GuiTableControl")   # -> table_id
sap_read_table(table_id, columns_only=true)              # table_type GuiTableControl
r = sap_read_table(table_id, columns="COL_A,COL_B", start_row=0)
while r.has_more:
    r = sap_read_table(table_id, columns="COL_A,COL_B", start_row=r.next_start_row)
# stop early when a response has empty_rows_from; report the real entry count
```

## Pitfalls

- Using `sap_read_table` on a classic list or F4 hit list (use `sap_read_list`).
- Treating TableControl `total_rows` as the entry count.
- Reusing cell IDs after any scroll.
- Mixing absolute rows (selection, `sap_modify_cell`) with visible rows
  (`cell_id` templates in `sap_set_batch_fields`).
- Calling ALV-only tools (`sap_get_alv_toolbar`, `sap_get_cell_info`,
  `sap_press_column_header`, `sap_select_all_rows`) on a TableControl.

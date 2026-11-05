---
name: sap-spro-trees
description: Navigates SAP GUI tree controls through the sap-gui MCP tools - the SPRO / IMG customizing tree, the SE80 object tree, the dialog-structure tree of a view cluster (SM34, most IMG activities) and the /SCWM/MON warehouse monitor tree. Use whenever a task mentions SPRO, IMG, customizing activities, "find the activity for ...", view clusters, a tree on the left of the screen, or expanding, searching or clicking tree nodes.
---

# SAP GUI trees: SPRO, IMG, SE80, view clusters, /SCWM/MON

This skill covers finding and acting on nodes in tree controls. The general loop (connect, read the screen, check the status bar and popups after every action) is in `sap-gui-basics`. Tables that a tree opens are in `sap-tables`; popups and saving are in `sap-popups-and-save`.

## 1. Find the tree first

Never guess a tree ID: it differs by transaction and SAP GUI release, and a wrong ID just fails. Discover it.

- Inside the screen body: `sap_get_screen_elements(type_filter="GuiTree")`. Splitter layouts such as `/SCWM/MON` may need `max_depth=3` or `4`.
- Beside the screen body: a tree in a docking container (SM34 dialog structure, most IMG activities, the SE80 tree) is NOT under `wnd[0]/usr`. Discovery on the user area reports it under `docking_containers` (typically `wnd[0]/shellcont`). Read that container with `sap_get_screen_elements(container_id="wnd[0]/shellcont")`, or list every top-level area with `container_id="wnd[0]", max_depth=1`.

## 2. Pick the right read tool

| Situation | Tool |
|---|---|
| Small tree (view-cluster structure, short menu), or you need `column_names` | `sap_read_tree` |
| Big tree (SPRO, 1000+ nodes): walk one level at a time | `sap_get_tree_node_children` |
| You know the label, not the key | `sap_search_tree_nodes` |
| You know the position (2nd child, then 1st child...), not the key | `sap_find_tree_node_by_path` |

Why it matters:
- `sap_read_tree` reads every loaded node, so on SPRO it is slow and gets cut off (`truncated=true`). Do not use it there.
- `sap_search_tree_nodes` only sees nodes that are already loaded. Collapsed subtrees are invisible to it. "No match" usually means "not expanded yet", not "does not exist".
- The `path` in search results tells apart nodes with the same label in different branches. Check it before acting on a match.
- `stopped_early=true` means more matches may exist: narrow the search text or raise `max_results`.

## 3. Expanding is a write

`sap_expand_tree_node`, `sap_collapse_tree_node`, `sap_select_tree_node` and `sap_get_tree_node_children(expand=true)` are write tools. So:

- Under `--read-only` (or read-only scripting) they are refused. You can only read and search what is already expanded. Tell the user rather than looking for a workaround.
- With the `all_writes` confirmation point on, each expand asks the user. Keep expands few: search first, expand only the branch you need.

Prefer `sap_get_tree_node_children(node_key, expand=true)` over `sap_expand_tree_node` plus a separate read: one call expands and lists the children.

## 4. Act on a node: which click

The tree type decides the action. Picking the wrong one often "succeeds" but does nothing useful, so verify the result every time (window title, `active_window`, status bar).

- **SPRO / IMG activity:** `sap_click_tree_link(tree_id, node_key, "2")`. Column `"2"` is the execute icon. A double-click on an SPRO node opens the documentation instead of running the activity.
- **View cluster (SM34) dialog structure:** `sap_double_click_tree_item(tree_id, node_key, "Column1")`, taking the column name from `column_names` in `sap_read_tree`. `sap_double_click_tree_node` reports success here but does NOT switch the view: check that the window title changed to the node name.
- **SE80 or a menu tree:** `sap_double_click_tree_node` opens the object.
- **/SCWM/MON:** use the link/action column with `sap_click_tree_link` when the row has one; otherwise `sap_select_tree_node` and then inspect the result area (usually an ALV grid, see `sap-tables`). Do not treat every double-click as safe display navigation.
- **Toolbar or menu that acts on "the selected node":** `sap_select_tree_node` first, then the button.

Not sure which columns are links? `sap_read_tree` on a small tree shows the columns; on SPRO, column `"2"` is the documented execute item.

## 5. Running an SPRO activity

For the full step list call `sap_get_workflow_guide("spro_navigate", "<activity name>")`. The short version:

1. `sap_execute_transaction("SPRO")`, then press the "SAP Reference IMG" button (find it with `sap_get_toolbar_buttons`).
2. Discover the tree ID (section 1).
3. `sap_search_tree_nodes(tree_id, "<activity text>")`.
4. No match: `sap_get_tree_node_children(tree_id, expand=true)` for the top level, expand the likely parent with `node_key=...`, search again. Repeat one level at a time.
5. `sap_click_tree_link(tree_id, node_key, "2")`.
6. Check `active_window`. Most activities first show a popup (`wnd[1]`) asking for an organizational key such as a company code or warehouse number. Read it with `sap_get_popup_window` before filling anything.
7. The activity then usually opens SM30 table maintenance or an SM34 view cluster. Call `sap_get_transaction_guide("SM30", task="...")` before working there.

The screen an activity opens can change customizing. Changing and saving customizing goes through the normal Save confirmation and usually a customizing-request popup (see `sap-popups-and-save`). Do it only when the user asked, and only on a test or trial system.

## 6. View clusters (SM34 and IMG activities that open one)

- Dialog-structure tree: usually `wnd[0]/shellcont/shell`. Confirm it with discovery. The table for the chosen node stays under `wnd[0]/usr`.
- `sap_read_tree` is fine here: the structure is small and gives you `column_names`.
- A child node shows the entries OF the selected parent entry. Select the parent row in the table first (`sap_select_table_row`), then open the child with `sap_double_click_tree_item`.
- "No entries found that match the selection criteria" on a child view means that parent entry has none. It is not an error.
- Details (change mode, New Entries is F5, save): `sap_get_transaction_guide("SM34")`.

## 7. /SCWM/MON

Call `sap_get_transaction_guide("/SCWM/MON", task="...")` first. Key points: start it as `/n/SCWM/MON`; a warehouse/monitor selection step often comes first; the navigation tree is often in `shellcont[0]` of a splitter; read the result area with `columns_only=true` before reading rows.

## Example: open "Define Storage Types" in SPRO on DEV, client 100

```
sap_execute_transaction("SPRO")
sap_get_toolbar_buttons()                      # find "SAP Reference IMG"
sap_press_button("<button_id>")
sap_get_screen_elements(type_filter="GuiTree") # tree_id
sap_search_tree_nodes(tree_id, "Define Storage Types")
#   no match -> expand the path one level at a time, then search again
sap_get_tree_node_children(tree_id, expand=true)
sap_get_tree_node_children(tree_id, node_key="<parent_key>", expand=true)
sap_search_tree_nodes(tree_id, "Define Storage Types")
sap_click_tree_link(tree_id, "<node_key>", "2")
sap_get_popup_window()                         # if active_window is wnd[1]
```

## Common mistakes

- `sap_read_tree` on SPRO: slow and truncated. Search and walk instead.
- Giving up after an empty search: expand the parents first.
- Double-clicking an SPRO node: you get documentation, not the activity.
- `sap_double_click_tree_node` in a view cluster: the view does not switch.
- Looking for the dialog-structure or SE80 tree under `wnd[0]/usr`: it is under `wnd[0]/shellcont`.
- Reusing a node key or tree ID from another system or session: discover them again.

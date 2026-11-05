---
name: sap-gui-basics
description: Core loop for driving SAP GUI for Windows through the sap-gui MCP tools (sap_*). Use it for any SAP GUI task - attaching to a session, starting a transaction (MM03, VA01, SE16, SM30, SPRO...), reading the screen, finding element IDs, filling fields and selection screens, pressing buttons, F-keys, menus and tabs, checking the status bar, and working safely under the transaction policy, read-only mode and confirmation points. Load it before the first sap_* call of a task.
---

# SAP GUI basics: the core loop

Every SAP GUI task follows the same loop: attach, look, act, check. The tools are
thin wrappers over SAP GUI Scripting, so they do exactly what you ask on whatever
screen is showing. Most mistakes come from acting on a screen you have not looked at.

Related skills: `sap-tables` (ALV, TableControl, lists), `sap-popups-and-save`
(popups, Save/F11, status bar errors), `sap-spro-trees` (SPRO/IMG and other trees).

## 1. Attach

- SAP already logged on (the usual case): `sap_connect_existing`. Pass
  `system="DEV"` or `system="DEV/100"` only when the user named the system.
- Several sessions open: `sap_list_connections` first, then attach by
  `connection_index` / `session_index`. If the call says several sessions match,
  ask the user which one instead of picking.
- SAP not open: `sap_connect` with the exact SAP Logon entry name. The password
  only comes from `.env`; without it the logon screen is filled but not submitted.
- Then `sap_get_session_info`. Note `scripting_read_only`: when true the SAP
  server allows read-only scripting, so every write tool will refuse.

## 2. Look before you act

On every new screen:

1. `sap_get_screen_info`: transaction, program, screen number, title, status bar,
   and `active_window`.
2. `sap_get_screen_elements` for IDs. Keep it small with
   `type_filter="GuiTextField,GuiCTextField"` and `changeable_only=true` on busy
   screens; raise `max_depth` (3+) for splitters and nested tab strips.
3. `sap_get_toolbar_buttons` for toolbar button IDs (Execute, Save, application
   functions). Menu IDs come from `sap_get_screen_elements(container_id="wnd[0]/mbar")`.

Never guess an element ID, even one that "always" looks like `wnd[0]/usr/ctxtX`.
IDs differ between systems, releases and customer changes, and a wrong ID either
fails or hits a different element. Discover, then use the ID exactly as returned.

What discovery leaves out, and where to look instead:
- A TableControl is one element: `sap_read_table(columns_only=true)` (see `sap-tables`).
- Classic lists (report output, F4 hit lists) appear under `lists`: `sap_read_list`.
- Docked trees (SM34, SE80) sit under `docking_containers` (`wnd[0]/shellcont`),
  not under `wnd[0]/usr`.
- Web Dynpro or odd screens may return 0 elements: use `sap_screenshot` to see them.

## 3. Act with the right tool

- Start a transaction: `sap_execute_transaction` (namespaced codes such as
  `/n/SCWM/MON` need the `/n`). Check `sap_get_session_info` first if leaving the
  current transaction could lose unsaved data.
- One field or dropdown: `sap_set_field`. Several fields: `sap_set_batch_fields`
  in one call, then check `failed == 0`, because one failed field does not stop the
  others. Long texts: `sap_set_textedit`.
- Checkbox / radio / dropdown: `sap_select_checkbox`, `sap_select_radio_button`,
  `sap_select_combobox_entry` (list options with `sap_get_combobox_entries`).
- Buttons by ID: `sap_press_button`. Keys: `sap_send_key`. Menus: `sap_select_menu`.
  Tabs: `sap_select_tab`, then discover again, since a tab's fields only appear
  after the switch.
- Keys: Enter confirms, F3 back, F8 executes, F12 cancels, F11 saves. F4 is value
  help on the focused field: `sap_set_focus` first, and read
  `sap_get_workflow_guide("search_help", field_id)` before you start.
- Values are not checked until Enter. Use `sap_send_key("Enter")` or
  `sap_set_batch_fields(..., validate=true)` when the screen must validate them.

## 4. Check after every action

Each action tool returns the screen info, so read it every time:
- `active_window` is `wnd[1]` or higher: a popup opened. Read it with
  `sap_get_popup_window` before anything else (see `sap-popups-and-save`).
- `message_type` E (error) or W (warning): stop and read the message. The action
  did not do what you wanted. `message_has_long_text` means more detail exists.
- Same screen, no message, but `cursor` moved to a field: usually a required
  field is empty.
- Check you landed on the screen you expected (title, screen number) before the
  next step.

## 5. Safety gates

These are the user's guardrails. Work within them and never route around them.

- **Transaction policy.** A blocked tcode returns an error and nothing is sent.
  Do not reach the same function through a menu path, the command field or another
  transaction. Tell the user it is blocked; if they want it opened, they can change
  the policy themselves with the `/sap-policy` command.
- **Read-only mode** (`--read-only`, or `scripting_read_only` on the SAP side):
  write tools refuse. Report what you could read; do not look for a write path.
- **Save always asks.** F11, the Save toolbar button and popup answers that may
  save ask the user first. A client that cannot show the dialog cannot save.
- **Confirmation points.** `sap_set_confirmation_points` adds approval for
  `transactions`, `batch_fields`, `field_writes`, `all_writes` or `attach`.
  A "declined" error means the user said no: do not retry, do not get the same
  result another way. Tell the user and wait.
- **Preview first.** Before a batch fill, a save or a gated call, use `sap_preview`
  with `pending_fields` so the user sees the screen and the values about to go in.
- Do writes only on test or trial systems, never on production.

## 6. Finish

`sap_disconnect` when done. It closes only sessions this server opened with
`sap_connect`; an attached session is left open for the user.

## Detailed guides on demand

Do not reinvent these flows; fetch them when the task matches:
- `sap_get_workflow_guide`: `search_help` (F4), `table_export` (paging a table),
  `spro_navigate` (finding an IMG activity).
- `sap_get_transaction_guide`: `SM30` (also SM34 and most SPRO activities) and
  `/SCWM/MON`.

## Example: display a material

1. `sap_connect_existing(system="DEV")`, then `sap_get_session_info`.
2. `sap_execute_transaction("MM03")`; the result shows the initial screen.
3. `sap_get_screen_elements(type_filter="GuiCTextField", changeable_only=true)`
   to find the material number field.
4. `sap_set_field(<discovered id>, "TEST-001")`, then `sap_send_key("Enter")`.
5. If a popup appears (`active_window` is `wnd[1]`, e.g. view selection):
   `sap_get_popup_window`, pick the views, confirm.
6. Check `message_type` and the title, then read the fields the user asked for
   with `sap_read_field`.

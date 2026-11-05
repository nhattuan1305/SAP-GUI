---
name: sap-popups-and-save
description: Handles SAP GUI popups (wnd[1], wnd[2]), Save / F11, confirmation points and status bar messages through the mcp-sap-gui tools. Use whenever a popup or modal dialog appears, before saving anything in SAP (SM30, SPRO/IMG customizing, any transaction), when a "Prompt for Customizing request" or transport request dialog shows up, when the status bar shows an error or warning, or when a call was declined at a confirmation point.
---

# SAP popups, Save and confirmations

Popups and saves are where an SAP session changes data or loses it. Read before you answer, let the user decide anything that saves, and check the result after every step. For the basic loop (connect, discover IDs, act, check) see the `sap-gui-basics` skill.

## Spot the popup

Every action tool (`sap_press_button`, `sap_send_key`, `sap_select_menu`, ...) returns screen info. Check `active_window` every time:

- `wnd[0]`: main screen. Read `message` and `message_type` (S, E, W, I).
- `wnd[1]` or higher: a popup is open. The main screen does not react until it is closed, so deal with it before anything else.
- `popup` in the screen info is a short digest. For the full content and element IDs call `sap_get_popup_window` (read-only).

## Answer it safely

1. Read it: `sap_get_popup_window`, or `sap_handle_popup(action="read")`.
2. Decide from `classification`:
   - `information` with a `safe_auto_action`: `sap_handle_popup(action="auto")` takes that action and nothing else.
   - `error` / `warning`: read `texts` and tell the user. A warning is never auto-continued, because continuing can complete a save.
   - `confirmation`: work out what "Yes" means here. If it saves, deletes or leaves without saving, ask the user first.
   - `input_required`: find the inputs with `sap_get_screen_elements(container_id="wnd[1]/usr", changeable_only=true)`, fill them, then confirm. Check `prefilled_inputs` before confirming: SAP pre-fills values the user may not want.
   - `list`, `date_picker`, `time_picker`: an F4 result. Use `sap_get_workflow_guide("search_help", field_id)`; read lists with `sap_read_list(window_id="wnd[1]")`.
3. Act with `sap_handle_popup`:
   - `confirm` for OK / Yes / Continue, `cancel` for Cancel, `press` with `button_text` for a named button.
   - To back out, use `cancel`, not `press` with "No". On a "Save changes?" popup, No throws the changes away.
   - Use `sap_press_button` on a popup button only when you have its ID from discovery. It gets the same save check.
4. Check the response: `popup_closed`, `screen`, and `popup_after`. One popup often leads to another.

If `question_readable` is false (SAP GUI's Edge browser control), the tool cannot read the question. Any answer but Cancel then asks the user, and `auto` only reads. Use `sap_screenshot` to see it and describe it to the user.

## Saving

Save only when the user asked for the change. Before a larger save, offer `sap_preview` with the pending values so the user sees the screen first. A preview is not an approval.

**Gated (the server asks the user):**
- `sap_send_key("F11")` or `sap_send_key("Save")`.
- `sap_press_button` on the system toolbar Save button (`tbar[0]/btn[11]`).
- `sap_handle_popup` or a popup `sap_press_button` that may save, such as Yes on "Save the changes first?".

An accepted save returns `confirmed_by_user: true`. A declined one returns status `cancelled` or a "declined" error, and nothing was sent.

**Not gated: ask the user in chat yourself first.** The server cannot recognise these as a save, because their IDs depend on the screen and the logon language:
- a Save button on an ALV grid toolbar (`sap_press_alv_toolbar_button`, or an ALV menu item via `sap_select_alv_context_menu_item`),
- a Save button on an application toolbar (`tbar[1]`) or an on-screen pushbutton,
- a Save entry in the menu bar via `sap_select_menu`, such as System -> Save or Table View -> Save in SM30.

Before any of these, tell the user what will be saved and wait for a clear yes. This is the same approval the gate would ask for. Prefer F11 when the screen accepts it, so the server asks for you.

**After the save:** check the status bar. Success is a type S message such as "Data was saved". If a popup follows instead, handle it as above.

## Customizing request popup

Saving customizing (SM30, SM34, most SPRO/IMG activities) is usually followed by "Prompt for Customizing request". SAP pre-fills the user's last request, which may belong to a different project. The response shows it in `popup.prefilled_inputs` with a notice.

- Tell the user which request is pre-filled and ask which one to use. That choice is theirs, never yours.
- If they name another one, set that field first (discover its ID on `wnd[1]/usr`), then confirm.
- Never confirm the pre-filled request without asking.

For the full SM30/SM34 flow, including save and leaving, call `sap_get_transaction_guide("SM30")`.

## Leaving a changed screen

- F3 or Back on a changed screen asks whether to save. Read that popup. Do not auto-confirm it.
- `sap_execute_transaction("/n")` leaves without asking, and unsaved data is lost. Check `sap_get_session_info` before navigating away from work in progress.

## Status bar errors and long text

- After each action read `message_type`. E means the step failed even if the call itself succeeded. W often needs Enter to continue: tell the user what it says first.
- A result with a top-level `error` key means the call failed, even when the client does not flag it as an error.
- `message_has_long_text: true`: press `sap_press_button("wnd[0]/sbar")`. The long text (Diagnosis / Procedure) usually opens as a list popup: read it with `sap_read_list(window_id="wnd[1]")`, then close it with `sap_handle_popup(action="cancel")`.
- `message_as_popup: true`: the message also sits in a popup. Close that popup before the next action.
- A screen that comes back with no message but a `cursor` field usually means a required field is empty.

## Confirmation points

`save` is always on. `sap_set_confirmation_points` can add `transactions`, `batch_fields`, `field_writes`, `all_writes` and `attach`. Add one when the user wants to approve each change. Adding is silent; removing one asks the user.

When a call is declined:
- The user said no. Do not retry it, and do not reach the same result another way (an ungated button, a menu, a different tool). Tell the user and wait.
- If the error says the client answered without showing a dialog, or cannot show MCP confirmation dialogs, no person saw the question. Tell the user to use a client that shows MCP confirmation dialogs. Do not try to switch the point off: that needs the same dialog.
- "What the question showed changed" means the screen moved on before the answer. Read the screen again and repeat only if it is still wanted.

Read-only mode and the transaction policy refuse a call before any question. Report the refusal; do not look for a way around it.

## Example: change an entry in SM30 and save

1. Edit the entries (see `sap_get_transaction_guide("SM30")` and the `sap-tables` skill).
2. `sap_preview(pending_fields={...}, note="About to save 2 entries")`.
3. `sap_send_key("F11")`: the user approves in the dialog.
4. Response shows `active_window: "wnd[1]"`, Prompt for Customizing request, `prefilled_inputs` holding `DEVK900123`.
5. Ask: "SAP pre-filled request DEVK900123. Use it, or another one?" Wait for the answer.
6. `sap_handle_popup(action="confirm")`, then check for "Data was saved" (type S).

Writes belong on a test or trial system only, never production.

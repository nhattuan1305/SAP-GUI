"""
MCP Server for SAP GUI Scripting.

This module implements a Model Context Protocol (MCP) server that exposes
SAP GUI automation capabilities to AI assistants like Claude.

Uses FastMCP from the official MCP Python SDK for decorator-based tool
definitions with automatic JSON schema generation from type hints.

Security Note:
    This server provides powerful automation capabilities. Production deployments
    should implement:
    - Transaction whitelisting
    - Read-only modes
    - Audit logging
    - Rate limiting
    - User confirmation for write operations
"""

import asyncio
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import List, Literal, Optional

from dotenv import load_dotenv
from fastmcp import Context, FastMCP
from fastmcp.apps import UI_EXTENSION_ID
from fastmcp.exceptions import McpError, ToolError
from fastmcp.server.lifespan import lifespan
from fastmcp.tools import ToolResult
from mcp.types import ImageContent, TextContent
from mcp_types import InputRequiredResult

from . import __version__
from .audit import AuditMiddleware
from .confirmation import (
    ATTACH_POINT,
    NO_DIALOGS_NOTE,
    SAVE_POINT,
    SETTABLE_POINTS,
    Ask,
    ConfirmationMiddleware,
    ask_user,
    build_relax_prompt,
    effective_points,
    is_modern,
    log_attach_event,
    log_confirmation_event,
    points_with_provenance,
)
from .controller import (
    _DEAD_SESSION_HRESULTS,
    _HRESULT_DISCONNECTED,
    _HRESULT_SERVER_UNAVAILABLE,
    OBJECT_TREE_DISABLE_ENV,
    OBJECT_TREE_TRACE_ENV,
    object_tree_disabled_sites,
)
from .models import SAPGUINotConnectedError
from .policy import (
    DEFAULT_PRESET,
    POLICY_FILE_ENV,
    PRESETS,
    SESSION_COMMANDS,
    PolicyError,
    TransactionPolicy,
    load_policy,
    normalize_pattern,
    resolve_policy_file,
)
from .preview import (
    SCREENSHOT_INCLUDED,
    SCREENSHOT_OMITTED,
    SCREENSHOT_UNAVAILABLE,
    build_preview_card,
    build_preview_text,
    downscale_png_b64,
    prefab_available,
)
from .prompts import (
    WORKFLOW_TARGET_PARAMETERS,
    WorkflowName,
    normalize_transaction,
    register_prompts,
    render_transaction_guide,
    render_workflow_guide,
)
from .sap_controller import VKey
from .session_manager import SessionManager
from .strict import STRICT_ERRORS_ENV, StrictErrorMiddleware, strict_errors_from_env

logger = logging.getLogger(__name__)


# Kept under this name for callers and tests; the presets live in policy.py.
_DEFAULT_BLOCKED_TRANSACTIONS = list(PRESETS[DEFAULT_PRESET]["block"])

_TRANSACTION_PREFIX_RE = re.compile(r"^(?:/(?:N|O|\*)\s*)+", re.IGNORECASE)
_TRANSACTION_CODE_RE = re.compile(r"^/?[A-Z0-9_]+(?:/[A-Z0-9_]+)*$")
# /i with an optional session number. Live (SAP GUI 8.10): /i3 closed session
# 3 from session 4, and "/i 2" closed the current session (the number after a
# space is ignored). No transaction code has this shape: a namespaced code
# always has a second slash.
_SESSION_CLOSE_RE = re.compile(r"/I(?:\s*\d+)?")
# Command-field prefixes that start a transaction: /n, /o, /* and a bare *.
# A value without one of them is a function code (%PC, &ALL, BACK) or a code.
_OKCODE_START_PREFIX_RE = re.compile(r"^(?:(?:/(?:N|O|\*)|\*)\s*)+", re.IGNORECASE)
_COMMAND_FIELD_EXACT_NAMES = {
    "okcd",
    "okcode",
    "okcodefield",
    "okcodeinput",
    "ok_code",
    "tcode",
    "transaction",
    "transactioncode",
    "transaction_code",
    "command",
    "commandcode",
    "command_code",
}
_COMMAND_FIELD_PREFIXES = ("txt", "ctxt", "pwd", "cmb")


def _normalize_transaction_code(raw: str, *, strict: bool = True) -> str | None:
    """Normalize an SAP transaction code for policy checks.

    Strips command prefixes such as ``/n`` or ``/o``, preserves slash-style
    transactions like ``/SCWM/MON``, uppercases the result, and optionally
    validates the remaining shape.
    """
    if not isinstance(raw, str):
        if strict:
            raise ValueError("Transaction code must be a string")
        return None

    value = raw.strip().upper()
    if not value:
        if strict:
            raise ValueError("Transaction code cannot be empty")
        return None

    while value.startswith("="):
        value = value[1:].lstrip()
    value = _TRANSACTION_PREFIX_RE.sub("", value).strip()
    if not value:
        if strict:
            raise ValueError("Transaction code cannot be empty")
        return None

    if _SESSION_CLOSE_RE.fullmatch(value):
        return "/I"
    if not _TRANSACTION_CODE_RE.fullmatch(value):
        if strict:
            raise ValueError(
                f"Invalid SAP transaction code: {raw!r}. "
                "Expected forms like 'MM03', 'VA03', or '/SCWM/MON'."
            )
        return None
    return value


def _normalize_transaction_list(codes: Optional[List[str]]) -> Optional[List[str]]:
    """Normalize and de-duplicate a list of transaction codes."""
    if codes is None:
        return None

    normalized: list[str] = []
    seen: set[str] = set()
    for code in codes:
        canonical = _normalize_transaction_code(code)
        if canonical not in seen:
            seen.add(canonical)
            normalized.append(canonical)
    return normalized


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# Profile definitions: which tag sets are visible in each profile.
# Declared here because ServerConfig validates against it at import time.
_PROFILES: dict[str, set[str]] = {
    "exploration": {"read"},
    "operator": {"read", "write"},
    "full": {"read", "write", "destructive"},
}


@dataclass
class ServerConfig:
    """Configuration for the MCP SAP GUI server."""

    # Security settings
    read_only: bool = False
    allowed_transactions: Optional[List[str]] = None  # None = all allowed
    blocked_transactions: List[str] = field(
        default_factory=lambda: list(_DEFAULT_BLOCKED_TRANSACTIONS)
    )
    # Allow exceptions: codes/patterns that win over blocked_transactions.
    allowed_exceptions: List[str] = field(default_factory=list)
    # Where the two lists came from (--policy-preset / --policy-file); only
    # used to describe the effective policy in logs and error texts.
    policy_preset: str = DEFAULT_PRESET
    policy_source: str = "preset"
    policy_file_sha256: Optional[str] = None
    # Server-level policy profile (--profile): the tools every chat can list
    # and call. Modelled on --read-only: no runtime mutator exists.
    profile: str = "full"
    # Server-level confirmation points (--confirm). Always active, never
    # removable by sap_set_confirmation_points.
    confirmation_floor: List[str] = field(default_factory=list)
    # --detach-on-exit: server shutdown never closes a session, not even one
    # this server opened with sap_connect.
    detach_on_exit: bool = False
    # --strict-errors / MCP_SAP_GUI_STRICT_ERRORS: return a failed result
    # (strict.result_error) as an MCP error (isError true). Off by default.
    strict_errors: bool = False

    # Behavior settings
    auto_connect_existing: bool = True
    default_language: str = "EN"
    max_table_rows: int = 500

    def __post_init__(self):
        # Entries may be glob patterns ("SU*", "*"), so they go through the
        # pattern normalizer; plain codes still get the /n-stripping one.
        self.blocked_transactions = list(dict.fromkeys(
            normalize_pattern(entry, _normalize_transaction_code)
            for entry in self.blocked_transactions
        ))
        self.allowed_exceptions = list(dict.fromkeys(
            normalize_pattern(entry, _normalize_transaction_code)
            for entry in self.allowed_exceptions
        ))
        self.policy = TransactionPolicy(
            block=self.blocked_transactions,
            allow=self.allowed_exceptions,
            preset=self.policy_preset,
            source=self.policy_source,
            file_sha256=self.policy_file_sha256,
        )
        self.allowed_transactions = _normalize_transaction_list(self.allowed_transactions)
        unknown = sorted(set(self.confirmation_floor) - set(SETTABLE_POINTS))
        if unknown:
            raise ValueError(
                f"Unknown confirmation point(s): {', '.join(unknown)}. "
                f"Valid points: {', '.join(SETTABLE_POINTS)}"
            )
        self.confirmation_floor = sorted(set(self.confirmation_floor))
        # Validated here: an unrecognised profile must not silently degrade
        # into "no restriction at all".
        if self.profile not in _PROFILES:
            raise ValueError(
                f"Unknown policy profile: {self.profile!r}. "
                f"Valid profiles: {', '.join(sorted(_PROFILES))}"
            )


# ---------------------------------------------------------------------------
# Tool annotation presets
# ---------------------------------------------------------------------------

_READ_ONLY = {"readOnlyHint": True, "destructiveHint": False}
_WRITE = {"readOnlyHint": False, "destructiveHint": False}
_DESTRUCTIVE = {"readOnlyHint": False, "destructiveHint": True}

# Tag sets for policy profiles (fastmcp visibility system)
_TAGS_READ = {"read"}
_TAGS_WRITE = {"write"}
_TAGS_DESTRUCTIVE = {"destructive"}


# ---------------------------------------------------------------------------
# Lifespan
# ---------------------------------------------------------------------------

@lifespan
async def _lifespan(server: FastMCP):
    """Create the session manager on startup, clean up on shutdown."""
    global _session_mgr
    _session_mgr = SessionManager()
    try:
        yield {"session_mgr": _session_mgr}
    finally:
        if _session_mgr is not None:
            try:
                _session_mgr.executor.submit(
                    _session_mgr.release_all, not config.detach_on_exit
                ).result(timeout=10)
            except Exception:
                pass
            _session_mgr.shutdown()
            _session_mgr = None


# ---------------------------------------------------------------------------
# MCP Instructions (injected into every client's system prompt)
# ---------------------------------------------------------------------------

_INSTRUCTIONS = """\
SAP GUI automation server. Controls SAP GUI for Windows via COM scripting.

## Rules (read first)

- **Never guess element IDs.** Discover them on every new screen \
(`sap_get_screen_elements`, `sap_get_toolbar_buttons`): IDs differ between \
systems and customizations.
- **Check `screen.active_window` after every action.** `wnd[1]` or higher is a \
popup: read it with `sap_get_popup_window` before you go on.
- **Confirmations.** F11 / Save always asks the user first; \
`sap_set_confirmation_points` can add `transactions`, `batch_fields`, \
`field_writes`, `all_writes` and `attach`. A "declined" error means the user \
said no: do not retry the call or reach its result another way. Tell the user \
and wait for their next instruction. Offer `sap_preview` before significant \
writes (batch fills, Save) so the user sees the screen and the pending values.

## Getting Started

1. SAP already logged on: `sap_connect_existing`; pass `system` (e.g. 'DEV') \
when the user named the system. SAP Business Client sessions work too \
(experimental).
2. SAP not open: `sap_connect` with the SAP Logon entry.
3. `sap_get_session_info` shows the current transaction and screen.

## Screen Discovery

`sap_get_screen_elements` with `type_filter` (e.g. "GuiTextField,GuiCTextField") \
and `changeable_only=true` keeps the output small; `sap_read_field` reads one \
field. A tree docked beside the screen (SM34 view clusters, IMG activities) is \
not under `wnd[0]/usr`: discovery lists it under `docking_containers` \
(e.g. `wnd[0]/shellcont`).

## Popup Handling

Popups often follow button presses, Enter, F8 and double-clicks. \
`sap_get_popup_window` gives the text, the buttons, a classification and a safe \
next step; `sap_handle_popup` acts on it.

## Tables

`sap_read_table` detects the type (`table_type`). Start with \
`columns_only=true`, then fetch only `columns="COL_A,COL_B"`.
- ALV grid (reports): page with `start_row` until `total_rows`; its toolbar is \
`sap_get_alv_toolbar`.
- Table control (SM30, SPRO): one read returns the visible rows; page with \
`start_row=next_start_row` while `has_more` is true. `total_rows` counts empty \
lines; `empty_rows_from` is where the data ends. To jump to an entry use the \
"Position..." toolbar button, not manual scrolling.

## SPRO and Trees

Never `sap_read_tree` SPRO (1000+ nodes). `sap_search_tree_nodes` searches \
expanded nodes only: expand parents with \
`sap_get_tree_node_children(expand=true)`. Run an activity with \
`sap_click_tree_link(tree_id, node_key, "2")`; a double-click opens its \
documentation. In a view cluster (SM34) use `double_click_tree_item` with the \
column name (usually "Column1").

## Keys and Common Mistakes

Enter confirms, F3 goes back, F8 executes, F11 saves, F12 cancels. F4 is value \
help on the focused field (`sap_set_focus` first): the popup's classification \
says what opened (`list`, `date_picker`, `time_picker`, `input_required`), and \
`sap_get_workflow_guide("search_help", field_id)` covers each. Dropdowns (`cmb`) \
have no F4: `sap_set_field` takes the entry's key or text. In table maintenance \
F5 means "New Entries", not refresh: check the toolbar tooltips first.
"""


# ---------------------------------------------------------------------------
# MCP Resource: detailed SAP GUI reference guide
# ---------------------------------------------------------------------------

_SAP_GUI_GUIDE = """\
# SAP GUI Navigation Reference for AI Agents

Detailed reference guide for automating SAP GUI via MCP tools.

## Element Types and ID Patterns

| Type | Description | Typical ID Pattern |
|------|-------------|-------------------|
| GuiTextField | Text input | `wnd[0]/usr/txtFIELD_NAME` |
| GuiCTextField | Text with search help (F4) | `wnd[0]/usr/ctxtFIELD_NAME` |
| GuiPasswordField | Password input | `wnd[0]/usr/pwdFIELD_NAME` |
| GuiButton | Pushbutton | `wnd[0]/tbar[1]/btn[8]` or `wnd[0]/usr/btnBUTTON_NAME` |
| GuiCheckBox | Checkbox | `wnd[0]/usr/chkFIELD_NAME` |
| GuiRadioButton | Radio button | `wnd[0]/usr/radFIELD_NAME` |
| GuiComboBox | Dropdown | `wnd[0]/usr/cmbFIELD_NAME` |
| GuiTab | Tab in strip | `wnd[0]/usr/tabsTABSTRIP/tabpTAB01` |
| GuiMenu | Menu bar item | `wnd[0]/mbar/menu[0]/menu[1]` |
| GuiGridView | ALV Grid | `wnd[0]/usr/cntlGRID/shellcont/shell` |
| GuiTableControl | Classic table | `wnd[0]/usr/tblSAPLBD41TCTRL_V_TBDLS` |
| GuiTree | Tree control | `wnd[0]/usr/cntlTREE/shellcont/shell` |
| GuiStatusbar | Status bar | `wnd[0]/sbar` |
| GuiOkCodeField | Command/OK-code field | `wnd[0]/tbar[0]/okcd` |

## ID Naming Conventions

- `wnd[0]` = main window, `wnd[1]` = first popup, `wnd[2]` = second popup
- `usr` = user area (screen body)
- `tbar[0]` = system toolbar (top), `tbar[1]` = application toolbar
- `mbar` = menu bar
- `btn[N]` = toolbar button by position
- `shell/shellcont/shell` = container for ALV grids and tree controls
- `txt` prefix = GuiTextField, `ctxt` = GuiCTextField, `chk` = GuiCheckBox
- `rad` = GuiRadioButton, `cmb` = GuiComboBox, `pwd` = GuiPasswordField

## Transaction Code Conventions

- Standard: `MM03` (display material), `VA03` (display sales order)
- With /n prefix: `/nMM03` — closes current transaction, opens new one
- With /o prefix: `/oMM03` — opens in new session (new window)
- SCWM transactions need /n: `/n/SCWM/MON`, `/n/SCWM/PRDO`

## Table Type Comparison

### GuiGridView (ALV)
- Used in: Reports, list displays, transaction results
- ID contains: `shellcont/shell`
- All rows accessible directly (internal scrolling)
- Has built-in toolbar: sort, filter, export, layout
- Use `sap_get_alv_toolbar` for toolbar button discovery
- Use `sap_press_alv_toolbar_button` to execute toolbar actions
- Pagination: `start_row` parameter in `sap_read_table`

### GuiTableControl
- Used in: SPRO customizing, SM30 table maintenance, config screens
- ID starts with: `tbl`
- Only visible rows accessible at a time
- Scrolling via `VerticalScrollbar.Position`
- Pagination: `start_row` in `sap_read_table` (handles scrolling internally)
- "Position..." button for jumping to specific entries
- F5 = "New Entries" (NOT refresh!)

## Reading Status Bar Messages

The status bar (`wnd[0]/sbar`) shows messages after actions:
- **S** (Success): Operation completed successfully
- **E** (Error): Operation failed — read the message for details
- **W** (Warning): Warning that may need acknowledgment
- **I** (Info): Informational message

Use `sap_read_field("wnd[0]/sbar")` to read the status bar after actions.

## SPRO Navigation Pattern (Step-by-Step)

SPRO (transaction SPRO) is SAP's customizing tree with 1000+ nodes.

1. Execute transaction: `sap_execute_transaction("SPRO")`
2. Click "SAP Reference IMG" button (check toolbar with `sap_get_toolbar_buttons`)
3. Search for your target: `sap_search_tree_nodes(tree_id, "your search text")`
   - **Limitation**: only searches already-expanded/loaded nodes
   - If no results, expand parent nodes with `sap_get_tree_node_children(expand=true)` first
4. Navigate to the node using `sap_get_tree_node_children` with `expand=true`
5. Execute the activity: `sap_click_tree_link(tree_id, node_key, "2")`
   - Column "2" is the execute/activity icon in SPRO trees
   - Do NOT use `double_click_tree_node` — that opens documentation
6. Handle the resulting screen (often a popup selection screen or table maintenance view)

## Table Maintenance Views (SM30-style)

These appear when you execute SPRO activities or use SM30:

1. Usually shows a selection screen first (popup on wnd[1])
2. After execution, shows a GuiTableControl with configuration entries
3. Toolbar has: "New Entries", "Position...", "Delete", "Save"
4. To find specific entries, use "Position..." button (opens search dialog)
5. To read all entries, use `sap_read_table` with `start_row` pagination: \
pass the previous page's `next_start_row` and stop when `has_more` is false
6. `total_rows` counts empty lines too, so it is not the entry count: the data \
ends at `empty_rows_from` when the response has it

## Classic Lists (WRITE Output)

A report that prints a plain list (program `SAPMSSY0`, screen 120) has no table \
object — every word is a `GuiLabel` named `lbl[col,row]`. Discovery leaves \
these cells out and reports the list under `lists` instead:
- Read it with `sap_read_list`: the visible page as lines of text, plus the list \
colour of a line (`negative` = red / error, `positive`, `total`, `heading`)
- Page through a long list with `scroll_to` (see `scroll` in the response)
- F4 hit lists in a popup are the same kind of list: `window_id="wnd[1]"`
- To act on a line, read with `with_ids=true`, `sap_set_focus` that label, then F2 \
(Enter to apply a line of an F4 hit list)

## Web Dynpro Screens

Some newer SAP screens use Web Dynpro technology:
- `sap_get_screen_elements` may return 0 elements on wnd[0]/usr
- Use `sap_screenshot` as fallback to see what's displayed
- Element IDs follow different patterns (deeper nesting)
- Try increasing `max_depth` in `sap_get_screen_elements`

## Handling Splitter Layouts

Some transactions use split-screen layouts:
- Elements are nested inside `shellcont[0]`, `shellcont[1]`, etc.
- Use `sap_get_screen_elements` with `max_depth=3` or higher
- Example: Warehouse Monitor `/SCWM/MON` uses splitter with tree in `shellcont[0]`

## Docking Containers (View Clusters)

A docking container is attached to the window BESIDE the user area, so its ID \
starts with `wnd[0]/shellcont` instead of `wnd[0]/usr`:
- The dialog-structure tree of a view cluster (SM34, most IMG activities) is \
typically `wnd[0]/shellcont/shell`; the tables it opens stay under `wnd[0]/usr`
- `sap_get_screen_elements` on the user area reports them as `docking_containers`
- `sap_get_screen_elements(container_id="wnd[0]", max_depth=1)` lists every \
top-level area of a window (title, menu bar, toolbars, user area, status bar, \
docking containers)
- Read the structure with `sap_read_tree`; switch to a node's view with \
`sap_double_click_tree_item(tree_id, node_key, "Column1")` (take the column name \
from `column_names`). `sap_double_click_tree_node` reports success there but does \
NOT switch the view — check that the window title changed
- A dependent node (child level) needs its parent entry selected in the table first

## Known Limits of SAP GUI Scripting

- **Drag and drop cannot be scripted.** Screens that only work by dragging \
(e.g. the RF menu manager `/SCWM/RFMENU`) cannot be driven; stop early and tell the user.
- **A running program keeps its loaded version.** After a program was changed and \
activated elsewhere, leave it (`/n`) and start it again before testing.
"""


# ---------------------------------------------------------------------------
# Module-level state
# ---------------------------------------------------------------------------

# Without version=, FastMCP reports its own version in serverInfo.
mcp = FastMCP("mcp-sap-gui", version=__version__, instructions=_INSTRUCTIONS,
              lifespan=_lifespan)
# The lambda resolves _sap_identity (defined below) in the running module at
# call time, like the config lambda next to it.
mcp.add_middleware(AuditMiddleware(identity=lambda ctx: _sap_identity(ctx)))
# Next to audit, outside the confirmation gate: audit sees what it returns,
# and the gate's confirmed_by_user (added only to a result that is not an
# error) is already in the result it flags. The lambda reads the running
# module's config at call time, because main() rebinds it.
mcp.add_middleware(StrictErrorMiddleware(enabled=lambda: config.strict_errors))
# ConfirmationMiddleware is registered further down, after its injected
# helpers are defined. add_middleware is outermost-first, so audit (added
# here) stays outside the confirmation gate and blocked calls keep their
# audit line.
register_prompts(mcp)
_session_mgr: Optional[SessionManager] = None
config = ServerConfig()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# COM errors that are safe to retry: the callee refused the call before
# running it, so re-running the tool body cannot repeat any work. Values are
# pywintypes.com_error.hresult, i.e. signed 32-bit.
_TRANSIENT_COM_HRESULTS = frozenset({
    -2147418111,  # 0x80010001 RPC_E_CALL_REJECTED: "Call was rejected by callee."
    -2147417846,  # 0x8001010A RPC_E_SERVERCALL_RETRYLATER: "The message filter
                  # indicated that the application is busy."
})
# Deliberately not retried:
# - -2147417851, 0x80010105 RPC_E_SERVERFAULT ("The server threw an
#   exception."): SAP GUI raises it for an element reference that went stale
#   after a server round trip (live, 8.10: a field found before Enter, read
#   after it, even on the same screen). That fails the same way every time,
#   and the call may have half-run: a retry would re-run the whole tool body,
#   its presses and keys included, only to fail again.
# - _DEAD_SESSION_HRESULTS (0x80010108 RPC_E_DISCONNECTED, 0x800706BA
#   RPC_S_SERVER_UNAVAILABLE): the session object or the whole SAP GUI
#   process is gone and does not come back. Raised at once as
#   SAPGUINotConnectedError instead.

_COM_MAX_RETRIES = 3
_COM_BASE_DELAY = 0.3  # seconds

_DEAD_SESSION_NAMES = {
    _HRESULT_DISCONNECTED: "RPC_E_DISCONNECTED",
    _HRESULT_SERVER_UNAVAILABLE: "RPC_S_SERVER_UNAVAILABLE",
}


def _com_hresult(exc: BaseException) -> int | None:
    """Return the HRESULT a COM exception carries, or None."""
    hresult = getattr(exc, "hresult", None)
    if isinstance(hresult, int):
        return hresult
    # pywintypes.com_error stores hresult in args[0]
    if exc.args and isinstance(exc.args[0], int):
        return exc.args[0]
    return None


def _is_transient_com_error(exc: Exception) -> bool:
    """Check if a COM exception is a known transient error safe to retry."""
    return _com_hresult(exc) in _TRANSIENT_COM_HRESULTS


def _com_with_retry(fn):
    """Run a COM operation with retry for transient errors.

    Runs synchronously in the COM thread. Retries up to _COM_MAX_RETRIES
    times with exponential backoff for known transient COM errors. A COM
    error saying the SAP GUI session or process is gone is raised at once as
    SAPGUINotConnectedError rather than as the raw COM tuple.
    """
    last_exc = None
    for attempt in range(_COM_MAX_RETRIES + 1):
        try:
            return fn()
        except Exception as e:
            hresult = _com_hresult(e)
            if hresult in _DEAD_SESSION_HRESULTS:
                raise SAPGUINotConnectedError(
                    "SAP GUI is no longer reachable "
                    f"({_DEAD_SESSION_NAMES[hresult]} "
                    f"0x{hresult & 0xFFFFFFFF:08X}): the session window was "
                    "closed or SAP Logon exited. Start SAP Logon if needed, "
                    "then reconnect with sap_connect_existing."
                ) from e
            if attempt < _COM_MAX_RETRIES and hresult in _TRANSIENT_COM_HRESULTS:
                delay = _COM_BASE_DELAY * (2 ** attempt)
                logger.warning(
                    "Transient COM error (attempt %d/%d), retrying in %.1fs: %s",
                    attempt + 1, _COM_MAX_RETRIES + 1, delay, e,
                )
                time.sleep(delay)
                last_exc = e
            else:
                raise
    raise last_exc  # pragma: no cover — unreachable, loop always raises


async def _com(fn):
    """Run a synchronous COM operation in the dedicated thread.

    Automatically retries known transient COM errors (RPC_E_CALL_REJECTED,
    RPC_E_SERVERCALL_RETRYLATER) up to 3 times with exponential backoff.
    """
    if _session_mgr is None:
        raise RuntimeError("Server not initialised – lifespan has not started")
    return await asyncio.get_running_loop().run_in_executor(
        _session_mgr.executor, lambda: _com_with_retry(fn)
    )


def _note_cap(result, requested: int, capped: int):
    """Say so when a tool lowered a row/node limit to config.max_table_rows."""
    if isinstance(result, dict) and capped < requested:
        result["capped_to"] = capped
    return result


def _session_key(ctx: Context) -> str:
    """Derive a stable key for the current MCP client.

    - Handshake-era connection: ``ctx.session_id``. Not ``id(ctx.session)``:
      the MCP SDK v2 makes a new ServerSession per request, so ``id()``
      changes on every call and the binding and points silently vanish.
    - MCP 2026-07-28 over stdio (or in memory): ``"process"``. That protocol
      has no sessions, and a stdio server process serves one client (the
      same rule as FastMCP's own session scope, without its private API).
    - MCP 2026-07-28 over HTTP: nothing identifies the client from one
      request to the next, so the call is refused rather than shared.
    """
    if not is_modern(ctx):
        return ctx.session_id
    if ctx.transport in ("sse", "streamable-http"):
        raise ValueError(
            "This request uses MCP 2026-07-28 over HTTP, which carries no "
            "client identity, so the server cannot keep an SAP session per "
            "client. Connect over stdio, or with a client that uses the "
            "older protocol."
        )
    return "process"


# Handshake-era session keys whose end is already watched.
_watched_session_keys: set = set()


def _forget_when_session_ends(ctx: Context, key) -> None:
    """Drop the binding and points of a handshake-era session when it ends.

    FastMCP has no public hook for that. The MCP SDK's connection exit stack
    ("push cleanup from handlers or middleware") closes when a handshake-era
    connection ends: an HTTP client ending its session, an HTTP session that
    expired after 30 idle minutes, stdio at EOF. Before, a vanished HTTP
    client's binding, with any SAP window it opened, stayed until the server
    stopped. On MCP 2026-07-28 the stack closes after every request, so
    nothing is registered there (stdio uses one "process" key; HTTP is
    refused). Reached through the SDK's private ``_connection``, as FastMCP
    itself does; without it nothing is registered and release at shutdown
    still applies.
    """
    if is_modern(ctx) or key in _watched_session_keys:
        return
    connection = getattr(getattr(ctx, "session", None), "_connection", None)
    exit_stack = getattr(connection, "exit_stack", None)
    if exit_stack is None:
        return
    _watched_session_keys.add(key)

    async def session_ended() -> None:
        _watched_session_keys.discard(key)
        manager = _session_mgr
        if manager is None:
            return
        close_owned = not config.detach_on_exit
        try:
            await asyncio.get_running_loop().run_in_executor(
                manager.executor, lambda: manager.forget(key, close_owned))
        except Exception:  # shutting down: release_all covers it
            logger.debug("Releasing ended session %s failed", key, exc_info=True)

    exit_stack.push_async_callback(session_ended)


def _ctrl(ctx: Context):
    """Get the SAPGUIController bound to the current MCP session."""
    key = _session_key(ctx)
    _forget_when_session_ends(ctx, key)
    return _session_mgr.get_or_create(key).controller


def _sap_identity(ctx: Context | None) -> dict:
    """System, client and user of the SAP session bound to this chat, for the
    audit log. Cached values only (the audit runs on the event loop); never
    creates a binding."""
    if _session_mgr is None or ctx is None:
        return {}
    managed = _session_mgr.get_existing(_session_key(ctx))
    return dict(managed.controller.sap_identity) if managed is not None else {}


def _check_write(ctx: Context | None = None):
    """Raise if writes are off: server read-only mode, or an SAP session whose
    server only allows read-only scripting (every set would fail in COM)."""
    if config.read_only:
        raise ValueError("Write operations disabled in read-only mode")
    if ctx is None or _session_mgr is None:
        return
    managed = _session_mgr.get_existing(_session_key(ctx))
    if managed is not None and managed.controller.scripting_read_only:
        raise ValueError(
            "This SAP session only allows read-only scripting (server profile "
            "parameter sapgui/user_scripting_set_readonly, or "
            "sapgui/nwbc_scripting in SAP Business Client): nothing can be "
            "entered, pressed or navigated through scripting. Reading works "
            "for what is on screen; grids and tables cannot be scrolled."
        )


def active_confirmation_points(ctx: Context) -> set[str]:
    """Return the confirmation points active for the calling session.

    Effective set = server floor (``--confirm``) + session-added points +
    the always-on ``save`` point.
    """
    session_points: set[str] = set()
    if _session_mgr is not None:
        try:
            session_points = _session_mgr.get_confirmation_points(_session_key(ctx))
        except Exception:  # pragma: no cover — defensive, never block a call
            session_points = set()
    return effective_points(config.confirmation_floor, session_points)


def precheck_before_confirmation(tool_name: str, args,
                                 ctx: Context | None = None) -> None:
    """Re-run the cheap in-body policy checks before eliciting.

    The confirmation middleware runs upstream of the tool body, so without
    this a rejected call would still prompt the user first — and a blocked
    transaction would reach the approval dialog. Only called for calls the
    gate is about to block on, which are writes by construction.

    Rejections are re-raised in fastmcp's own "Error calling tool 'x': ..."
    shape so a gated rejection is byte-identical to an ungated one; otherwise
    the error text is an oracle for which points are active.
    """
    get = args.get if hasattr(args, "get") else (lambda _k, _d=None: None)
    try:
        _check_write(ctx)
        if tool_name == "sap_execute_transaction":
            tcode = get("tcode")
            if isinstance(tcode, str):
                _enforce_transaction_policy(tcode)
        elif tool_name == "sap_set_field":
            _check_okcode_bypass(get("field_id"), get("value"))
        elif tool_name == "sap_set_batch_fields":
            fields = get("fields")
            if isinstance(fields, dict):
                for fid, val in fields.items():
                    _check_okcode_bypass(fid, str(val))
        elif tool_name == "sap_set_textedit":
            _check_okcode_bypass(get("textedit_id"), get("text"))
    except ValueError as exc:
        raise ToolError(f"Error calling tool '{tool_name}': {exc}") from exc


# Registered here, not next to AuditMiddleware: the gate needs the RUNNING
# module's helpers injected as callables. Importing the server module by name
# from the middleware instead would load a second module copy under
# `python -m mcp_sap_gui.server` and read empty globals (see
# ConfirmationMiddleware's docstring). Audit was added earlier, so it stays
# outermost.
mcp.add_middleware(ConfirmationMiddleware(
    active_points=active_confirmation_points,
    precheck=precheck_before_confirmation,
))


def _is_transaction_allowed(tcode: str) -> tuple[bool, str]:
    """Return allow/deny decision plus the canonical transaction code."""
    canonical = _normalize_transaction_code(tcode)
    if not config.policy.permits(canonical):
        return False, canonical
    if config.allowed_transactions is not None and canonical not in config.allowed_transactions:
        return False, canonical
    return True, canonical


def _is_leave_transaction_command(tcode: object) -> bool:
    """Return True for a bare ``/n``: leave the current transaction."""
    return isinstance(tcode, str) and tcode.strip().upper() == "/N"


def _enforce_transaction_policy(tcode: str, *, source: str = "transaction") -> str:
    """Raise when a transaction is not permitted by the active policy."""
    # A bare /n starts nothing, so there is no code to check against the
    # block/allow lists; it returns to the session's start screen.
    if _is_leave_transaction_command(tcode):
        return "/N"

    allowed, canonical = _is_transaction_allowed(tcode)
    if allowed:
        return canonical

    if not config.policy.permits(canonical):
        if canonical in SESSION_COMMANDS:
            raise ValueError(
                f"{canonical} is a session command, not a transaction "
                f"({SESSION_COMMANDS[canonical]}). It is blocked by security "
                f"policy"
                f"{f' (attempted via {source})' if source != 'transaction' else ''}"
                f"{config.policy.how_to_allow(canonical)}"
            )
        raise ValueError(
            f"Transaction {canonical} is blocked by security policy"
            f"{f' (attempted via {source})' if source != 'transaction' else ''}"
            f"{config.policy.how_to_allow(canonical)}"
        )
    raise ValueError(
        f"Transaction {canonical} is not in the allowed transaction list"
        f"{f' (attempted via {source})' if source != 'transaction' else ''}"
    )


def _compact_command_field_name(field_id: str) -> str:
    """Return a normalized field leaf name for OK-code detection."""
    if not isinstance(field_id, str):
        return ""

    normalized = field_id.replace("\\", "/").strip()
    if "wnd[" in normalized:
        normalized = "wnd[" + normalized.split("wnd[", 1)[1]
    leaf = normalized.rsplit("/", 1)[-1].lower()
    for prefix in _COMMAND_FIELD_PREFIXES:
        if leaf.startswith(prefix) and len(leaf) > len(prefix):
            leaf = leaf[len(prefix):]
            break
    return re.sub(r"[^a-z0-9]", "", leaf)


def _is_okcode_field(field_id: str) -> bool:
    """Return True when a field ID likely targets an SAP command field."""
    compact = _compact_command_field_name(field_id)
    if not compact:
        return False
    if compact in {name.replace("_", "") for name in _COMMAND_FIELD_EXACT_NAMES}:
        return True
    return (
        compact.endswith("okcd")
        or compact.endswith("okcode")
        or compact.endswith("tcode")
        or "commandcode" in compact
        or "transactioncode" in compact
    )


def _okcode_start_token(value: object) -> str | None:
    """Return the code a command-field value tries to start, or None.

    Only for values the normalizer could not parse. A value that starts with
    /n, /o, /* or * (after any leading '=') starts a transaction; the code is
    the first token after the prefix, up to whitespace or ';'. Anything else
    (``%PC``, ``&ALL``) is a function code and returns None, as does a bare
    prefix, which names no code.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    while text.startswith("="):
        text = text[1:].lstrip()
    match = _OKCODE_START_PREFIX_RE.match(text)
    if not match:
        return None
    rest = text[match.end():]
    token = re.split(r"[\s;]", rest, maxsplit=1)[0]
    return token or None


def _check_okcode_bypass(field_id: str, value: str):
    """Block attempts to execute blocked transactions via the OK-code field."""
    if not _is_okcode_field(field_id):
        return
    candidate = _normalize_transaction_code(value, strict=False)
    if candidate is None:
        # Fail closed for values that start a transaction but do not parse
        # as a whole (/*SU01 FIELD=VALUE, *SU01): check the code they name,
        # and refuse when there is no code the policy can check.
        token = _okcode_start_token(value)
        if token is None:
            return
        candidate = _normalize_transaction_code(token, strict=False)
        if candidate is None:
            raise ValueError(
                f"Command field value {value!r} starts a transaction, but "
                f"{token!r} is not a transaction code the security policy "
                "can check; refused"
            )
    _enforce_transaction_policy(candidate, source="command field")


def _is_transaction_blocked(tcode: str) -> bool:
    """Check if a transaction is blocked by security policy."""
    allowed, _ = _is_transaction_allowed(tcode)
    return not allowed


_KEY_MAP = {
    "Enter": VKey.ENTER,
    "F1": VKey.F1, "F2": VKey.F2, "F3": VKey.F3, "Back": VKey.F3,
    "F4": VKey.F4, "F5": VKey.F5, "Refresh": VKey.F5,
    "F6": VKey.F6, "F7": VKey.F7, "F8": VKey.F8, "Execute": VKey.F8,
    "F9": VKey.F9, "F10": VKey.F10, "F11": VKey.F11, "Save": VKey.F11,
    "F12": VKey.F12, "Cancel": VKey.F12,
    # Shift+F keys (common in SAP: Shift+F1=WhereUsed, Shift+F4=CloseAll, etc.)
    "Shift+F1": VKey.SHIFT_F1, "Shift+F2": VKey.SHIFT_F2,
    "Shift+F3": VKey.SHIFT_F3, "Shift+F4": VKey.SHIFT_F4,
    "Shift+F5": VKey.SHIFT_F5, "Shift+F6": VKey.SHIFT_F6,
    "Shift+F7": VKey.SHIFT_F7, "Shift+F8": VKey.SHIFT_F8,
    "Shift+F9": VKey.SHIFT_F9,
    # Ctrl combinations
    "Ctrl+F": VKey.CTRL_F, "Ctrl+G": VKey.CTRL_G, "Ctrl+P": VKey.CTRL_P,
}


def _parse_key(key: str) -> int:
    """Parse key name to VKey code."""
    if key not in _KEY_MAP:
        raise ValueError(
            f"Unknown key: '{key}'. Valid keys: {', '.join(_KEY_MAP.keys())}"
        )
    return _KEY_MAP[key]


# Keys that trigger a save confirmation via elicitation
_SAVE_KEYS = {"F11", "Save"}


async def _elicit_save(ctx: Context, message: str,
                       tool: str = "sap_send_key",
                       shown: object = None,
                       title: str = "Yes, save") -> tuple[str, str] | Ask | None:
    """Ask the user to confirm a save. *title* labels the yes box.

    Returns ``None`` if a person accepted (caller should proceed), an
    ``Ask`` to return on MCP 2026-07-28, else the action (``decline`` /
    ``cancel`` / ``changed``) and a note that is empty unless the client
    answered without showing a dialog (confirmation.ask_user).
    Raises ``ValueError`` if the client does not support elicitation.
    """
    try:
        # Shown as a checkbox (CLI): tick it and Accept to save.
        answer = await ask_user(ctx, points=SAVE_POINT, tool=tool,
                                message=message, response_title=title,
                                gate="save", can_ask=True, shown=shown)
    except McpError as exc:
        log_confirmation_event(SAVE_POINT, tool, "unsupported_client")
        raise ValueError(
            f"Save action requires confirmation but the client does not "
            f"support elicitation ({exc}). Nothing was sent to SAP."
            f"{NO_DIALOGS_NOTE}"
        ) from exc

    if isinstance(answer, Ask):
        return answer
    if answer.yes:
        return None  # proceed
    return answer.action, answer.note


async def _confirm_save(ctx: Context, key: str,
                        shown: object = None) -> dict | Ask | None:
    """Request user confirmation before sending a save key.

    Returns ``None`` if the user accepted (caller should proceed), an
    ``Ask`` to return on MCP 2026-07-28, or a cancellation dict.
    Raises ``ValueError`` if the client does not support elicitation.
    """
    declined = await _elicit_save(ctx, (
        f"You are about to send '{key}' which triggers Save (F11) "
        "in SAP. This can persist changes to the database. "
        "Do you want to proceed?"
    ), shown=shown)
    if declined is None or isinstance(declined, Ask):
        return declined
    action, note = declined
    return {
        "status": "cancelled",
        "action": action,
        "key": key,
        "reason": f"User did not confirm save ({action})",
        # Same wording as a decline at a confirmation point, which the
        # instructions tell agents to stop on.
        "error": f"Save declined by user ({action}). Nothing was sent.{note}",
    }


def _popup_shown(plan: dict) -> dict:
    """What a popup question shows: the window, its text and the button.
    On MCP 2026-07-28 the answer counts only if the popup still reads so."""
    popup = plan.get("popup") or {}
    btn = plan.get("button") or {}
    return {
        "window": popup.get("window_id"),
        "title": popup.get("title"),
        "texts": popup.get("texts"),
        "button": [btn.get("id"), btn.get("text"), btn.get("tooltip")],
        "unread_question": bool(plan.get("unread_question")),
    }


async def _confirm_popup_save(ctx: Context, plan: dict,
                              tool: str = "sap_handle_popup") -> dict | Ask | None:
    """The Save key's confirmation, for a press on a save-shaped popup or
    an answer to a popup question the tool cannot read.

    Returns ``None`` if the user accepted, an ``Ask`` to return on MCP
    2026-07-28, else the popup read with ``status: cancelled`` (nothing was
    pressed).
    """
    popup = plan["popup"]
    btn = plan.get("button") or {}
    label = btn.get("text") or btn.get("tooltip") or "?"
    title = popup.get("title") or popup.get("window_id", "")
    question = " ".join(popup.get("texts", []))[:200]
    if plan.get("unread_question"):
        message = (
            f"You are about to answer the SAP popup '{title}' with '{label}'. "
            "Its question is shown in a browser control the tool cannot "
            "read, so this answer may save, delete or discard data. Check "
            "the question in the SAP window. Do you want to proceed?"
        )
    else:
        message = (
            f"You are about to press '{label}' on the SAP popup '{title}'"
            + (f" ({question})" if question else "")
            + ", which may save changes to the database. "
            "Do you want to proceed?"
        )
    # The box names the button: "Yes, save" would be wrong for No.
    declined = await _elicit_save(ctx, message, tool, shown=_popup_shown(plan),
                                  title=f"Yes, press '{label[:40]}'")
    if declined is None or isinstance(declined, Ask):
        return declined
    action, note = declined
    # The popup is still open and unchanged: keep its buttons for the next
    # step (e.g. press "No").
    what = "the answer" if plan.get("unread_question") else "save"
    popup.update({
        "status": "cancelled",
        "action": "none",
        "button": label,
        "reason": f"User did not confirm {what} ({action})",
        "error": (f"Popup answer declined by user ({action}). "
                  f"Nothing was pressed.{note}"),
    })
    return popup


def _screen_shown(c) -> dict:
    """The screen a save question is asked on (COM thread)."""
    screen = c.get_screen_info(include_popup=False)
    return {key: screen.get(key) for key in
            ("active_window", "transaction", "program", "screen_number", "title")}


def _to_dict(obj):
    """Convert dataclass to dict, pass dicts through unchanged."""
    return obj.__dict__ if hasattr(obj, '__dict__') and not isinstance(obj, dict) else obj


# ===========================================================================
# Connection tools
# ===========================================================================

# Not read-only (it opens a connection and logs on), but kept in the read tier
# so the exploration profile can still log on.
@mcp.tool(annotations=_WRITE, tags=_TAGS_READ)
async def sap_connect(
    system_description: str,
    ctx: Context,
    client: str | None = None,
    user: str | None = None,
    language: str | None = None,
) -> dict:
    """Log on to an SAP system by opening its SAP Logon Pad entry (new connection).

    Use when no SAP session is open yet and the user wants a fresh logon.
    Not for a session that is already logged in - use sap_connect_existing
    (the common start).

    Args:
        system_description: exact entry name as shown in SAP Logon Pad.
        client, user, language: override SAP_CLIENT, SAP_USER, SAP_LANGUAGE
            from the .env file.

    Returns: session info: system_name, system_number, client, user,
    language, transaction, program, screen_number, session_number,
    sap_gui_version, scripting_read_only.

    Notes: The password comes only from SAP_PASSWORD in .env, so it never
    appears in a tool call; without it the logon screen is filled but not
    submitted. sap_disconnect closes this session later (this server opened
    it)."""
    c = _ctrl(ctx)
    kwargs: dict[str, str] = {"system_description": system_description}
    # Resolve credentials: explicit param > env var > omit
    kwargs["user"] = user or os.environ.get("SAP_USER") or None
    kwargs["client"] = client or os.environ.get("SAP_CLIENT") or None
    kwargs["language"] = language or os.environ.get("SAP_LANGUAGE") or None
    kwargs["password"] = os.environ.get("SAP_PASSWORD") or None
    # Strip None values so controller uses its own defaults
    kwargs = {k: v for k, v in kwargs.items() if v is not None}
    return _to_dict(await _com(lambda: c.connect(**kwargs)))


# "DEV(2)/100 " in front of a window title: the system, session number and
# client, which the attach dialog shows in their own columns already.
_TITLE_PREFIX_RE = re.compile(r"^\S+\(\d+\)/\d+\s+")
_SYSTEM_ID_RE = re.compile(r"^[A-Z0-9]{3}$")
_CLIENT_RE = re.compile(r"^\d{3}$")


def _parse_system(system: str) -> tuple[str, str | None]:
    """'DEV' or 'DEV/100' -> ('DEV', None) or ('DEV', '100')."""
    sid, _, client = str(system).strip().upper().partition("/")
    sid, client = sid.strip(), client.strip()
    if not _SYSTEM_ID_RE.fullmatch(sid) or (client and not _CLIENT_RE.fullmatch(client)):
        raise ValueError(
            f"system={system!r}: expected a system ID such as 'DEV', or "
            "system and client such as 'DEV/100'"
        )
    return sid, client or None


def _attach_candidates(connections: list) -> list[dict]:
    """Every open session that can be attached, with its connection index."""
    candidates = []
    for conn in connections:
        if conn.get("scripting_disabled"):
            continue
        for sess in conn.get("sessions", []):
            if "error" in sess or not sess.get("system"):
                continue
            candidates.append({**sess, "connection_index": conn["index"]})
    return candidates


def _attach_label(sess: dict) -> str:
    """'DEV (2) / 100 / TESTUSER - SE16 - Data Browser: Initial Screen'."""
    number = sess.get("session_number")
    head = f"{sess.get('system', '')}" + (f" ({number})" if number else "")
    title = _TITLE_PREFIX_RE.sub("", str(sess.get("title") or "")).strip()
    parts = [f"{head} / {sess.get('client', '')} / {sess.get('user', '')}",
             str(sess.get("transaction") or ""), title]
    return " - ".join(part for part in parts if part)


def _candidate_summary(candidates: list[dict]) -> str:
    return "; ".join(
        f"{_attach_label(s)} (connection_index={s['connection_index']}, "
        f"session_index={s['index']})"
        for s in candidates
    ) or "no session that can be attached"


_NOT_AN_OPTION = (
    "The answer to the session picker was not one of the listed sessions. "
    "Nothing was attached. Ask the user which system to use, then call "
    "sap_connect_existing(system='SID') (or system='SID/client')."
)


async def _pick_session(ctx: Context, candidates: list[dict],
                        message: str) -> dict | Ask:
    """Ask the user which session to attach to (the 'attach' point).

    On MCP 2026-07-28 the first round returns an ``Ask``; the answer counts
    only if the sessions listed in the answer round are the ones shown.

    Raises ValueError when the user declines, gives an answer that is not
    one of the sessions, or when the client cannot show the dialog (fail
    closed: the agent asks in the chat instead).

    The options go out as titled values (oneOf const/title): the user sees
    the label, the answer is the session's "connection/session" index pair.
    A plain enum of labels was shown as a free-text box by the Claude Code
    CLI (2.1.302), so only an exact retyped label could match.
    """
    options: dict[str, dict[str, str]] = {}
    titles: set[str] = set()
    for sess in candidates:
        title = _attach_label(sess)
        if title in titles:  # same system and number on two connections
            title += f" [connection {sess['connection_index']}]"
        titles.add(title)
        options[f"{sess['connection_index']}/{sess['index']}"] = {"title": title}
    def is_option(choice) -> bool:
        return choice in options

    try:
        # A client that shows the options as a text box lets the user type
        # anything, and fastmcp passes it through for titled options: an
        # accepted answer that is no option is refused, not taken as a no.
        answer = await ask_user(
            ctx, points=ATTACH_POINT, tool="sap_connect_existing",
            message=message, response_type=options,
            response_title="SAP session", is_yes=is_option, is_valid=is_option,
            gate="attach", can_ask=True, shown=options,
        )
    except McpError as exc:
        log_confirmation_event(ATTACH_POINT, "sap_connect_existing",
                               "unsupported_client")
        raise ValueError(
            "The 'attach' confirmation point is on, but this client cannot "
            "show the session picker. Ask the user in the chat which SAP "
            "system to use, then call sap_connect_existing(system='SID') "
            "(or system='SID/client')."
        ) from exc
    except ToolError:  # an approval already used: ask_user logged it
        raise
    except Exception as exc:  # an answer the schema rejects (pydantic)
        log_confirmation_event(ATTACH_POINT, "sap_connect_existing",
                               "invalid_answer")
        raise ValueError(_NOT_AN_OPTION) from exc
    if isinstance(answer, Ask):
        return answer
    if answer.action == "invalid":
        raise ValueError(_NOT_AN_OPTION)
    if answer.action == "changed":
        raise ValueError(f"Nothing was attached.{answer.note}")
    if not answer.yes:
        raise ValueError(
            f"Attach declined by user ({answer.action}). Nothing was "
            f"attached.{answer.note}"
        )
    return candidates[list(options).index(answer.data)]


@mcp.tool(annotations=_READ_ONLY, tags=_TAGS_READ)
async def sap_connect_existing(
    ctx: Context,
    connection_index: int = 0,
    session_index: int = 0,
    system: str | None = None,
) -> dict | InputRequiredResult:
    """Attach to an SAP GUI session that is already open and logged in.

    Use when SAP is already logged in: the most common starting point.
    Not for a fresh logon - use sap_connect. To see the open sessions and
    their indexes first, use sap_list_connections.

    Args:
        connection_index, session_index: from sap_list_connections; 0 and 0
            attach the first open session. Ignored when system is given.
        system: pass only when the user named the system, as 'DEV' or
            'DEV/100' (system/client). Exactly one open session on it is
            attached; several or none return an error listing what is open.

    Returns: session info (system_name, client, user, transaction,
    session_number, sap_gui_version, scripting_read_only...) plus chosen_by:
    named, dialog or index.

    Notes: Also attaches to SAP Business Client / embedded SAP GUI sessions.
    A connection with scripting_disabled=true cannot be attached.
    With the 'attach' confirmation point on, the user picks the session in a
    dialog unless system names exactly one open session.
    sap_disconnect later detaches but leaves an attached session open."""
    c = _ctrl(ctx)
    attach_point = ATTACH_POINT in active_confirmation_points(ctx)

    if system is None and not attach_point:
        info = _to_dict(await _com(
            lambda: c.connect_to_existing_session(connection_index, session_index)
        ))
        session_id = await _com(lambda: getattr(getattr(c, "_session", None),
                                                "Id", None))
        chosen = {"system": info.get("system_name"), "client": info.get("client"),
                  "user": info.get("user"), "id": session_id}
        log_attach_event(chosen, "index")
        return {**info, "chosen_by": "index"}

    candidates = _attach_candidates(await _com(c.list_connections))
    chosen_by = "dialog"
    if system is not None:
        sid, client = _parse_system(system)
        matches = [s for s in candidates
                   if str(s.get("system", "")).upper() == sid
                   and (client is None or str(s.get("client", "")) == client)]
        if not matches:
            raise ValueError(
                f"No open session on {system}. Open sessions: "
                f"{_candidate_summary(candidates)}"
            )
        if len(matches) == 1:
            pick, chosen_by = matches[0], "named"
        elif attach_point:
            pick = await _pick_session(
                ctx, matches,
                f"Several sessions are open on {system}. Attach the agent to "
                "which one?",
            )
            if isinstance(pick, Ask):
                return pick.result
        else:
            raise ValueError(
                f"{len(matches)} sessions are open on {system}: "
                f"{_candidate_summary(matches)}. Ask the user which one, then "
                "call sap_connect_existing with its connection_index and "
                "session_index (without system)."
            )
    else:
        if not candidates:
            raise ValueError(
                "No SAP session is open that can be attached (none open, or "
                "SAP GUI Scripting is disabled on the server)."
            )
        pick = await _pick_session(
            ctx, candidates, "Attach the agent to which SAP session?",
        )
        if isinstance(pick, Ask):
            return pick.result

    # The pick is a position from the listing made before the dialog (or the
    # name lookup). If sessions opened or closed meanwhile, that position can
    # now hold another session: check what was attached before using it.
    # Attaching, the check and the detach are one COM call, so no other tool
    # call (a parallel one) can run on the session before it is checked.
    def attach_checked():
        info = _to_dict(c.connect_to_existing_session(pick["connection_index"],
                                                      pick["index"]))
        attached = {
            "id": getattr(getattr(c, "_session", None), "Id", None),
            "system": info.get("system_name"),
            "client": info.get("client"),
            "user": info.get("user"),
            "session_number": info.get("session_number"),
        }
        changed = [
            key for key in ("id", "system", "client", "user", "session_number")
            if pick.get(key) is not None and attached.get(key) is not None
            and str(pick[key]) != str(attached[key])
        ]
        if changed:
            c.disconnect()  # attached, not opened: nothing is closed
        return info, attached, changed

    info, attached, changed = await _com(attach_checked)
    if changed:
        raise ValueError(
            "The open SAP sessions changed while the session was being chosen: "
            f"{_attach_label(pick)} was picked, but that position now holds "
            f"{_attach_label({**pick, **attached})}. Nothing was attached; "
            "call sap_connect_existing again."
        )
    log_attach_event(attached, chosen_by)
    return {**info, "chosen_by": chosen_by}


@mcp.tool(annotations=_READ_ONLY, tags=_TAGS_READ)
async def sap_list_connections(ctx: Context) -> dict:
    """List every open SAP GUI connection and its sessions, with attach indexes.

    Use before sap_connect_existing to find connection_index/session_index,
    or to choose between several systems or sessions. Not for details of the
    attached session - use sap_get_session_info.

    Returns: connections[]: index, description, host (saplogon |
    sapguiserver), scripting_disabled, session_count, sessions[]: index, id,
    system, client, user, transaction, session_number (the "(2)" in
    "DEV(2)"), title (window title).

    Notes: Covers SAP Logon plus SAP Business Client / embedded SAP GUI.
    scripting_disabled: true with no sessions means the server parameter
    sapgui/user_scripting is off, so no session can be read or attached."""
    c = _ctrl(ctx)
    connections = await _com(c.list_connections)
    return {"connections": connections}


@mcp.tool(annotations=_READ_ONLY, tags=_TAGS_READ)
async def sap_get_session_info(ctx: Context) -> dict:
    """Read the attached session's system, client, user, language and transaction.

    Use to check which system/client/user you are on, the current
    transaction before navigating away, or whether writes are possible.
    Not for the current screen, status bar or popup - use
    sap_get_screen_info. Not for other open sessions - use
    sap_list_connections.

    Returns: system_name, system_number, client, user, language,
    transaction, program, screen_number, session_number, sap_gui_version
    (SAP GUI release), scripting_read_only.

    Notes: scripting_read_only true means the SAP server allows only
    read-only scripting, so write tools refuse."""
    c = _ctrl(ctx)
    return _to_dict(await _com(c.get_session_info))


# ===========================================================================
# Navigation tools
# ===========================================================================

@mcp.tool(annotations=_WRITE, tags=_TAGS_WRITE)
async def sap_execute_transaction(tcode: str, ctx: Context) -> dict:
    """Start an SAP transaction (tcode) such as MM03, VA01, SE16, SM30 or SPRO.

    Use to open a transaction's initial screen from anywhere. Not for
    function keys or toolbar actions inside a screen - use sap_send_key or
    sap_press_button.

    Args:
        tcode: the transaction code; /n is added when missing. Namespaced
            codes may need the /n prefix, e.g. /n/SCWM/MON. /o opens a new
            window. A bare /n leaves the current transaction (unsaved data
            is lost).

    Returns: transaction, screen (same fields as sap_get_screen_info: always
    check it to see which screen you landed on), new_session_bound for /o.

    Notes: Checked against the transaction policy (blocklist/allowlist); a
    blocked tcode returns an error and nothing is sent. Use
    sap_get_session_info to see the current transaction before navigating
    away. Refused in read-only mode. Under the 'transactions' confirmation
    point the user approves first."""
    _check_write(ctx)
    _enforce_transaction_policy(tcode)
    c = _ctrl(ctx)
    return await _com(lambda: c.execute_transaction(tcode))


@mcp.tool(annotations=_WRITE, tags=_TAGS_WRITE)
async def sap_send_key(
    key: Literal[
        "Enter", "F1", "F2", "F3", "F4", "F5", "F6", "F7", "F8",
        "F9", "F10", "F11", "F12", "Back", "Save", "Cancel",
        "Execute", "Refresh",
        "Shift+F1", "Shift+F2", "Shift+F3", "Shift+F4", "Shift+F5",
        "Shift+F6", "Shift+F7", "Shift+F8", "Shift+F9",
        "Ctrl+F", "Ctrl+G", "Ctrl+P",
    ],
    ctx: Context,
) -> dict | InputRequiredResult:
    """Press a keyboard / function key in the main SAP window (sendVKey).

    Use for Enter, F3 Back, F4 value help, F8 Execute, F12 Cancel and other
    function keys. Not for a named screen or toolbar button - use
    sap_press_button; for popup buttons use sap_handle_popup.

    Args:
        key: Enter (confirm), F1 (Help), F3/Back, F4 (search help / value
            help), F5/Refresh, F8/Execute, F11/Save, F12/Cancel (Escape),
            also Shift+F1..F9 and Ctrl+F, Ctrl+G, Ctrl+P.

    Returns: vkey and screen (screen info after the key, including any popup).

    Notes: A key that is not active on the screen is not sent: the response
    has an error and available_keys, the keys this screen accepts.
    F11 / Save always asks the user to confirm first (elicitation); the
    response then has confirmed_by_user: true. A declined save returns
    status 'cancelled' with an error and nothing is sent. A client without
    elicitation cannot save (fail closed)."""
    _check_write(ctx)
    vkey = _parse_key(key)
    c = _ctrl(ctx)
    confirmed = False
    if key in _SAVE_KEYS:
        # A key the screen refuses is never sent: do not ask the user to
        # approve a save that cannot happen.
        refusal = await _com(lambda: c.check_vkey(vkey))
        if refusal is not None:
            return refusal
        # On MCP 2026-07-28 this body runs again with the answer: the save
        # goes only to the screen the question was asked on.
        shown = await _com(lambda: _screen_shown(c)) if is_modern(ctx) else None
        cancellation = await _confirm_save(ctx, key, shown)
        if isinstance(cancellation, Ask):
            return cancellation.result
        if cancellation is not None:
            return cancellation
        confirmed = True
    result = await _com(lambda: c.send_vkey(vkey))
    if confirmed:
        result["confirmed_by_user"] = True
    return result


@mcp.tool(annotations=_READ_ONLY, tags=_TAGS_READ)
async def sap_get_screen_info(ctx: Context) -> dict:
    """Read the current screen: transaction, program, dynpro number, title, status bar.

    Use to see where you are and read the status bar message (success/
    error/warning) after an action. Not for system/client/user - use
    sap_get_session_info. Not for the fields on the screen - use
    sap_get_screen_elements. For full popup content with element IDs use
    sap_get_popup_window.

    Returns: active_window (wnd[0] main screen, wnd[1].. popup), transaction,
    program, screen_number, title (of the active window), message,
    message_type, message_id, message_number; popup (compact digest: texts,
    buttons, prefilled inputs) when a popup is open.
    Only when true: message_has_long_text (sap_press_button on 'wnd[0]/sbar'
    opens it), message_as_popup (the message also sits in a popup that must
    be closed first). Only when set: subscreens (sub-screens on the active
    window as "program:dynnr", outer first), cursor (ID of the field the
    cursor is in).

    Notes: Reads session.ActiveWindow, so it reflects what the user sees.
    Every action tool (press_button, send_key, select_menu...) returns this
    same screen info, so you know as soon as a popup appears.
    program/screen_number name only the main screen: an RF step, a tab page
    or a detail area that changes shows only in subscreens.
    A screen redisplayed without a message (e.g. an empty required field)
    still moves cursor to that field."""
    c = _ctrl(ctx)
    return await _com(c.get_screen_info)


# ===========================================================================
# Field tools
# ===========================================================================

@mcp.tool(annotations=_READ_ONLY, tags=_TAGS_READ)
async def sap_read_field(field_id: str, ctx: Context) -> dict:
    """Read one screen field's value and properties on the current SAP screen.

    Use when you need the value of a single input field, dropdown, checkbox,
    radio button or label. Not for multiline long texts - use
    sap_read_textedit; not for ALV grid / TableControl cells - use
    sap_read_table; not for HTML viewers - use sap_read_shell_content.
    Find field IDs with sap_get_screen_elements; never guess them.

    Returns: field_id, value, type, name, changeable, and when available
    required, max_length, numerical, highlighted, left_label, right_label.
    A dropdown (GuiComboBox) gives value = selected entry's text and key =
    its key. A radio button or checkbox gives value = its label and
    selected = true/false."""
    c = _ctrl(ctx)
    return await _com(lambda: c.read_field(field_id))


@mcp.tool(annotations=_WRITE, tags=_TAGS_WRITE)
async def sap_set_field(field_id: str, value: str, ctx: Context) -> dict:
    """Type a value into ONE input field or dropdown on the current SAP screen.

    Use when you change a single GuiTextField / GuiCTextField, or pick a
    dropdown entry (GuiComboBox, ID prefix cmb) by its key or text - the
    same as sap_select_combobox_entry. Not for several fields of a form,
    selection screen or TableControl - use sap_set_batch_fields (one call).
    Not for multiline long texts - use sap_set_textedit; not for ALV grid
    cells - use sap_modify_cell.

    Returns: field_id, value, status 'success'. For a dropdown also key and
    value of the entry selected.

    Notes: Nothing is validated until Enter: call sap_send_key('Enter') if
    the screen must check the value. A value longer than the field
    (MaxLength) or a field that is not changeable is refused before
    writing: status 'rejected', an error saying which, and the field keeps
    its content. Writing the command field (wnd[0]/tbar[0]/okcd) is checked
    against the transaction policy; prefer sap_execute_transaction."""
    _check_write(ctx)
    _check_okcode_bypass(field_id, value)
    c = _ctrl(ctx)
    return await _com(lambda: c.set_field(field_id, value))


@mcp.tool(annotations=_WRITE, tags=_TAGS_WRITE)
async def sap_press_button(button_id: str, ctx: Context) -> dict | InputRequiredResult:
    """Press a pushbutton or toolbar button (tbar[0]/tbar[1]) on a screen or popup.

    Use when you click a GuiButton by ID: on-screen buttons (IDs from
    sap_get_screen_elements), system/application toolbar buttons (IDs from
    sap_get_toolbar_buttons), or a button of a popup wnd[1]. Not for ALV
    grid toolbar buttons - use sap_press_alv_toolbar_button. To answer a
    popup by meaning (Yes/No/OK/Cancel) without knowing IDs, use
    sap_handle_popup. For F-keys and Enter use sap_send_key.

    Returns: button_id, status 'pressed', and screen info after the press
    (detect navigation, popups, status bar message).

    Notes: Pressing the Save button (tbar[0]/btn[11]) always asks the user
    first, like F11. A popup button is checked like sap_handle_popup's
    press: a press that may save, or any answer but Cancel to a popup
    question the tool cannot read, asks the user first (confirmed_by_user:
    true when accepted). When screen info has message_has_long_text,
    pressing 'wnd[0]/sbar' opens that long text (Diagnosis / Procedure),
    usually as a list popup: read it with
    sap_read_list(window_id='wnd[1]')."""
    _check_write(ctx)
    c = _ctrl(ctx)

    def plan_or_press():
        # One COM job, as before, unless the button answers a popup that
        # needs the user: then stop after the read.
        plan = c.plan_popup_button(button_id)
        if plan is not None:
            return plan, None
        return None, c.press_button(button_id)

    plan, result = await _com(plan_or_press)
    if result is not None:
        return result
    cancellation = await _confirm_popup_save(ctx, plan, "sap_press_button")
    if isinstance(cancellation, Ask):
        return cancellation.result
    if cancellation is not None:
        return cancellation

    def recheck_and_press():
        changed = c.popup_changed(plan["popup"])
        if changed is not None:
            return {"button_id": button_id, "error": changed}
        return c.press_button(button_id)

    result = await _com(recheck_and_press)
    if "error" not in result:
        result["confirmed_by_user"] = True
    return result


@mcp.tool(annotations=_WRITE, tags=_TAGS_WRITE)
async def sap_select_menu(menu_id: str, ctx: Context) -> dict:
    """Select a menu bar item or submenu entry (wnd[0]/mbar) on the current screen.

    Use when the function you need is only in the menu bar (e.g. Goto,
    Extras, Environment, System). Discover the menu structure with
    sap_get_screen_elements(container_id='wnd[0]/mbar'); never guess menu
    IDs. Example ID: 'wnd[0]/mbar/menu[1]/menu[0]'. For toolbar buttons
    use sap_press_button.

    Returns: menu_id, status 'selected', and screen info after selection
    so you can detect navigation."""
    _check_write(ctx)
    c = _ctrl(ctx)
    return await _com(lambda: c.select_menu(menu_id))


@mcp.tool(annotations=_WRITE, tags=_TAGS_WRITE)
async def sap_select_checkbox(checkbox_id: str, ctx: Context, selected: bool = True) -> dict:
    """Check or uncheck a checkbox (GuiCheckBox) on the current SAP screen.

    Use when you change a checkbox on a selection screen or form. Find IDs
    with sap_get_screen_elements(type_filter='GuiCheckBox'); its selected
    value shows the current state.

    Args:
        selected: true to check (default), false to uncheck.

    Returns: checkbox_id, selected, status 'success'."""
    _check_write(ctx)
    c = _ctrl(ctx)
    return await _com(lambda: c.select_checkbox(checkbox_id, selected))


@mcp.tool(annotations=_WRITE, tags=_TAGS_WRITE)
async def sap_select_radio_button(radio_id: str, ctx: Context) -> dict:
    """Select a radio button (GuiRadioButton) on the current SAP screen.

    Use when you pick one option of a radio button group. Find IDs with
    sap_get_screen_elements(type_filter='GuiRadioButton'); selected shows
    which one is on now.

    Returns: radio_id, status 'success'."""
    _check_write(ctx)
    c = _ctrl(ctx)
    return await _com(lambda: c.select_radio_button(radio_id))


@mcp.tool(annotations=_WRITE, tags=_TAGS_WRITE)
async def sap_select_combobox_entry(combobox_id: str, key_or_value: str, ctx: Context) -> dict:
    """Pick an entry of a dropdown (GuiComboBox, ID prefix cmb) by key or text.

    Use when you change a dropdown. It accepts the technical key, the
    visible text, or "key text". sap_set_field (and sap_set_batch_fields)
    select dropdown entries the same way. Use sap_get_combobox_entries
    first to see the valid options. F4 opens nothing on a dropdown.

    Returns: combobox_id, key and value of the entry selected, status
    'success'; when no entry matches, an error and a hint."""
    _check_write(ctx)
    c = _ctrl(ctx)
    return await _com(lambda: c.select_combobox_entry(combobox_id, key_or_value))


@mcp.tool(annotations=_WRITE, tags=_TAGS_WRITE)
async def sap_select_tab(tab_id: str, ctx: Context) -> dict:
    """Switch to a tab of a tab strip on the current SAP screen.

    Use when the fields you need sit on another tab. Tab IDs typically look
    like 'wnd[0]/usr/tabsTABSTRIP/tabpTAB01'; find them with
    sap_get_screen_elements. The new tab's fields are only discoverable
    after the switch.

    Returns: tab_id, status 'success', and screen info after selection
    (tab content changes)."""
    _check_write(ctx)
    c = _ctrl(ctx)
    return await _com(lambda: c.select_tab(tab_id))


@mcp.tool(annotations=_READ_ONLY, tags=_TAGS_READ)
async def sap_get_combobox_entries(combobox_id: str, ctx: Context) -> dict:
    """List all entries of a dropdown (GuiComboBox) and its current selection.

    Use when you need the valid values before calling
    sap_select_combobox_entry or sap_set_field on a dropdown.

    Returns: combobox_id, current_key, current_value, entry_count, entries
    (list of key/value pairs)."""
    c = _ctrl(ctx)
    return await _com(lambda: c.get_combobox_entries(combobox_id))


@mcp.tool(annotations=_WRITE, tags=_TAGS_WRITE)
async def sap_set_batch_fields(
    fields: dict,
    ctx: Context,
    validate: bool = False,
    skip_readonly: bool = False,
    verbose: bool = False,
    validate_partial: bool = False,
) -> dict:
    """Fill many input fields in one call: a form, selection screen or TableControl.

    Use when you set more than one field (dict of field_id to value) - more
    efficient than repeated sap_set_field calls. TableControl cells (SM30
    maintenance views, customizing tables) work too: take each column's
    cell_id template from sap_read_table(columns_only=true) and replace
    {row}. A dropdown (cmb) takes an entry's key or text, as in
    sap_set_field. Not for ALV grid cells - use sap_modify_cell; not for
    multiline texts - use sap_set_textedit.

    Args:
        fields: Dict mapping field_id -> value.
        validate: Press Enter after setting fields and return status-bar
            feedback. Skipped when no fields were actually set, and when
            any field failed (`failed` > 0) unless validate_partial=true.
            `validation.performed` is false when Enter was not pressed or
            SAP refused it (then with `error`).
        skip_readonly: Silently skip fields whose element reports
            Changeable == False instead of counting them as failures.
        verbose: List every field in `results`, not only the failures.
        validate_partial: With validate=true, press Enter even when some
            fields failed.

    Returns: total, succeeded, failed, skipped; `results` lists only the
    fields that did NOT succeed (every field with verbose=true). With
    validate: `validation` (performed, message, message_type, screen,
    highlighted_fields).

    Notes: Check failed == 0: a field that was not set does not stop the
    others. With --strict-errors such a batch is returned as an error.
    Command-field (okcd) values are checked against the transaction
    policy."""
    _check_write(ctx)
    for fid, val in fields.items():
        _check_okcode_bypass(fid, str(val))
    c = _ctrl(ctx)
    return await _com(
        lambda: c.set_batch_fields(
            fields, skip_readonly=skip_readonly, validate=validate,
            verbose=verbose, validate_partial=validate_partial,
        )
    )


@mcp.tool(annotations=_READ_ONLY, tags=_TAGS_READ)
async def sap_read_textedit(textedit_id: str, ctx: Context, max_lines: int = 0) -> dict:
    """Read a multiline text editor (GuiTextedit): long texts, notes, comments.

    Use when the content is a multiline text box (long texts, notes,
    comments, document text). Not for single-line fields - use
    sap_read_field; not for HTML viewers - use sap_read_shell_content.

    Args:
        max_lines: Cap the number of lines returned for large text editors
            (0 = all lines).

    Returns: textedit_id, text (full text, lines joined by newlines),
    line_count, changeable; when capped also truncated=true and
    total_lines."""
    c = _ctrl(ctx)
    return await _com(lambda: c.read_textedit(textedit_id, max_lines))


@mcp.tool(annotations=_WRITE, tags=_TAGS_WRITE)
async def sap_set_textedit(textedit_id: str, text: str, ctx: Context) -> dict:
    """Replace the whole text of a multiline text editor (GuiTextedit).

    Use when you write long texts, notes, comments or document text into a
    multiline text box. The previous content is replaced, not appended:
    read it first with sap_read_textedit if you need to keep it. Not for
    single-line fields - use sap_set_field.

    Returns: textedit_id, status 'success'.

    Notes: For a protected editor only the unprotected part is set. The
    command field (okcd) as target is checked against the transaction
    policy."""
    _check_write(ctx)
    # set_textedit writes .Text on any element Id, the command field included.
    _check_okcode_bypass(textedit_id, text)
    c = _ctrl(ctx)
    return await _com(lambda: c.set_textedit(textedit_id, text))


@mcp.tool(annotations=_WRITE, tags=_TAGS_WRITE)
async def sap_set_focus(element_id: str, ctx: Context) -> dict:
    """Put the cursor (focus) on any screen element by its ID.

    Use when an SAP action works on the focused element (e.g. F4 search
    help on a field): set the focus here, then send the key with
    sap_send_key. For ALV grid cells use sap_set_current_cell instead.

    Returns: element_id, status 'success'."""
    _check_write(ctx)
    c = _ctrl(ctx)
    return await _com(lambda: c.set_focus(element_id))


# ===========================================================================
# Table tools
# ===========================================================================

@mcp.tool(annotations=_READ_ONLY, tags=_TAGS_READ)
async def sap_read_table(
    table_id: str,
    ctx: Context,
    max_rows: int = 100,
    columns: str = "",
    columns_only: bool = False,
    start_row: Optional[int] = None,
) -> dict:
    """Read rows or column schema of a table: ALV grid or TableControl (both).

    Use when a screen shows an ALV grid (GuiGridView, report output) or a
    TableControl (GuiTableControl: SM30 view, customizing screens). The type
    is auto-detected. Not for a classic ABAP WRITE list or an F4 hit list -
    use sap_read_list. Find table_id with sap_get_screen_elements.

    Args:
        max_rows: row limit (default 100); a server cap gives capped_to.
        columns: CSV of column names to return (default: all).
        columns_only: column metadata only, no data (schema discovery,
            lighter than sap_get_column_info). On a TableControl it adds each
            column's cell_type and cell_id template ({row} = zero-based
            VISIBLE row) for sap_set_batch_fields.
        start_row: absolute row to start at. ALV: rows skipped (default 0).
            TableControl: scrolls there first (0 included); omitted, the read
            starts where the table is scrolled now (e.g. after Position...).

    Returns: table_type ('GuiGridView' or 'GuiTableControl': tells which
    type-specific tools fit, e.g. sap_get_alv_toolbar vs
    sap_scroll_table_control), total_rows, columns, column_info, data (each
    row has _absolute_row_index). TableControl adds first_visible_row (row
    on top), next_start_row, has_more, empty_rows_from, start_row_note.

    Notes: A TableControl read returns at most the visible rows: page with
    start_row=next_start_row while has_more is true. Prefer this over
    sap_scroll_table_control for reading.
    TableControl total_rows counts empty padding lines (SM30 pads the view);
    empty_rows_from is the first empty row's absolute index: data ends there.
    start_row_note explains a clamped or failed scroll.
    ALV: unread_from_row + note mean the grid would not scroll (read-only
    scripting), so only the rows on screen were read."""
    c = _ctrl(ctx)
    capped = min(max_rows, config.max_table_rows)
    return _note_cap(await _com(lambda: c.read_table(
        table_id, capped, columns=columns,
        columns_only=columns_only, start_row=start_row,
    )), max_rows, capped)


@mcp.tool(annotations=_READ_ONLY, tags=_TAGS_READ)
async def sap_get_alv_toolbar(grid_id: str, ctx: Context) -> dict:
    """List the toolbar buttons of an ALV grid (GuiGridView only).

    Use when you need the button ID of an ALV action (sort, filter, export,
    layout, ...) before sap_press_alv_toolbar_button. Not for the screen's
    system/app toolbar (tbar[0]/tbar[1]) - use sap_get_toolbar_buttons. Does
    NOT work on a TableControl (GuiTableControl).

    Returns: button_count, buttons (index, id, text, type such as Button /
    Menu / ButtonAndMenu, tooltip, enabled)."""
    c = _ctrl(ctx)
    return await _com(lambda: c.get_alv_toolbar(grid_id))


@mcp.tool(annotations=_WRITE, tags=_TAGS_WRITE)
async def sap_press_alv_toolbar_button(grid_id: str, button_id: str, ctx: Context) -> dict:
    """Press a button on an ALV grid's own toolbar (GuiGridView only).

    Use when you need an ALV toolbar action (sort, filter, export, ...); get
    button_id from sap_get_alv_toolbar. Not for the screen toolbar or a
    pushbutton - use sap_press_button. Not for a TableControl.

    Returns: status 'pressed' plus screen; for a menu button (Menu /
    ButtonAndMenu) status 'menu_opened' and menu_items (text, function_code,
    nested items): pick one with sap_select_alv_context_menu_item.

    Notes: An ALV toolbar Save button is not covered by the Save
    confirmation gate: get the user's OK before pressing one."""
    _check_write(ctx)
    c = _ctrl(ctx)
    return await _com(lambda: c.press_alv_toolbar_button(grid_id, button_id))


@mcp.tool(annotations=_WRITE, tags=_TAGS_WRITE)
async def sap_select_alv_context_menu_item(
    grid_id: str,
    menu_item_id: str,
    ctx: Context,
    toolbar_button_id: str | None = None,
    select_by: Literal["auto", "id", "text", "position"] = "auto",
) -> dict:
    """Select an item in an ALV grid's toolbar menu or context menu (ALV only).

    Use when an ALV menu button (Menu / ButtonAndMenu) or a context menu is
    open, or pass toolbar_button_id to open the menu and select in one atomic
    call (recommended). The menu_items of sap_press_alv_toolbar_button list
    what a menu offers. Not for the screen menu bar - use sap_select_menu.

    Args:
        menu_item_id: function code (e.g. '@M00006'), visible menu text
            (e.g. 'Confirm WT in Foreground'), or a position descriptor.
            Human-readable text can be passed directly.
        toolbar_button_id: ALV toolbar button that opens the menu first.
        select_by: 'auto' (default: text if menu_item_id has spaces, else
            function code with text fallback), 'id' (function code), 'text'
            (visible text), 'position' (position descriptor).

    Returns: status 'selected' and screen."""
    _check_write(ctx)
    c = _ctrl(ctx)
    return await _com(
        lambda: c.select_alv_context_menu_item(
            grid_id, menu_item_id, toolbar_button_id, select_by
        )
    )


@mcp.tool(annotations=_WRITE, tags=_TAGS_WRITE)
async def sap_select_table_row(table_id: str, row: int, ctx: Context) -> dict:
    """Select one row in an ALV grid or TableControl (both types).

    Use when an action needs one selected row (e.g. before Delete, Details,
    or a toolbar button). For several rows use sap_select_multiple_rows; for
    every row of an ALV grid use sap_select_all_rows.

    Args:
        row: zero-based absolute row index (not the visible-row offset).

    Returns: selected_row, status.

    Notes: ALV: the selection replaces the current one. TableControl:
    scrolls (best effort) to the row first; check the result with
    sap_get_table_control_row_info."""
    _check_write(ctx)
    c = _ctrl(ctx)
    return await _com(lambda: c.select_table_row(table_id, row))


@mcp.tool(annotations=_WRITE, tags=_TAGS_WRITE)
async def sap_double_click_cell(table_id: str, row: int, column: str, ctx: Context) -> dict:
    """Double-click a cell in an ALV grid or TableControl (both types).

    Use when a double-click opens details or drills down from a row (ALV
    report line, SM30 entry). For a hotspot/link check sap_get_cell_info.
    Not for a classic list line - use sap_set_focus on its line ID (from
    sap_read_list with_ids=true), then F2 with sap_send_key.

    Args:
        row: zero-based absolute row index.
        column: column name (from sap_read_table or sap_get_column_info);
            a TableControl also takes the title or index.

    Returns: status 'double_clicked' and screen (to detect navigation).

    Notes: TableControl: scrolls to the row, selects it, focuses the cell
    and sends F2 to the window."""
    _check_write(ctx)
    c = _ctrl(ctx)
    return await _com(
        lambda: c.double_click_table_cell(table_id, row, column)
    )


@mcp.tool(annotations=_WRITE, tags=_TAGS_WRITE)
async def sap_modify_cell(grid_id: str, row: int, column: str, value: str, ctx: Context) -> dict:
    """Write a value into one cell of an ALV grid or TableControl (both types).

    Use when one cell must change: an editable ALV grid cell (ALV cells have
    no element IDs, so only this tool writes them) or a TableControl cell
    addressed by absolute row. For many TableControl cells at once use
    sap_set_batch_fields with cell_id templates from sap_read_table
    (columns_only=true); there {row} is the VISIBLE row, not absolute.

    Args:
        row: zero-based absolute row index.
        column: column name; a TableControl also takes the title or index.

    Returns: row, column, value, status.

    Notes: Only works on editable cells: check changeable with
    sap_get_cell_info (ALV) first; its state shows why a value was rejected.
    TableControl: scrolls to the row; if it is still not visible, nothing is
    written and an error is returned.
    Subject to the field_writes confirmation point."""
    _check_write(ctx)
    c = _ctrl(ctx)
    return await _com(lambda: c.modify_cell(grid_id, row, column, value))


@mcp.tool(annotations=_WRITE, tags=_TAGS_WRITE)
async def sap_set_current_cell(grid_id: str, row: int, column: str, ctx: Context) -> dict:
    """Focus a cell (current cell) in an ALV grid or TableControl (both types).

    Use when a following action acts on the current cell, e.g. an ALV
    toolbar button or a key sent with sap_send_key. For a plain screen field
    use sap_set_focus. To read the focused cell use sap_get_current_cell.

    Args:
        row: zero-based absolute row index.
        column: column name; a TableControl also takes the title or index.

    Returns: row, column, status.

    Notes: TableControl: scrolls to the row first; if it is still not
    visible, nothing is focused and an error is returned."""
    _check_write(ctx)
    c = _ctrl(ctx)
    return await _com(lambda: c.set_current_cell(grid_id, row, column))


@mcp.tool(annotations=_READ_ONLY, tags=_TAGS_READ)
async def sap_get_column_info(grid_id: str, ctx: Context) -> dict:
    """Get full column metadata of an ALV grid or TableControl (both types).

    Use when you need column types or key flags, not data. For names and
    titles only, sap_read_table(columns_only=true) is lighter (on a
    TableControl it gives the same cell_type and cell_id templates).

    Returns: column_count, columns (name, index, title, tooltip); ALV also
    data_type (string, date, decimal, ...) and key; TableControl also
    table_type, cell_type and cell_id template ({row} = zero-based visible
    row, for sap_set_batch_fields)."""
    c = _ctrl(ctx)
    return await _com(lambda: c.get_column_info(grid_id))


@mcp.tool(annotations=_READ_ONLY, tags=_TAGS_READ)
async def sap_get_current_cell(table_id: str, ctx: Context) -> dict:
    """Get the focused cell of an ALV grid or TableControl (both types).

    Use when you need to know which cell has the cursor, e.g. after the user
    clicked or after sap_set_current_cell. To move the focus use
    sap_set_current_cell.

    Returns: table_type; ALV: current_row, current_column (name);
    TableControl: current_row, current_col (index). -1 when unknown."""
    c = _ctrl(ctx)
    return await _com(lambda: c.get_current_cell(table_id))


# ---- TableControl-specific tools ----

@mcp.tool(annotations=_WRITE, tags=_TAGS_WRITE)
async def sap_scroll_table_control(table_id: str, position: int, ctx: Context) -> dict:
    """Scroll a TableControl (GuiTableControl only) to put a row on top.

    Use when you must act on cells by visible-row ID (e.g. before
    sap_set_batch_fields on rows below the first page). For reading at an
    offset prefer sap_read_table start_row: it scrolls by itself. Does NOT
    work on ALV grids (they scroll internally).

    Args:
        position: absolute row to put at the top.

    Returns: position (the row SAP actually put on top), visible_rows,
    total_rows, scroll_max; requested_position and note when SAP chose
    another top row. On failure: error, clamped_position, hint.

    Notes: Cell IDs ([col,row]) count visible rows from the returned
    position.
    Scrolling re-renders the table: element IDs read before it may point at
    other rows, so read them again.
    Some popup tables refuse to scroll: then use the screen's navigation
    buttons or its Position... dialog."""
    _check_write(ctx)
    c = _ctrl(ctx)
    return await _com(lambda: c.scroll_table_control(table_id, position))


@mcp.tool(annotations=_READ_ONLY, tags=_TAGS_READ)
async def sap_get_table_control_row_info(
    table_id: str,
    ctx: Context,
    rows: list[int] | None = None,
) -> dict:
    """Get selectable/selected state of TableControl rows (GuiTableControl only).

    Use when you need to check which rows are selected, e.g. after
    sap_select_table_row or sap_select_multiple_rows. Does NOT work on ALV
    grids.

    Args:
        rows: absolute row indices; omitted, all visible rows.

    Returns: row_count, rows (row, selectable, selected; or error)."""
    c = _ctrl(ctx)
    return await _com(lambda: c.get_table_control_row_info(table_id, rows))


@mcp.tool(annotations=_WRITE, tags=_TAGS_WRITE)
async def sap_select_all_table_control_columns(
    table_id: str,
    ctx: Context,
    select: bool = True,
) -> dict:
    """Select or deselect all columns of a TableControl (GuiTableControl only).

    Use when a TableControl function works on the selected columns. Not for
    rows - use sap_select_multiple_rows; sap_select_all_rows is ALV only.
    Does NOT work on ALV grids.

    Args:
        select: true selects all columns, false deselects them.

    Returns: status 'all_selected' or 'all_deselected'."""
    _check_write(ctx)
    c = _ctrl(ctx)
    return await _com(lambda: c.select_all_table_control_columns(table_id, select))


# ---- ALV-specific tools ----

@mcp.tool(annotations=_READ_ONLY, tags=_TAGS_READ)
async def sap_get_cell_info(grid_id: str, row: int, column: str, ctx: Context) -> dict:
    """Get metadata of one ALV grid cell (GuiGridView only).

    Use when you must know if a cell is editable before sap_modify_cell,
    why a value was rejected, or whether a cell is a checkbox, dropdown,
    button or hotspot. Does NOT work on a TableControl: read its cell with
    sap_read_field on the cell ID.

    Args:
        row: zero-based absolute row index.
        column: column name.

    Returns: value, changeable, cell_type (Normal, CheckBox, ValueList,
    Button, ...), state (Normal, Error, Warning, Info: why a cell was
    rejected), f4_help, hotspot (+ hotspot_type), color, tooltip,
    max_length; checked for a checkbox; list_box_count (entries) for a
    dropdown cell. A key is left out when this SAP GUI version lacks it."""
    c = _ctrl(ctx)
    return await _com(lambda: c.get_cell_info(grid_id, row, column))


@mcp.tool(annotations=_WRITE, tags=_TAGS_WRITE)
async def sap_press_column_header(grid_id: str, column: str, ctx: Context) -> dict:
    """Click a column header of an ALV grid (GuiGridView only), e.g. to sort.

    Use when clicking the header is the action you want (sort by that
    column). For explicit sort/filter buttons use
    sap_press_alv_toolbar_button. Does NOT work on a TableControl.

    Returns: status 'pressed' and screen."""
    _check_write(ctx)
    c = _ctrl(ctx)
    return await _com(lambda: c.press_column_header(grid_id, column))


@mcp.tool(annotations=_WRITE, tags=_TAGS_WRITE)
async def sap_select_all_rows(grid_id: str, ctx: Context) -> dict:
    """Select every row of an ALV grid (GuiGridView only).

    Use when an ALV action should apply to all rows. For some rows use
    sap_select_multiple_rows. Does NOT work on a TableControl: there use
    sap_select_multiple_rows or the screen's own Select All button.

    Returns: status 'all_selected'."""
    _check_write(ctx)
    c = _ctrl(ctx)
    return await _com(lambda: c.select_all_rows(grid_id))


@mcp.tool(annotations=_WRITE, tags=_TAGS_WRITE)
async def sap_select_multiple_rows(table_id: str, rows: list[int], ctx: Context) -> dict:
    """Select several rows in an ALV grid or TableControl (both types).

    Use when an action needs more than one selected row. For one row use
    sap_select_table_row; for all rows of an ALV grid sap_select_all_rows.

    Args:
        rows: zero-based absolute row indices, e.g. [0, 2, 5].

    Returns: selected_rows, count, status.

    Notes: ALV: the list replaces the current selection. TableControl:
    scrolls to each row and marks it selected."""
    _check_write(ctx)
    c = _ctrl(ctx)
    return await _com(lambda: c.select_multiple_rows(table_id, rows))


# ---- Popup & dialog tools ----

@mcp.tool(annotations=_READ_ONLY, tags=_TAGS_READ)
async def sap_get_popup_window(ctx: Context) -> dict:
    """Read the topmost popup/modal dialog (wnd[1], wnd[2]...) without acting.

    Use when you need to know whether a popup is open and what it asks.
    Not for answering it - use sap_handle_popup (action='read' also reads).
    Not for the lines of an F4 hit list or other list popup - use
    sap_read_list with window_id='wnd[1]'.

    Returns: {popup_exists: false} if no popup; else window_id, title,
    texts (labels and display-only fields, e.g. a message popup's lines),
    buttons, interactive_elements (radio buttons and checkboxes carry
    selected), has_inputs, classification, recommended_action and, when one
    is clearly safe, safe_auto_action. texts, buttons and
    interactive_elements are left out when empty.

    Notes: a popup whose body is a classic list (F4 hit list, note, a
    message's long text) has `list` (cells, rows, hint) instead: its lines
    are never in texts or interactive_elements; read them with
    sap_read_list."""
    c = _ctrl(ctx)
    return await _com(c.get_popup_window)


@mcp.tool(annotations=_WRITE, tags=_TAGS_WRITE)
async def sap_handle_popup(
    ctx: Context,
    action: Literal["read", "confirm", "cancel", "press", "auto"] = "read",
    button_text: str = "",
) -> dict | InputRequiredResult:
    """Read the current popup/modal dialog (wnd[1]+) and optionally press a button.

    Use when active_window shows wnd[1] or higher: inspects and answers the
    popup in one call. To only look, sap_get_popup_window is read-only. For
    the lines of an F4 hit list or list popup use sap_read_list.

    Args:
        action: 'read' (default) returns the popup without acting.
            'confirm' presses OK/Yes/Continue/Enter. 'cancel' presses Cancel
            (or F12), never No, which on a save prompt drops the changes.
            'press' presses the button whose text or tooltip matches
            button_text. 'auto' takes only a clearly safe action, otherwise
            returns the popup read-only.
        button_text: required for action='press'.

    Returns: the popup contents plus classification, action_requested and
    action; after a press also button_pressed, screen, popup_closed and
    popup_after (a follow-up popup).

    Notes: a press that may save (a Save button, or Yes/OK on a popup about
    saving, e.g. "Save the changes first?") asks the user first, like F11 in
    sap_send_key. So does any answer but Cancel when the popup's question
    cannot be read (question_readable: false; SAP GUI's Edge browser
    control). On such a popup confirm never falls back to Enter, and auto
    only reads. An accepted press reports confirmed_by_user: true; a declined
    one returns status 'cancelled' and nothing is pressed."""
    _check_write(ctx)
    c = _ctrl(ctx)

    def plan_or_handle():
        # One COM job, as before, unless the press may save: then stop
        # after the read and ask the user before pressing.
        plan = c.plan_popup_action(action, button_text)
        if plan.get("save_risk"):
            return plan, None
        return plan, c.apply_popup_plan(plan)

    plan, result = await _com(plan_or_handle)
    if result is not None:
        return result
    cancellation = await _confirm_popup_save(ctx, plan)
    if isinstance(cancellation, Ask):
        return cancellation.result
    if cancellation is not None:
        return cancellation
    result = await _com(lambda: c.apply_popup_plan(plan, recheck=True))
    if result.get("action") != "error":
        result["confirmed_by_user"] = True
    return result


# ---- Toolbar discovery ----

@mcp.tool(annotations=_READ_ONLY, tags=_TAGS_READ)
async def sap_get_toolbar_buttons(ctx: Context, window_id: str = "wnd[0]") -> dict:
    """List buttons of the system toolbar (tbar[0]) and application toolbar (tbar[1]).

    Use when you need a toolbar button ID for sap_press_button (Execute,
    Save, Back, application functions). This is for standard SAP toolbars,
    NOT ALV - use sap_get_alv_toolbar for the ALV grid toolbar. On-screen
    pushbuttons come from sap_get_screen_elements.

    Args:
        window_id: Window to read (default 'wnd[0]'; e.g. 'wnd[1]' for a
            popup).

    Returns: window_id, toolbars with system_toolbar and
    application_toolbar lists of buttons (id, text, tooltip, enabled)."""
    c = _ctrl(ctx)
    return await _com(lambda: c.get_toolbar_buttons(window_id))


# ---- Shell content ----

@mcp.tool(annotations=_READ_ONLY, tags=_TAGS_READ)
async def sap_read_shell_content(shell_id: str, ctx: Context) -> dict:
    """Read the content of a GuiShell control, e.g. an HTML viewer (HTMLViewer).

    Use when a screen shows content in a shell control that is not a grid,
    tree or text editor. Not for ALV grids - use sap_read_table; not for
    trees - use sap_read_tree; not for multiline text editors - use
    sap_read_textedit. Find shell IDs with sap_get_screen_elements first.

    Returns: shell_id, type, sub_type; for an HTML viewer browser_control
    and, when readable, url and text (capped at 5000 chars); other shells
    their text.

    Notes: An HTML viewer's page text and URL are readable only with the
    Internet Explorer browser control; with the Edge control (SAP GUI 7.70+
    default, e.g. the F1 Performance Assistant) the response says so in
    `note`."""
    c = _ctrl(ctx)
    return await _com(lambda: c.read_shell_content(shell_id))


@mcp.tool(annotations=_READ_ONLY, tags=_TAGS_READ)
async def sap_read_list(
    ctx: Context,
    window_id: str = "wnd[0]",
    max_lines: int = 200,
    scroll_to: int = -1,
    with_ids: bool = False,
) -> dict:
    """Read a classic ABAP list (WRITE output, F4 hit list) as lines of text.

    Use when a report shows a plain list instead of an ALV grid (program
    SAPMSSY0, screen 120), for F4 hit lists and long texts in a popup
    (window_id='wnd[1]'), or when sap_get_screen_elements reports 'lists'.
    Such a list has no table object (every word is its own label), so
    discovery leaves the cells out. No screenshot needed. Not for ALV grids
    or TableControls - use sap_read_table.

    Args:
        window_id: window holding the list (default 'wnd[0]').
        max_lines: line limit of the page read (default 200).
        scroll_to: vertical scrollbar position to move to first; -1 reads
            the page now shown.
        with_ids: add each line's first label ID, to set the focus on a line
            (sap_set_focus) before F2 / double-click.

    Returns: is_list, first_row, lines; colors per row with a semantic list
    colour ('negative' red/errors, 'positive' green, 'total', 'heading');
    line_ids (with_ids); truncated (more lines than max_lines); scroll
    (position, maximum, page_size) when the list is longer than the page:
    next page with scroll_to=position+page_size. Checkboxes read [x] / [ ].

    Notes: is_list=false means this screen has no list: use sap_read_table."""
    c = _ctrl(ctx)
    return await _com(
        lambda: c.read_list(
            window_id, max_lines=max_lines, scroll_to=scroll_to, with_ids=with_ids,
        )
    )


# ===========================================================================
# Tree tools
# ===========================================================================

@mcp.tool(annotations=_READ_ONLY, tags=_TAGS_READ)
async def sap_read_tree(tree_id: str, ctx: Context, max_nodes: int = 200) -> dict:
    """Read all loaded nodes of a tree control (Simple, List, Column/TableTree).

    Use for small trees, or to learn a tree's column names. Not for large
    trees like SPRO (1000+ nodes) - use sap_get_tree_node_children step by
    step. To find a node by its text use sap_search_tree_nodes.

    Returns: tree_type, hierarchy_title, column_names, column_titles, nodes
    (key, text, parent_key, children_count, is_folder, is_expanded,
    hierarchy_level, columns), total_nodes (nodes read), available_nodes,
    truncated.

    Notes: truncated=true means the tree has more loaded nodes
    (available_nodes) than max_nodes allowed. Collapsed subtrees are not
    loaded, so they are not read."""
    c = _ctrl(ctx)
    capped = min(max_nodes, config.max_table_rows)
    return _note_cap(
        await _com(lambda: c.read_tree(tree_id, capped)), max_nodes, capped,
    )


@mcp.tool(annotations=_WRITE, tags=_TAGS_WRITE)
async def sap_expand_tree_node(tree_id: str, node_key: str, ctx: Context) -> dict:
    """Expand a folder node in a tree control to load and show its children.

    Use when you only need to open a node. To expand and list the children
    in one call use sap_get_tree_node_children with expand=true; otherwise
    read them afterwards with sap_get_tree_node_children or sap_read_tree.

    Returns: tree_id, node_key, status 'expanded', screen."""
    _check_write(ctx)
    c = _ctrl(ctx)
    return await _com(lambda: c.expand_tree_node(tree_id, node_key))


@mcp.tool(annotations=_WRITE, tags=_TAGS_WRITE)
async def sap_collapse_tree_node(tree_id: str, node_key: str, ctx: Context) -> dict:
    """Collapse a folder node in a tree control (e.g. the SPRO/customizing tree).

    Use to close an expanded node. To open one use sap_expand_tree_node.

    Returns: tree_id, node_key, status 'collapsed', screen."""
    _check_write(ctx)
    c = _ctrl(ctx)
    return await _com(lambda: c.collapse_tree_node(tree_id, node_key))


@mcp.tool(annotations=_WRITE, tags=_TAGS_WRITE)
async def sap_select_tree_node(tree_id: str, node_key: str, ctx: Context) -> dict:
    """Select (highlight) a node in a tree control without opening it.

    Use before a toolbar button or menu that acts on the selected node. To
    open a node use sap_double_click_tree_node. To run a SPRO activity use
    sap_click_tree_link on the execute icon column instead.

    Returns: tree_id, node_key, status 'selected', screen."""
    _check_write(ctx)
    c = _ctrl(ctx)
    return await _com(lambda: c.select_tree_node(tree_id, node_key))


@mcp.tool(annotations=_WRITE, tags=_TAGS_WRITE)
async def sap_double_click_tree_node(tree_id: str, node_key: str, ctx: Context) -> dict:
    """Double-click a tree node (usually opens its details or drills down).

    Use to open a node, e.g. an object in an SE80 or menu tree. Not for SPRO
    activities: in SPRO/customizing trees this may open the documentation
    (hypertext) instead of executing - use sap_click_tree_link on the
    execute column (typically '2'). For one column cell of the node row use
    sap_double_click_tree_item.

    Returns: tree_id, node_key, status 'double_clicked', screen."""
    _check_write(ctx)
    c = _ctrl(ctx)
    return await _com(lambda: c.double_click_tree_node(tree_id, node_key))


@mcp.tool(annotations=_WRITE, tags=_TAGS_WRITE)
async def sap_double_click_tree_item(
    tree_id: str, node_key: str, item_name: str, ctx: Context,
) -> dict:
    """Double-click one item (column cell) of a node row in a column/list tree.

    Use when the action depends on the column clicked. For the node as a
    whole use sap_double_click_tree_node; for a hyperlink or icon item (SPRO
    execute icon) use sap_click_tree_link.

    Args:
        item_name: the column name (e.g. 'Column1', 'Column2'); get it from
            column_names in sap_read_tree.

    Returns: tree_id, node_key, item_name, status 'double_clicked', screen."""
    _check_write(ctx)
    c = _ctrl(ctx)
    return await _com(
        lambda: c.double_click_tree_item(tree_id, node_key, item_name)
    )


@mcp.tool(annotations=_WRITE, tags=_TAGS_WRITE)
async def sap_click_tree_link(tree_id: str, node_key: str, item_name: str, ctx: Context) -> dict:
    """Click a hyperlink/icon item in a tree node row (e.g. SPRO execute icon).

    Use to run a SPRO/customizing activity: click the execute icon column,
    typically item_name='2'. Double-clicking the node
    (sap_double_click_tree_node) may only open its documentation. Use
    sap_read_tree to see which columns hold link-type items.

    Args:
        item_name: the column name of the link item (SPRO execute: '2').

    Returns: tree_id, node_key, item_name, status 'clicked', screen."""
    _check_write(ctx)
    c = _ctrl(ctx)
    return await _com(
        lambda: c.click_tree_link(tree_id, node_key, item_name)
    )


@mcp.tool(annotations=_READ_ONLY, tags=_TAGS_READ)
async def sap_find_tree_node_by_path(tree_id: str, path: str, ctx: Context) -> dict:
    """Get a tree node's key from its position path of child indices.

    Use when you know where a node sits but not its key, e.g. path
    '2\\1\\2' = 2nd child of root, then its 1st child, then that one's 2nd
    child. To find a node by its text use sap_search_tree_nodes.

    Returns: tree_id, path, node_key, status 'found'."""
    c = _ctrl(ctx)
    return await _com(lambda: c.find_tree_node_by_path(tree_id, path))


@mcp.tool(annotations=_READ_ONLY, tags=_TAGS_READ)
async def sap_search_tree_nodes(tree_id: str, search_text: str, ctx: Context,
                                column: str = "", max_results: int = 20) -> dict:
    """Search loaded tree nodes by text; returns matches with full ancestor paths.

    Use to find a node key by its label, including in deep trees where the
    same label appears in several branches (the path tells them apart).
    Case-insensitive substring match. To get a key from a position path use
    sap_find_tree_node_by_path.

    Args:
        column: search this column's text instead of the node text.

    Returns: matches (key, text, path, is_folder, hierarchy_level),
    total_matches (matches returned), total_nodes, searched_nodes,
    stopped_early.

    Notes: only nodes already loaded (expanded) are searched; collapsed
    subtrees are not. If you do not find what you expect, expand parent
    nodes first with sap_get_tree_node_children expand=true, then search
    again. stopped_early=true means the search reached max_results before
    the last loaded node, so more matches are possible."""
    c = _ctrl(ctx)
    capped = min(max_results, config.max_table_rows)
    return _note_cap(await _com(lambda: c.search_tree_nodes(
        tree_id, search_text, column, capped
    )), max_results, capped)


@mcp.tool(annotations=_WRITE, tags=_TAGS_WRITE)
async def sap_get_tree_node_children(tree_id: str, ctx: Context, node_key: str = "",
                                     expand: bool = False) -> dict:
    """List the direct children of one tree node; optionally expand it first.

    Use to walk a big tree step by step (e.g. SPRO): much faster than
    sap_read_tree, which reads every loaded node. To find a node by text use
    sap_search_tree_nodes.

    Args:
        node_key: parent node; empty (default) lists the root nodes.
        expand: true expands node_key first (needs write permission; ignored
            for the root).

    Returns: node_key, children_count, children (key, text, is_folder,
    is_expanded, children_count); for a non-root node also node_text and
    path; with expand also screen, and expand_error if expanding failed."""
    if expand:
        _check_write(ctx)
    c = _ctrl(ctx)
    return await _com(lambda: c.get_tree_node_children(
        tree_id, node_key, expand
    ))


# ===========================================================================
# Discovery tools
# ===========================================================================

_LIST_DISCOVERY_NOTE = (
    "Classic ABAP list: every word is its own cell, so the cells are left "
    "out. Read it with sap_read_list (window_id = the window in 'container'; "
    "with_ids=true gives each line's first cell). Any cell's ID is "
    "<container>/lbl[col,row] (chk[..] for a checkbox, txt[..] for an input "
    "field): row = first_row + line index, col = character offset in the "
    "line. expand_tables=true lists every cell."
)


@mcp.tool(annotations=_READ_ONLY, tags=_TAGS_READ)
async def sap_get_screen_elements(
    ctx: Context,
    container_id: str = "wnd[0]/usr",
    max_depth: int = 2,
    type_filter: str = "",
    changeable_only: bool = False,
    expand_tables: bool = False,
) -> dict:
    """Discover the elements (IDs, types, texts) of the current SAP screen.

    Use when you start on an unknown screen: the entry point for finding
    field, button, checkbox, radio, dropdown, tab, table and shell IDs.
    Never guess IDs. Toolbar buttons: sap_get_toolbar_buttons. Popup
    content: sap_get_popup_window.
    What it leaves out:
    - A TableControl (SM30-style) is ONE element, not one per cell: use
      sap_read_table(columns_only=true) for columns and cell_id templates.
    - A classic list (report WRITE output, SE16 standard list, F4 hit list)
      is left out and reported under 'lists': read it with sap_read_list.
    - Docking containers sit BESIDE the user area, not inside it: the
      dialog-structure tree of a view cluster (SM34, most IMG activities)
      and the SE80 tree are under 'wnd[0]/shellcont'.

    Args:
        container_id: Where to start (default 'wnd[0]/usr'). 'wnd[0]/mbar'
            gives the menu bar; a docking container id (e.g.
            'wnd[0]/shellcont') its content; 'wnd[0]' with max_depth=1 all
            top-level areas.
        max_depth: Recursion depth (default 2). 1 = quick overview, 3+ for
            deeply nested layouts (splitters, tab strips with
            sub-containers).
        type_filter: Comma-separated types, e.g. "GuiTextField,GuiCTextField"
            for input fields only. With changeable_only it shrinks the
            response on complex screens.
        expand_tables: List every visible cell of TableControls and classic
            lists (large).

    Returns: element_count, elements (id, type, name, text, changeable;
    radio buttons and checkboxes add selected true/false, a dropdown its
    selected key); docking_containers when the window has any; lists and
    note when classic lists were left out."""
    c = _ctrl(ctx)
    usr_window = re.search(r"(wnd\[\d+\])/usr$", container_id.strip())

    def _discover():
        lists: list = []
        found = c.get_screen_elements(
            container_id, max_depth=max_depth,
            type_filter=type_filter,
            changeable_only=changeable_only,
            expand_tables=expand_tables,
            lists=lists,
        )
        docking = c.get_docking_containers(usr_window.group(1)) if usr_window else []
        return found, docking, lists

    elements, docking, lists = await _com(_discover)
    result = {
        "element_count": len(elements),
        "elements": [
            {k: v for k, v in e.__dict__.items() if v is not None}
            for e in elements
        ],
    }
    if docking:
        result["docking_containers"] = docking
    if lists:
        result["lists"] = lists
        result["note"] = _LIST_DISCOVERY_NOTE
    return result


@mcp.tool(annotations=_READ_ONLY, tags=_TAGS_READ)
async def sap_screenshot(
    ctx: Context,
    save_path: str = "",
    inline: bool = True,
) -> ToolResult:
    """Capture the current SAP window as a PNG image, optionally saved to a file.

    Use as a fallback when structured tools (sap_get_screen_elements,
    sap_read_field, sap_read_table) return empty or confusing results, e.g.
    Web Dynpro screens with a non-standard element tree, or to put a
    screenshot into a document. Not for showing the user what is about to
    be written - use sap_preview.

    Args:
        save_path: optional file path; must end in .png, its directory must
            exist, existing files are never overwritten. The file keeps SAP
            GUI's full resolution.
        inline: False skips the inline image when only the file is needed.

    Returns: the image (inline copy capped at 1920px); with save_path also
    filepath (absolute), width, height, size_bytes.

    Notes: Read-only."""
    c = _ctrl(ctx)
    if not save_path.strip():
        result = await _com(c.take_screenshot)
        if "error" in result:
            raise ValueError(result["error"])
        return ToolResult(content=[
            ImageContent(type="image", data=result["data"], mimeType="image/png"),
        ])

    result = await _com(lambda: c.save_screenshot(save_path, inline=inline))
    if "error" in result:
        raise ValueError(result["error"])
    png_b64 = result.pop("data", None)
    content: list = [TextContent(type="text", text=json.dumps(result))]
    if png_b64:
        content.append(
            ImageContent(type="image", data=png_b64, mimeType="image/png")
        )
    return ToolResult(content=content)


# ===========================================================================
# Preview / approval card
# ===========================================================================

def _client_supports_ui(ctx: Context) -> bool:
    """Report whether the calling host negotiated the MCP Apps UI extension.

    Returns False outside a request context and for every SDK/in-memory
    client (the Python client cannot advertise the extension).
    """
    try:
        return bool(ctx.client_supports_extension(UI_EXTENSION_ID))
    except Exception:
        return False


_prefab_hint_logged = False


def _hint_missing_prefab_once() -> None:
    """Tell the operator once that the card would render if the extra existed."""
    global _prefab_hint_logged
    if not _prefab_hint_logged:
        _prefab_hint_logged = True
        logger.info(
            "client supports MCP Apps UI but prefab-ui is not installed; "
            "install the apps extra to enable the card"
        )


async def _preview_screenshot_b64(c) -> str | None:
    """Capture the current window as base64 PNG, or None on failure.

    A preview must never fail because the screenshot did; capture problems
    (no pillow, HardCopy error) degrade to a preview without the image.
    """
    try:
        result = await _com(c.take_screenshot)
    except Exception as exc:
        logger.warning("Preview screenshot unavailable: %s", exc)
        return None
    if not isinstance(result, dict) or result.get("error"):
        return None
    data = result.get("data")
    return data if isinstance(data, str) and data else None


# fastmcp stamps its internal prefab marker (_meta.ui = true) when app=True is
# used without prefab-ui installed, an untested shape for hosts that expect
# _meta.ui to be an object. Only claim app support when a card can be built.
_APP_KWARGS = {"app": True} if prefab_available() else {}


@mcp.tool(annotations=_READ_ONLY, tags=_TAGS_READ, **_APP_KWARGS)
async def sap_preview(
    ctx: Context,
    note: str = "",
    pending_fields: dict[str, str] | None = None,
    include_screenshot: bool = True,
) -> ToolResult:
    """Show the user a preview card of the current SAP screen and pending values.

    Use before significant writes (sap_set_batch_fields fills, F11 save),
    before a call gated by a confirmation point, or whenever the user asks
    to see what is about to happen. Not for the agent's own visual check -
    use sap_screenshot.

    Args:
        pending_fields: {field: value} the agent is about to write.
        note: short text shown on the card.
        include_screenshot: False leaves the screenshot out.

    Returns: text summary (session/transaction info, screen, status bar,
    pending values) plus the screenshot; hosts with MCP Apps UI get a
    rendered card.

    Notes: Read-only: nothing is written or saved."""
    c = _ctrl(ctx)
    screen = await _com(c.get_screen_info)
    session = _to_dict(await _com(c.get_session_info))

    png_b64 = await _preview_screenshot_b64(c) if include_screenshot else None
    if not include_screenshot:
        screenshot_state = SCREENSHOT_OMITTED
    elif png_b64:
        screenshot_state = SCREENSHOT_INCLUDED
    else:
        screenshot_state = SCREENSHOT_UNAVAILABLE

    # Authored first and unconditionally: it is the result whenever the card
    # cannot be built. content must always be passed explicitly, else
    # ToolResult serializes the raw card dump as model-visible text.
    text = build_preview_text(
        screen=screen,
        session=session,
        note=note,
        pending_fields=pending_fields,
        screenshot=screenshot_state,
    )
    content: list = [TextContent(type="text", text=text)]

    wants_card = _client_supports_ui(ctx)
    if wants_card and not prefab_available():
        _hint_missing_prefab_once()
    if wants_card and prefab_available():
        try:
            card = build_preview_card(
                screen=screen,
                session=session,
                note=note,
                pending_fields=pending_fields,
                # Card copy only: sap_screenshot and the text branch's image
                # block keep full resolution.
                image_data_uri=(
                    "data:image/png;base64," + downscale_png_b64(png_b64)
                    if png_b64 else None
                ),
            )
        except Exception as exc:
            logger.warning("Preview card unavailable, falling back to text: %s", exc)
        else:
            # The card carries the image; a second copy as an ImageContent
            # block would double a ~300 KB payload.
            return ToolResult(content=content, structured_content=card)

    if png_b64:
        content.append(
            ImageContent(type="image", data=png_b64, mimeType="image/png")
        )
    return ToolResult(content=content)


# ===========================================================================
# Confirmation point tools
# ===========================================================================

@mcp.tool(annotations=_READ_ONLY, tags=_TAGS_READ)
async def sap_set_confirmation_points(
    points: list[Literal["batch_fields", "field_writes", "transactions",
                         "all_writes", "attach"]],
    ctx: Context,
) -> dict | InputRequiredResult:
    """Set which SAP operations need the user's explicit approval before they run.

    Use when the user wants to approve writes, transactions or session
    attach first. Replaces this session's set of points. Each matching tool
    call then pauses for approval (MCP elicitation) before anything reaches
    SAP; declining returns an error and nothing is executed.

    Args:
        points: the full new set, any of:
            transactions: sap_execute_transaction.
            batch_fields: sap_set_batch_fields.
            field_writes: sap_set_field, sap_modify_cell, sap_set_textedit,
                sap_select_checkbox, sap_select_radio_button,
                sap_select_combobox_entry.
            all_writes: every write-tagged tool. Strict and noisy: tools that
                only select, scroll or navigate prompt too, and
                sap_send_key("F11") asks twice (once for the category, once
                for the unchanged save gate).
            attach: sap_connect_existing lets the user pick the SAP session
                in a dialog, unless the call names a system with exactly one
                open session.

    Returns: points (with provenance), active, removal_declined, always_on,
    settable, message.

    Notes: 'save' (F11 / Save key, Save toolbar button) is always on and
    cannot be turned off. Points set by the server's --confirm flag cannot
    be removed either. Adding a point is silent; removing one asks the user
    first, and a declined removal keeps the point.
    Prompts block until the user answers. Fail closed: on a client without
    elicitation a gated call fails instead of running unconfirmed, and
    points cannot be removed, so a point turned on there blocks that whole
    category for the rest of the session.
    Call sap_preview before a gated action so the user sees the screen and
    pending values first."""
    if _session_mgr is None:
        # Fail loudly: reporting success for points that are not stored
        # anywhere would be a silent safety failure.
        raise RuntimeError("Server not initialised – lifespan has not started")

    requested = set()
    for point in points:
        if point not in SETTABLE_POINTS:
            raise ValueError(
                f"Unknown confirmation point '{point}'. "
                f"Valid points: {', '.join(SETTABLE_POINTS)}"
            )
        requested.add(point)

    key = _session_key(ctx)
    _forget_when_session_ends(ctx, key)
    floor = set(config.confirmation_floor)
    current = _session_mgr.get_confirmation_points(key)
    # Dropping a floor point (or 'save') is a no-op, not a relaxation, so it
    # never reaches the user.
    removals = sorted((current - requested) - floor)

    declined: list[str] = []
    note = ""
    changed = False
    if removals:
        try:
            answer = await ask_user(
                ctx,
                points=removals,
                tool="sap_set_confirmation_points",
                message=build_relax_prompt(removals),
                response_title="Yes, turn it off",
                gate="relax", can_ask=True, shown=removals,
            )
        except McpError as exc:
            # Fail closed: the points stay active. Swallowing this would make
            # an unsupported client the easiest way to disable the gate.
            for point in removals:
                log_confirmation_event(point, "sap_set_confirmation_points",
                                       "unsupported_client")
            raise ValueError(
                f"Disabling a confirmation point requires confirmation but the "
                f"client does not support elicitation ({exc}). The points stay "
                f"on.{NO_DIALOGS_NOTE}"
            ) from exc

        if isinstance(answer, Ask):
            return answer.result
        if not answer.yes:
            declined = removals
            note = answer.note
            # An out-of-date answer is no decline (CHANGED_NOTE says why).
            changed = answer.action == "changed"

    stored = (requested | set(declined)) - floor
    _session_mgr.set_confirmation_points(key, stored)

    active = sorted(effective_points(floor, stored))
    if declined:
        lead = "Not disabled" if changed else "User declined to disable"
        message = (
            f"{lead}: {', '.join(declined)}. "
            f"Active confirmation points: {', '.join(active)}"
            + (f".{note}" if note else "")
        )
    else:
        message = f"Active confirmation points: {', '.join(active)}"
    return {
        "points": points_with_provenance(floor, stored),
        "active": active,
        "removal_declined": declined,
        "always_on": [SAVE_POINT],
        "settable": list(SETTABLE_POINTS),
        "message": message,
    }


# ===========================================================================
# Workflow guidance tool
# ===========================================================================

@mcp.tool(annotations=_READ_ONLY, tags=_TAGS_READ)
async def sap_get_workflow_guide(
    workflow: WorkflowName,
    target: str,
) -> dict:
    """Return step-by-step guidance for a common multi-step SAP GUI workflow.

    Use before F4 value help on a field, a paginated export of an ALV grid
    or TableControl, or navigating the SPRO IMG tree. Not for a guide to a
    specific transaction (SM30, /SCWM/MON) - use sap_get_transaction_guide.

    Args:
        workflow: search_help (F4 search help on a field), table_export
            (paginated table export), spro_navigate (SPRO customizing
            navigation).
        target: field ID for search_help, table element ID for
            table_export, IMG activity name for spro_navigate.

    Returns: workflow, target_parameter, target, guide (text).

    Notes: Read-only; nothing is sent to SAP."""
    guide_text = render_workflow_guide(workflow, target)
    return {
        "workflow": workflow,
        "target_parameter": WORKFLOW_TARGET_PARAMETERS[workflow],
        "target": target,
        "guide": guide_text,
    }


# ===========================================================================
# Transaction guidance tool
# ===========================================================================

@mcp.tool(annotations=_READ_ONLY, tags=_TAGS_READ)
async def sap_get_transaction_guide(
    transaction: str,
    task: str = "",
) -> dict:
    """Return a read-first guide for a supported transaction: SM30/SM34 or /SCWM/MON.

    Use before working in SM30/SM34 table maintenance (also what most SPRO
    IMG activities open) or the EWM Warehouse Monitor. Not for generic
    workflows (F4 help, table export, SPRO navigation) - use
    sap_get_workflow_guide.

    Args:
        transaction: /SCWM/MON (EWM Warehouse Monitor: tree navigation and
            ALV results) or SM30 (table/view maintenance and view clusters
            (SM34): reading the table, the docked dialog-structure tree, new
            entries, saving and the customizing request prompt). Aliases:
            SCWM/MON, warehouse monitor, ewm warehouse monitor, SM34, table
            maintenance, view maintenance, view cluster.
        task: optional user goal, worked into the guide.

    Returns: transaction (canonical name), task, mode ('read-first'), guide
    (text).

    Notes: Read-only; an unknown transaction returns an error listing the
    supported ones."""
    canonical = normalize_transaction(transaction)
    guide_text = render_transaction_guide(canonical, task)
    return {
        "transaction": canonical,
        "task": task,
        "mode": "read-first",
        "guide": guide_text,
    }


# ===========================================================================
# Session lifecycle tools
# ===========================================================================

# Read tier, so every profile can detach; but it closes the sessions this
# server opened, so it does not claim to be read-only.
@mcp.tool(annotations=_DESTRUCTIVE, tags=_TAGS_READ)
async def sap_disconnect(ctx: Context) -> dict:
    """Detach from the current SAP session and release this MCP session's binding.

    Use when done with SAP, or before binding to another session with
    sap_connect_existing or sap_connect.

    Returns: released, was_connected, action (closed | detached | none),
    closed_sessions when sessions were closed.

    Notes: Closes only sessions this MCP session opened: the one sap_connect
    logged on in and any /o window opened from it. Sessions attached via
    sap_connect_existing, and /o windows opened from them, are detached but
    left open so the user can keep working manually."""
    key = _session_key(ctx)
    return await _com(lambda: _session_mgr.release(key))


@mcp.resource("docs://sap-gui-guide")
def sap_gui_guide() -> str:
    """Detailed SAP GUI navigation reference for AI agents.

    Covers element types, ID patterns, transaction conventions,
    table type comparison, SPRO navigation, and troubleshooting."""
    return _SAP_GUI_GUIDE


# ===========================================================================
# Code mode (experimental, opt-in via --code-mode)
# ===========================================================================

_CODE_MODE_EXECUTE_DESCRIPTION = """\
Run a Python script that chains SAP GUI tools via `await call_tool(name, params)`.
Only the script's `return` value enters the conversation — use it for the final answer
(print output is discarded; every call_tool MUST be awaited).

SAP-specific rules:
- After every state-changing call (set_field, press_button, send_key,
  execute_transaction, cell/tree writes), check the returned
  screen.active_window: if it is not "wnd[0]", a popup appeared — call
  sap_get_popup_window and handle it before continuing.
- Read large tables in pages: loop sap_read_table with start_row until
  total_rows is reached (ALV) or has_more is false (TableControl, with
  start_row=next_start_row); aggregate locally and return only the aggregate.
- Never call sap_screenshot inside a script: an image result is unusable in
  the sandbox, and in code mode it is not in the tool list either. Describe
  the screen with sap_get_screen_elements or sap_get_popup_window; for a
  picture the user needs a server without --code-mode.
- Sandbox limits: plain async code only; no classes; imports restricted to
  sys, os, typing, asyncio, re, datetime, json.
"""


def _build_code_mode_transform():
    """Construct the CodeMode transform with SAP-tuned settings.

    Kept as a separate function so tests can attach the identical transform
    to a test server. Imports lazily: fastmcp's code-mode extra
    (pydantic-monty) is an optional dependency group.
    """
    from fastmcp.experimental.transforms.code_mode import (
        CodeMode,
        GetSchemas,
        GetTags,
        MontySandboxProvider,
        Search,
    )

    return CodeMode(
        sandbox_provider=MontySandboxProvider(
            # Defaults (30 s / 50 calls) are too tight for table pagination
            # loops over slow SAP screens.
            limits={"max_feed_duration_secs": 120, "max_memory": 100_000_000},
        ),
        discovery_tools=[GetTags(), Search(default_detail="detailed"), GetSchemas()],
        max_tool_calls=200,
        execute_description=_CODE_MODE_EXECUTE_DESCRIPTION,
    )


# ===========================================================================
# Main entry point
# ===========================================================================

def _object_tree_settings() -> dict:
    """The GetObjectTree switch and trace file, as read from the environment.

    Raises ValueError for an unknown site in MCP_SAP_GUI_DISABLE_OBJECT_TREE
    or a MCP_SAP_GUI_TRACE_FILE that cannot be opened for appending.
    """
    disabled = object_tree_disabled_sites()
    trace_file = os.environ.get(OBJECT_TREE_TRACE_ENV, "").strip() or None
    if trace_file:
        try:
            with open(trace_file, "a", encoding="utf-8"):
                pass
        except OSError as exc:
            raise ValueError(
                f"{OBJECT_TREE_TRACE_ENV}: cannot write {trace_file}: {exc}"
            ) from exc
    return {"disabled_sites": sorted(disabled), "trace_file": trace_file}


def http_guard_kwargs(allowed_hosts=(), allowed_origins=()) -> dict:
    """Host and Origin checks for the HTTP transport (DNS rebinding).

    FastMCP leaves its own guard off by default and turns the MCP SDK's off,
    so a web page could point its own name at 127.0.0.1 and use this server
    as an MCP client: read the bound SAP session, drive it, and answer the
    confirmation prompts itself. Strict mode: the Host header must be
    localhost, 127.0.0.1, ::1, the bound address or an allowed host (else
    421), and a browser's Origin must be this server's own or an allowed
    origin (else 403). MCP clients send no Origin and pass.
    """
    return {
        "host_origin_protection": True,
        "allowed_hosts": list(allowed_hosts) or None,
        "allowed_origins": list(allowed_origins) or None,
    }


def main():
    """Main entry point."""
    import argparse
    global config

    # Load .env file (SAP_USER, SAP_PASSWORD, SAP_CLIENT, SAP_LANGUAGE)
    load_dotenv()

    parser = argparse.ArgumentParser(description="MCP Server for SAP GUI")
    parser.add_argument("--read-only", action="store_true",
                        help="Run in read-only mode (no write operations)")
    parser.add_argument("--allowed-transactions", nargs="*",
                        help="Whitelist of allowed transaction codes")
    parser.add_argument("--policy-preset", choices=sorted(PRESETS),
                        help="Transaction policy preset: 'default' blocks "
                             "basis, security and development transactions; "
                             "'abap-dev' additionally allows SA38, SE11 and "
                             "SE80; 'strict' blocks everything that the "
                             "policy file does not allow (default: the "
                             "preset named in the policy file, else 'default')")
    parser.add_argument("--policy-file", metavar="FILE",
                        help="JSON transaction policy (keys: preset, block, "
                             "allow; glob patterns such as SU*). Also read "
                             f"from ${POLICY_FILE_ENV}, else from "
                             "the per-user policy.json if it exists. Keep it "
                             "outside the agent's workspace")
    parser.add_argument("--transport", choices=["stdio", "http"],
                        default="stdio",
                        help="Transport mode (default: stdio)")
    parser.add_argument("--host", default="127.0.0.1",
                        help="HTTP bind address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000,
                        help="HTTP port (default: 8000)")
    parser.add_argument("--allowed-host", action="append", default=[],
                        metavar="HOST",
                        help="HTTP: a further name clients may use in the Host "
                             "header, e.g. this machine's name when bound to "
                             "0.0.0.0 (repeatable; localhost and 127.0.0.1 "
                             "are always allowed)")
    parser.add_argument("--allowed-origin", action="append", default=[],
                        metavar="ORIGIN",
                        help="HTTP: a browser origin allowed to call the "
                             "server, e.g. https://tools.example (repeatable)")
    parser.add_argument("--profile", choices=["exploration", "operator", "full"],
                        default="full",
                        help="Default policy profile (default: full)")
    parser.add_argument("--confirm", nargs="+", metavar="POINT",
                        choices=list(SETTABLE_POINTS), default=[],
                        help="Require blocking user confirmation for these "
                             "operation categories in every session "
                             f"(choices: {', '.join(SETTABLE_POINTS)}). "
                             "Sessions can add points but never remove these")
    parser.add_argument("--detach-on-exit", action="store_true",
                        help="On shutdown, detach from every SAP session and "
                             "close none, not even sessions this server "
                             "opened with sap_connect")
    parser.add_argument("--strict-errors", action="store_true",
                        help="Return a failed tool result (an 'error' key, "
                             "or a batch with fields that were not set) as "
                             "an MCP error (isError true), keeping its "
                             "structured content. Also enabled by "
                             f"${STRICT_ERRORS_ENV}=1. Under --code-mode a "
                             "script's call_tool still returns the result "
                             "dict and does not raise: scripts check "
                             "'error' themselves")
    parser.add_argument("--audit-log", metavar="FILE",
                        help="Write audit log to FILE (JSON lines)")
    parser.add_argument("--code-mode", action="store_true",
                        help="EXPERIMENTAL: replace the tool catalog with "
                             "search/get_schema/tags/execute meta-tools; agents "
                             "script SAP flows in a sandbox (requires the "
                             "'code-mode' extra)")
    parser.add_argument("--debug", action="store_true",
                        help="Enable debug logging")
    args = parser.parse_args()

    if args.debug:
        logging.basicConfig(level=logging.DEBUG)
    else:
        logging.basicConfig(level=logging.INFO)

    # Set up audit log file if requested
    if args.audit_log:
        audit_logger = logging.getLogger("mcp_sap_gui.audit")
        handler = logging.FileHandler(args.audit_log, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(message)s"))
        audit_logger.addHandler(handler)
        audit_logger.setLevel(logging.INFO)
        logger.info("Audit log: %s", args.audit_log)

    # Fail closed: a policy that cannot be read stops the server instead of
    # silently falling back to a more permissive default.
    try:
        policy = load_policy(
            _normalize_transaction_code,
            preset=args.policy_preset,
            policy_file=resolve_policy_file(args.policy_file),
        )
    except PolicyError as exc:
        parser.error(f"transaction policy: {exc}")

    # Same for the GetObjectTree switch: a mistyped site name would leave on
    # the very call it was meant to turn off.
    try:
        object_tree = _object_tree_settings()
    except ValueError as exc:
        parser.error(str(exc))

    config = ServerConfig(
        read_only=args.read_only,
        allowed_transactions=args.allowed_transactions,
        blocked_transactions=policy.block,
        allowed_exceptions=policy.allow,
        policy_preset=policy.preset,
        policy_source=policy.source,
        policy_file_sha256=policy.file_sha256,
        profile=args.profile,
        confirmation_floor=list(args.confirm or []),
        detach_on_exit=args.detach_on_exit,
        strict_errors=args.strict_errors or strict_errors_from_env(os.environ),
    )
    if config.strict_errors:
        logger.info("Strict errors: failed results are returned with isError")

    # The effective policy goes to the log and, as its own event, to the audit
    # log: a changed policy file is then visible after the fact.
    logger.info("Transaction policy: preset '%s' from %s (%d block, %d allow)",
                policy.preset, policy.source, len(policy.block), len(policy.allow))
    logging.getLogger("mcp_sap_gui.audit").info(
        json.dumps({"event": "policy", **config.policy.describe()})
    )
    if object_tree["disabled_sites"] or object_tree["trace_file"]:
        logger.info("GetObjectTree: disabled for %s (%s); trace file %s",
                    ", ".join(object_tree["disabled_sites"]) or "no site",
                    OBJECT_TREE_DISABLE_ENV, object_tree["trace_file"] or "off")
        logging.getLogger("mcp_sap_gui.audit").info(
            json.dumps({"event": "object_tree", **object_tree})
        )

    if config.confirmation_floor:
        logger.info("Confirmation floor: %s (plus always-on '%s')",
                    ", ".join(config.confirmation_floor), SAVE_POINT)

    # Apply server-level policy profile (hides tools globally)
    if args.profile != "full":
        allowed_tags = _PROFILES[args.profile]
        all_tags = {"read", "write", "destructive"}
        for tag in all_tags - allowed_tags:
            mcp.disable(tags={tag})
        logger.info("Server profile: %s (enabled tags: %s)",
                     args.profile, ", ".join(sorted(allowed_tags)))

    if args.code_mode:
        try:
            import pydantic_monty  # noqa: F401  # fail fast, not on first execute
        except ImportError:
            parser.error(
                "--code-mode requires the Monty sandbox. Install the extra: "
                "uv sync --extra code-mode  (or: pip install 'mcp-sap-gui[code-mode]')"
            )
        mcp.add_transform(_build_code_mode_transform())
        logger.info("Code mode: tool catalog replaced with meta-tools "
                    "(search/get_schema/tags/execute)")

    if args.transport == "http":
        logger.info("Starting HTTP transport on %s:%d", args.host, args.port)
        if args.host not in ("127.0.0.1", "localhost", "::1") and not args.allowed_host:
            logger.warning(
                "HTTP is bound to %s, but only requests addressed to "
                "localhost or 127.0.0.1 are accepted. Pass --allowed-host "
                "with the name clients use for this machine.", args.host,
            )
        mcp.run(transport="http", host=args.host, port=args.port,
                **http_guard_kwargs(args.allowed_host, args.allowed_origin))
    else:
        mcp.run()


if __name__ == "__main__":
    main()

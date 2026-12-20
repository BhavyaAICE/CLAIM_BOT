"""
Ticket Claimer — Multi-Account Apple Liquid Glass Mobile UI
Supports multiple Discord tokens with independent start/stop controls,
username identification, and per-token server configuration.
"""

import os
import sys
import logging
import threading

os.environ["KIVY_LOG_LEVEL"] = "warning"

from kivy.config import Config
Config.set("kivy", "log_level", "warning")
Config.set("kivy", "window_icon", "")
Config.set("graphics", "width", "412")
Config.set("graphics", "height", "760")

# Silence noisy library DEBUG/INFO logs (asyncio, PIL, aiohttp)
logging.getLogger().setLevel(logging.WARNING)
for _noisy in ("asyncio", "PIL", "aiohttp"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

from kivy.animation import Animation
from kivy.app import App
from kivy.clock import Clock
from kivy.graphics import Color, Line, RoundedRectangle
from kivy.metrics import dp
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.floatlayout import FloatLayout
from kivy.uix.label import Label
from kivy.uix.screenmanager import FadeTransition, Screen, ScreenManager
from kivy.uix.scrollview import ScrollView
from kivy.uix.widget import Widget
from kivy.utils import platform

from app.services import bot_engine, notifier, service_bridge
from app.ui.liquid_glass import (
    AmbientBackground,
    CompactServerRow,
    GlassButton,
    GlassCard,
    GlassChip,
    GlassIconButton,
    GlassInput,
    GlassPillDock,
    SvgIcon,
)
from app.utils import config_manager as cfg


def _make_label(
    text: str = "",
    font_size: float = 14,
    bold: bool = False,
    color=(0.96, 0.98, 1.0, 1.0),
    halign: str = "left",
    height: float | None = None,
) -> Label:
    """Create an auto-wrapping Label."""
    lbl = Label(
        text=text,
        font_size=dp(font_size),
        bold=bold,
        color=color,
        halign=halign,
        valign="middle",
        size_hint_y=None,
    )
    if height is not None:
        lbl.height = dp(height)
    else:
        lbl.bind(
            width=lambda w, width: setattr(w, "text_size", (max(10, width), None)),
            texture_size=lambda w, ts: setattr(w, "height", ts[1] + dp(4)),
        )
    if halign != "center":
        lbl.bind(width=lambda w, width: setattr(w, "text_size", (max(10, width), None)))
    return lbl


def _section_header(icon_name: str, title: str, accent_hex: str = "#60A5FA") -> BoxLayout:
    """Create a card header row with a crisp SVG icon and bold title."""
    row = BoxLayout(
        orientation="horizontal",
        size_hint_y=None,
        height=dp(28),
        spacing=dp(10),
    )
    icon_box = BoxLayout(
        size_hint=(None, None),
        size=(dp(28), dp(28)),
        padding=dp(5),
        pos_hint={"center_y": 0.5},
    )
    with icon_box.canvas.before:
        Color(1, 1, 1, 0.10)
        bg = RoundedRectangle(pos=icon_box.pos, size=icon_box.size, radius=[dp(9)])
    icon_box.bind(
        pos=lambda w, p: setattr(bg, "pos", p),
        size=lambda w, s: setattr(bg, "size", s),
    )
    icon_box.add_widget(SvgIcon(icon_name=icon_name, icon_color=accent_hex))

    lbl = Label(
        text=title,
        font_size=dp(16),
        bold=True,
        color=(0.97, 0.98, 1.0, 0.98),
        halign="left",
        valign="middle",
    )
    lbl.bind(size=lambda w, s: setattr(w, "text_size", (s[0], None)))

    row.add_widget(icon_box)
    row.add_widget(lbl)
    return row


class _StatusPill(BoxLayout):
    """Translucent Liquid Glass status pill in the top header."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.orientation = "horizontal"
        self.size_hint = (None, None)
        self.size = (dp(116), dp(34))
        self.padding = (dp(12), dp(6))
        self.spacing = dp(7)
        self.pos_hint = {"center_y": 0.5}

        with self.canvas.before:
            self._bg_col = Color(0.94, 0.27, 0.35, 0.18)
            self._bg = RoundedRectangle(pos=self.pos, size=self.size, radius=[dp(17)])
            self._rim_col = Color(0.98, 0.45, 0.52, 0.45)
            self._rim = Line(rounded_rectangle=(self.x, self.y, self.width, self.height, dp(17)), width=1.0)

        self._dot_wrap = Widget(size_hint=(None, None), size=(dp(8), dp(8)), pos_hint={"center_y": 0.5})
        with self._dot_wrap.canvas:
            self._dot_col = Color(0.98, 0.38, 0.44, 1.0)
            self._dot = RoundedRectangle(pos=self._dot_wrap.pos, size=self._dot_wrap.size, radius=[dp(4)])
        self._dot_wrap.bind(
            pos=lambda w, p: setattr(self._dot, "pos", p),
            size=lambda w, s: setattr(self._dot, "size", s),
        )

        self._label = Label(
            text="Offline",
            font_size=dp(12),
            bold=True,
            color=(0.99, 0.80, 0.82, 1),
            halign="left",
            valign="middle",
        )
        self._label.bind(size=lambda w, s: setattr(w, "text_size", (s[0], None)))

        self.add_widget(self._dot_wrap)
        self.add_widget(self._label)
        self.bind(pos=self._sync, size=self._sync)

    def _sync(self, *_):
        self._bg.pos = self.pos
        self._bg.size = self.size
        self._rim.rounded_rectangle = (self.x, self.y, self.width, self.height, dp(17))

    def set_status(self, mode: str, text: str):
        if mode == "online":
            self._bg_col.rgba = (0.09, 0.72, 0.45, 0.22)
            self._rim_col.rgba = (0.30, 0.90, 0.62, 0.50)
            self._dot_col.rgba = (0.24, 0.92, 0.56, 1.0)
            self._label.color = (0.82, 0.99, 0.90, 1.0)
        elif mode == "connecting":
            self._bg_col.rgba = (0.96, 0.65, 0.14, 0.20)
            self._rim_col.rgba = (0.99, 0.78, 0.35, 0.48)
            self._dot_col.rgba = (0.99, 0.78, 0.28, 1.0)
            self._label.color = (1.0, 0.92, 0.72, 1.0)
        else:
            self._bg_col.rgba = (0.94, 0.27, 0.35, 0.18)
            self._rim_col.rgba = (0.98, 0.45, 0.52, 0.42)
            self._dot_col.rgba = (0.98, 0.38, 0.44, 1.0)
            self._label.color = (0.99, 0.80, 0.82, 1.0)
        self._label.text = text
        self.width = max(dp(92), dp(36 + len(text) * 7.2))


class TicketClaimerApp(App):
    _current_tab = "home"
    _selected_account_id = ""
    _detail_account_id = ""
    _detail_server_id = ""
    _last_accounts_key = None
    _last_pills_key = None
    _last_servers_key = None
    _last_saved_accounts_key = None
    _last_claims_key = None
    _last_seen_claimed_count = 0
    _server_search_query = ""
    _show_all_servers = False
    _search_ev = None
    _event_refresh_ev = None
    _poll_in_flight = False
    _latest_snapshot = None
    _snapshot_seq = 0
    _applied_seq = 0

    def build(self):
        self.title = "Ticket Claimer"
        cfg.load()
        accounts = cfg.get_accounts()
        if accounts:
            self._selected_account_id = accounts[0]["id"]

        root = FloatLayout()
        root.add_widget(AmbientBackground())

        shell = BoxLayout(orientation="vertical")

        # ── Floating Translucent Header ──────────────────────────────────
        header_wrap = BoxLayout(
            size_hint_y=None,
            height=dp(70),
            padding=(dp(16), dp(12), dp(16), dp(6)),
        )
        header_card = GlassCard(
            orientation="horizontal",
            radius=dp(22),
            padding=(dp(14), dp(8)),
            spacing=dp(10),
            tint_color=[1, 1, 1, 0.08],
            border_color=[1, 1, 1, 0.20],
            highlight_alpha=0.07,
        )
        logo = SvgIcon(
            icon_name="logo_ticket",
            preserve_colors=True,
            size_hint=(None, None),
            size=(dp(26), dp(26)),
            pos_hint={"center_y": 0.5},
        )
        title_lbl = Label(
            text="Ticket Claimer",
            font_size=dp(18),
            bold=True,
            color=(0.98, 0.99, 1.0, 1.0),
            halign="left",
            valign="middle",
        )
        title_lbl.bind(size=lambda w, s: setattr(w, "text_size", (s[0], None)))
        self.status_pill = _StatusPill()

        header_card.add_widget(logo)
        header_card.add_widget(title_lbl)
        header_card.add_widget(self.status_pill)
        header_wrap.add_widget(header_card)
        shell.add_widget(header_wrap)

        # ── Screen Manager ───────────────────────────────────────────────
        self.sm = ScreenManager(transition=FadeTransition(duration=0.16))
        self.sm.add_widget(self._build_home_screen())
        self.sm.add_widget(self._build_servers_screen())
        self.sm.add_widget(self._build_server_detail_screen())
        self.sm.add_widget(self._build_settings_screen())
        shell.add_widget(self.sm)

        root.add_widget(shell)

        # ── Floating iOS 26 Liquid Glass Pill Dock ───────────────────────
        dock_wrap = FloatLayout(size_hint=(1, None), height=dp(84), pos_hint={"x": 0, "y": 0})
        self.dock = GlassPillDock(
            on_tab_change=self.switch_tab,
            size_hint=(1, None),
            height=dp(64),
            pos_hint={"x": 0, "y": 0},
        )
        dock_container = BoxLayout(
            size_hint=(1, None),
            height=dp(84),
            padding=(dp(18), dp(12), dp(18), dp(10)),
            pos_hint={"x": 0, "y": 0},
        )
        dock_container.add_widget(self.dock)
        dock_wrap.add_widget(dock_container)
        root.add_widget(dock_wrap)

        # ── Floating In-App Notification Banner ──────────────────────────
        self.banner_card = GlassCard(
            orientation="horizontal",
            size_hint=(None, None),
            height=dp(62),
            padding=(dp(14), dp(10)),
            spacing=dp(10),
            radius=dp(20),
            tint_color=[0.08, 0.22, 0.18, 0.92],
            border_color=[0.34, 0.92, 0.64, 0.65],
            highlight_alpha=0.14,
            opacity=0,
        )
        self.banner_card.add_widget(
            SvgIcon(
                icon_name="bell",
                icon_color="#34D399",
                size_hint=(None, None),
                size=(dp(20), dp(20)),
                pos_hint={"center_y": 0.5},
            )
        )
        banner_col = BoxLayout(orientation="vertical", spacing=dp(2))
        self.banner_title = _make_label("", font_size=13.5, bold=True, color=(1, 1, 1, 1), height=18)
        self.banner_body = _make_label("", font_size=11.5, color=(0.78, 0.95, 0.88, 0.95), height=16)
        banner_col.add_widget(self.banner_title)
        banner_col.add_widget(self.banner_body)
        self.banner_card.add_widget(banner_col)

        def _sync_banner_width(w, size):
            self.banner_card.width = max(dp(200), size[0] - dp(32))
            self.banner_card.x = dp(16)
            if self.banner_card.opacity == 0:
                self.banner_card.y = size[1] + dp(12)

        root.bind(size=_sync_banner_width)
        self._root_widget = root
        self._banner_hide_ev = None
        root.add_widget(self.banner_card)

        return root

    # ── Screen Builders ──────────────────────────────────────────────────

    def _build_home_screen(self) -> Screen:
        screen = Screen(name="home")
        scroll = ScrollView(do_scroll_x=False, bar_width=dp(3))
        body = BoxLayout(
            orientation="vertical",
            size_hint_y=None,
            padding=(dp(16), dp(8), dp(16), dp(100)),
            spacing=dp(14),
        )
        body.bind(minimum_height=body.setter("height"))

        # Accounts / Instances Control Card
        accounts_card = GlassCard(
            orientation="vertical",
            size_hint_y=None,
            padding=dp(18),
            spacing=dp(12),
            tint_color=[1, 1, 1, 0.09],
            border_color=[1, 1, 1, 0.24],
        )
        accounts_card.bind(minimum_height=accounts_card.setter("height"))

        top_bar = BoxLayout(orientation="horizontal", size_hint_y=None, height=dp(34), spacing=dp(8))
        top_bar.add_widget(_section_header("user", "Bot Accounts", "#60A5FA"))
        self.start_all_btn = GlassButton(
            text="Start All",
            icon_name="play",
            variant="prominent",
            font_size=dp(12.5),
            size_hint=(None, None),
            size=(dp(112), dp(34)),
        )
        self.start_all_btn.bind(on_release=lambda *_: self.toggle_all_bots())
        top_bar.add_widget(self.start_all_btn)
        accounts_card.add_widget(top_bar)

        self.home_accounts_list = BoxLayout(orientation="vertical", size_hint_y=None, spacing=dp(10))
        self.home_accounts_list.bind(minimum_height=self.home_accounts_list.setter("height"))
        accounts_card.add_widget(self.home_accounts_list)
        body.add_widget(accounts_card)

        # Stats Row (2 Glass Tiles)
        stats_row = BoxLayout(
            orientation="horizontal",
            size_hint_y=None,
            height=dp(112),
            spacing=dp(12),
        )

        claimed_tile = GlassCard(
            orientation="vertical",
            padding=dp(16),
            spacing=dp(4),
            tint_color=[0.10, 0.75, 0.48, 0.12],
            border_color=[0.34, 0.90, 0.65, 0.28],
        )
        claimed_head = BoxLayout(orientation="horizontal", size_hint_y=None, height=dp(22), spacing=dp(6))
        claimed_head.add_widget(SvgIcon(icon_name="ticket", icon_color="#34D399", size_hint=(None, None), size=(dp(16), dp(16)), pos_hint={"center_y": 0.5}))
        claimed_head.add_widget(_make_label("Claimed", font_size=13, bold=True, color=(0.75, 0.96, 0.86, 0.95), height=22))
        self.total_claimed_label = Label(
            text="0",
            font_size=dp(30),
            bold=True,
            color=(1, 1, 1, 1),
            halign="left",
            valign="middle",
        )
        self.total_claimed_label.bind(size=lambda w, s: setattr(w, "text_size", (s[0], None)))
        claimed_tile.add_widget(claimed_head)
        claimed_tile.add_widget(self.total_claimed_label)

        online_tile = GlassCard(
            orientation="vertical",
            padding=dp(16),
            spacing=dp(4),
            tint_color=[0.24, 0.55, 0.98, 0.12],
            border_color=[0.48, 0.74, 1.0, 0.28],
        )
        online_head = BoxLayout(orientation="horizontal", size_hint_y=None, height=dp(22), spacing=dp(6))
        online_head.add_widget(SvgIcon(icon_name="bolt", icon_color="#60A5FA", size_hint=(None, None), size=(dp(16), dp(16)), pos_hint={"center_y": 0.5}))
        online_head.add_widget(_make_label("Online Bots", font_size=13, bold=True, color=(0.80, 0.90, 1.0, 0.95), height=22))
        self.online_count_label = Label(
            text="0 / 0",
            font_size=dp(30),
            bold=True,
            color=(1, 1, 1, 1),
            halign="left",
            valign="middle",
        )
        self.online_count_label.bind(size=lambda w, s: setattr(w, "text_size", (s[0], None)))
        online_tile.add_widget(online_head)
        online_tile.add_widget(self.online_count_label)

        stats_row.add_widget(claimed_tile)
        stats_row.add_widget(online_tile)
        body.add_widget(stats_row)

        # Recent Claims Card
        claims_card = GlassCard(
            orientation="vertical",
            size_hint_y=None,
            padding=dp(18),
            spacing=dp(10),
        )
        claims_card.bind(minimum_height=claims_card.setter("height"))
        claims_card.add_widget(_section_header("ticket", "Recent Claims", "#34D399"))

        self.no_claims_label = _make_label(
            "No tickets claimed yet. Waiting for new tickets...",
            font_size=13,
            color=(0.60, 0.68, 0.80, 0.90),
        )
        self.claims_list = BoxLayout(orientation="vertical", size_hint_y=None, spacing=dp(8))
        self.claims_list.bind(minimum_height=self.claims_list.setter("height"))

        claims_card.add_widget(self.no_claims_label)
        claims_card.add_widget(self.claims_list)
        body.add_widget(claims_card)

        scroll.add_widget(body)
        screen.add_widget(scroll)
        return screen

    def _build_servers_screen(self) -> Screen:
        screen = Screen(name="servers")
        layout = BoxLayout(orientation="vertical")

        # Pinned Account Selector + Search Header
        top_box = BoxLayout(
            orientation="vertical",
            size_hint_y=None,
            padding=(dp(16), dp(8), dp(16), dp(10)),
            spacing=dp(10),
        )
        top_box.bind(minimum_height=top_box.setter("height"))
        top_box.add_widget(_make_label("Server Configuration", font_size=20, bold=True, color=(1, 1, 1, 1)))

        # Horizontal Account Selector Pills
        acct_scroll = ScrollView(
            size_hint_y=None,
            height=dp(42),
            do_scroll_y=False,
            do_scroll_x=True,
            bar_width=0,
        )
        self.account_pills_row = BoxLayout(
            orientation="horizontal",
            size_hint=(None, 1),
            spacing=dp(8),
        )
        self.account_pills_row.bind(minimum_width=self.account_pills_row.setter("width"))
        acct_scroll.add_widget(self.account_pills_row)
        top_box.add_widget(acct_scroll)

        search_row = BoxLayout(
            orientation="horizontal",
            size_hint_y=None,
            height=dp(48),
            spacing=dp(8),
        )
        self.server_search_input = GlassInput(
            hint_text="Search servers by name or ID...",
            icon_name="search",
            on_text_cb=self.on_server_search,
            on_validate_cb=self.on_server_search_validate,
        )
        clear_btn = GlassIconButton(
            icon_name="close",
            icon_color="#CBD5E1",
            size_hint=(None, None),
            size=(dp(48), dp(48)),
            padding=dp(14),
        )
        clear_btn.bind(on_release=lambda *_: self.clear_server_search())
        search_row.add_widget(self.server_search_input)
        search_row.add_widget(clear_btn)
        top_box.add_widget(search_row)
        layout.add_widget(top_box)

        # Scrollable Server Cards
        self.servers_scroll = ScrollView(do_scroll_x=False, bar_width=dp(3))
        scroll_inner = BoxLayout(
            orientation="vertical",
            size_hint_y=None,
            padding=(dp(16), dp(4), dp(16), dp(100)),
            spacing=dp(10),
        )
        scroll_inner.bind(minimum_height=scroll_inner.setter("height"))

        self.servers_list = BoxLayout(orientation="vertical", size_hint_y=None, spacing=dp(10))
        self.servers_list.bind(minimum_height=self.servers_list.setter("height"))
        scroll_inner.add_widget(self.servers_list)

        self.servers_scroll.add_widget(scroll_inner)
        layout.add_widget(self.servers_scroll)
        screen.add_widget(layout)
        return screen

    def _build_server_detail_screen(self) -> Screen:
        screen = Screen(name="server_detail")
        scroll = ScrollView(do_scroll_x=False, bar_width=dp(3))
        body = BoxLayout(
            orientation="vertical",
            size_hint_y=None,
            padding=(dp(16), dp(8), dp(16), dp(100)),
            spacing=dp(14),
        )
        body.bind(minimum_height=body.setter("height"))

        back_row = BoxLayout(orientation="horizontal", size_hint_y=None, height=dp(44), spacing=dp(12))
        back_btn = GlassButton(
            text="Servers",
            icon_name="back",
            variant="glass",
            size_hint=(None, None),
            size=(dp(116), dp(42)),
        )
        back_btn.bind(on_release=lambda *_: self.go_back_to_servers())

        title_col = BoxLayout(orientation="vertical", spacing=dp(1))
        self.detail_server_name = Label(
            text="Server",
            font_size=dp(17.5),
            bold=True,
            color=(1, 1, 1, 1),
            halign="left",
            valign="middle",
            shorten=True,
            shorten_from="right",
        )
        self.detail_server_name.bind(size=lambda w, s: setattr(w, "text_size", (s[0], None)))
        self.detail_account_badge = _make_label("", font_size=12, color=(0.55, 0.78, 1.0, 0.95), height=16)
        title_col.add_widget(self.detail_server_name)
        title_col.add_widget(self.detail_account_badge)

        back_row.add_widget(back_btn)
        back_row.add_widget(title_col)
        body.add_widget(back_row)

        # Auto-Claim Power Card
        power_card = GlassCard(
            orientation="horizontal",
            size_hint_y=None,
            height=dp(74),
            padding=(dp(16), dp(12)),
            spacing=dp(12),
        )
        self.detail_power_icon = SvgIcon(
            icon_name="power",
            icon_color="#34D399",
            size_hint=(None, None),
            size=(dp(22), dp(22)),
            pos_hint={"center_y": 0.5},
        )
        power_text_col = BoxLayout(orientation="vertical", spacing=dp(2))
        self.detail_enabled_label = _make_label("Auto-Claim: OFF", font_size=15, bold=True, color=(1, 1, 1, 1), height=22)
        power_sub = _make_label("Toggle claiming for this token & server", font_size=12, color=(0.64, 0.72, 0.84, 0.9), height=18)
        power_text_col.add_widget(self.detail_enabled_label)
        power_text_col.add_widget(power_sub)

        self.detail_toggle_btn = GlassButton(
            text="Enable",
            variant="success",
            size_hint=(None, None),
            size=(dp(106), dp(42)),
            pos_hint={"center_y": 0.5},
        )
        self.detail_toggle_btn.bind(on_release=lambda *_: self.toggle_current_server())

        power_card.add_widget(self.detail_power_icon)
        power_card.add_widget(power_text_col)
        power_card.add_widget(self.detail_toggle_btn)
        body.add_widget(power_card)

        # Claim Mode Card (Button Click vs Command ,c)
        mode_card = GlassCard(orientation="vertical", size_hint_y=None, padding=dp(16), spacing=dp(10))
        mode_card.bind(minimum_height=mode_card.setter("height"))
        mode_card.add_widget(_section_header("bolt", "Claim Mode", "#38BDF8"))
        mode_card.add_widget(
            _make_label(
                "Button Click clicks the Claim button. Command mode sends your command (default ,c) as fast as possible — ideal when buttons are disabled.",
                font_size=12.5,
                color=(0.64, 0.72, 0.84, 0.92),
            )
        )
        mode_btns = BoxLayout(orientation="horizontal", size_hint_y=None, height=dp(42), spacing=dp(8))
        self.mode_button_btn = GlassButton(
            text="Button Click",
            icon_name="bolt",
            variant="prominent",
            font_size=dp(12.5),
        )
        self.mode_button_btn.bind(on_release=lambda *_: self.set_server_claim_mode("button"))
        self.mode_command_btn = GlassButton(
            text="Command (,c)",
            icon_name="tag",
            variant="glass",
            font_size=dp(12.5),
        )
        self.mode_command_btn.bind(on_release=lambda *_: self.set_server_claim_mode("command"))
        mode_btns.add_widget(self.mode_button_btn)
        mode_btns.add_widget(self.mode_command_btn)
        mode_card.add_widget(mode_btns)

        cmd_row = BoxLayout(orientation="horizontal", size_hint_y=None, height=dp(48), spacing=dp(8))
        self.claim_command_input = GlassInput(hint_text="Claim command (default: ,c)", icon_name="tag")
        save_cmd_btn = GlassButton(
            text="Save",
            icon_name="check",
            variant="glass",
            size_hint=(None, None),
            size=(dp(92), dp(48)),
        )
        save_cmd_btn.bind(on_release=lambda *_: self.save_server_claim_command())
        cmd_row.add_widget(self.claim_command_input)
        cmd_row.add_widget(save_cmd_btn)
        mode_card.add_widget(cmd_row)

        self.claim_mode_status = _make_label("", font_size=12, bold=True, color=(0.35, 0.94, 0.62, 1))
        mode_card.add_widget(self.claim_mode_status)
        body.add_widget(mode_card)

        # Prefixes Card
        prefix_card, self.prefix_input, self.prefixes_chips, self.prefix_error = self._build_filter_card(
            icon_name="tag",
            title="Channel Prefixes",
            desc="Claim tickets whose channel name starts with these prefixes. Empty matches all.",
            hint="e.g. purchase-",
            accent_hex="#60A5FA",
            on_add=self.add_prefix,
        )
        body.add_widget(prefix_card)

        # Ticket Amount Range (Min - Max) Card
        amt_card = GlassCard(orientation="vertical", size_hint_y=None, padding=dp(16), spacing=dp(10))
        amt_card.bind(minimum_height=amt_card.setter("height"))
        amt_card.add_widget(_section_header("bolt", "Ticket Amount Range (Min - Max)", "#F59E0B"))
        amt_card.add_widget(
            _make_label(
                "Only claim tickets whose deal/exchange amount falls between Min and Max. Leave 0 or empty for no limit.",
                font_size=12.5,
                color=(0.64, 0.72, 0.84, 0.92),
            )
        )
        amt_inputs_row = BoxLayout(orientation="horizontal", size_hint_y=None, height=dp(48), spacing=dp(8))
        self.min_amount_input = GlassInput(hint_text="Min (e.g. 50)", icon_name="bolt")
        self.max_amount_input = GlassInput(hint_text="Max (e.g. 500)", icon_name="bolt")
        amt_inputs_row.add_widget(self.min_amount_input)
        amt_inputs_row.add_widget(self.max_amount_input)
        save_amt_btn = GlassButton(
            text="Save Range",
            icon_name="check",
            variant="prominent",
            size_hint_y=None,
            height=dp(44),
        )
        save_amt_btn.bind(on_release=lambda *_: self.save_server_amount_range())
        amt_card.add_widget(amt_inputs_row)
        amt_card.add_widget(save_amt_btn)
        self.amount_range_status = _make_label("", font_size=12, bold=True, color=(0.35, 0.94, 0.62, 1))
        amt_card.add_widget(self.amount_range_status)
        body.add_widget(amt_card)

        # Tracked Users Card
        users_card, self.user_id_input, self.users_list_detail, self.user_error = self._build_filter_card(
            icon_name="user",
            title="Tracked Users",
            desc="Only claim tickets opened by these user IDs. Empty matches all.",
            hint="Paste User ID (17-22 digits)",
            accent_hex="#A78BFA",
            on_add=self.add_tracked_user,
        )
        body.add_widget(users_card)

        # Tracked Roles Card
        roles_card, self.role_id_input, self.roles_list_detail, self.role_error = self._build_filter_card(
            icon_name="shield",
            title="Tracked Roles",
            desc="Only claim tickets from users holding these role IDs. Empty matches all.",
            hint="Paste Role ID (17-22 digits)",
            accent_hex="#38BDF8",
            on_add=self.add_tracked_role,
        )
        body.add_widget(roles_card)

        # Per-Server Discord Channel Alert
        notif_ch_card = GlassCard(orientation="vertical", size_hint_y=None, padding=dp(16), spacing=dp(10))
        notif_ch_card.bind(minimum_height=notif_ch_card.setter("height"))
        notif_ch_card.add_widget(_section_header("bell", "Server Alert Channel (Optional)", "#34D399"))
        notif_ch_card.add_widget(
            _make_label(
                "Private Discord channel ID in this server to post claim alerts (0 to disable).",
                font_size=12.5,
                color=(0.64, 0.72, 0.84, 0.92),
            )
        )
        ch_row = BoxLayout(orientation="horizontal", size_hint_y=None, height=dp(48), spacing=dp(8))
        self.notif_channel_input = GlassInput(hint_text="Channel ID (e.g. 123456...)", icon_name="bell")
        save_ch_btn = GlassButton(
            text="Save",
            icon_name="check",
            variant="glass",
            size_hint=(None, None),
            size=(dp(92), dp(48)),
        )
        save_ch_btn.bind(on_release=lambda *_: self.save_server_notif_channel())
        ch_row.add_widget(self.notif_channel_input)
        ch_row.add_widget(save_ch_btn)
        notif_ch_card.add_widget(ch_row)
        self.notif_channel_status = _make_label("", font_size=12, bold=True, color=(0.35, 0.94, 0.62, 1))
        notif_ch_card.add_widget(self.notif_channel_status)
        body.add_widget(notif_ch_card)

        scroll.add_widget(body)
        screen.add_widget(scroll)
        return screen

    def _build_filter_card(self, icon_name: str, title: str, desc: str, hint: str, accent_hex: str, on_add):
        card = GlassCard(orientation="vertical", size_hint_y=None, padding=dp(16), spacing=dp(10))
        card.bind(minimum_height=card.setter("height"))
        card.add_widget(_section_header(icon_name, title, accent_hex))
        card.add_widget(_make_label(desc, font_size=12.5, color=(0.64, 0.72, 0.84, 0.92)))

        input_row = BoxLayout(orientation="horizontal", size_hint_y=None, height=dp(48), spacing=dp(8))
        field = GlassInput(hint_text=hint, icon_name=icon_name)
        add_btn = GlassButton(
            text="Add",
            icon_name="plus",
            variant="prominent",
            size_hint=(None, None),
            size=(dp(92), dp(48)),
        )
        add_btn.bind(on_release=lambda *_: on_add())
        input_row.add_widget(field)
        input_row.add_widget(add_btn)
        card.add_widget(input_row)

        err_lbl = _make_label("", font_size=12, bold=True, color=(0.98, 0.45, 0.50, 1))
        card.add_widget(err_lbl)

        chips = BoxLayout(orientation="vertical", size_hint_y=None, spacing=dp(6))
        chips.bind(minimum_height=chips.setter("height"))
        card.add_widget(chips)

        return card, field, chips, err_lbl

    def _build_settings_screen(self) -> Screen:
        screen = Screen(name="settings")
        scroll = ScrollView(do_scroll_x=False, bar_width=dp(3))
        body = BoxLayout(
            orientation="vertical",
            size_hint_y=None,
            padding=(dp(16), dp(8), dp(16), dp(100)),
            spacing=dp(14),
        )
        body.bind(minimum_height=body.setter("height"))
        body.add_widget(_make_label("Settings", font_size=20, bold=True, color=(1, 1, 1, 1)))

        # Add Discord Token Card
        token_card = GlassCard(orientation="vertical", size_hint_y=None, padding=dp(18), spacing=dp(10))
        token_card.bind(minimum_height=token_card.setter("height"))
        token_card.add_widget(_section_header("key", "Add Discord Account", "#60A5FA"))
        token_card.add_widget(_make_label("Add one or more user tokens. Each runs independently and shows its @username once connected.", font_size=12.5, color=(0.64, 0.72, 0.84, 0.92)))

        self.token_input = GlassInput(
            hint_text="Paste Discord user token",
            icon_name="key",
            password=True,
        )
        add_token_btn = GlassButton(
            text="Add Account",
            icon_name="plus",
            variant="prominent",
            size_hint_y=None,
            height=dp(46),
        )
        add_token_btn.bind(on_release=lambda *_: self.add_token_account())
        self.token_status = _make_label("", font_size=12.5, bold=True, color=(0.35, 0.94, 0.62, 1))

        token_card.add_widget(self.token_input)
        token_card.add_widget(add_token_btn)
        token_card.add_widget(self.token_status)
        body.add_widget(token_card)

        # Saved Accounts Card
        saved_card = GlassCard(orientation="vertical", size_hint_y=None, padding=dp(18), spacing=dp(10))
        saved_card.bind(minimum_height=saved_card.setter("height"))
        saved_card.add_widget(_section_header("user", "Saved Accounts", "#A78BFA"))
        self.saved_accounts_list = BoxLayout(orientation="vertical", size_hint_y=None, spacing=dp(8))
        self.saved_accounts_list.bind(minimum_height=self.saved_accounts_list.setter("height"))
        saved_card.add_widget(self.saved_accounts_list)
        body.add_widget(saved_card)

        # Claim Settings Card
        claim_card = GlassCard(orientation="vertical", size_hint_y=None, padding=dp(18), spacing=dp(10))
        claim_card.bind(minimum_height=claim_card.setter("height"))
        claim_card.add_widget(_section_header("bolt", "Claim Button Keyword", "#34D399"))
        claim_card.add_widget(_make_label("Word to match on ticket buttons (emojis are stripped automatically).", font_size=12.5, color=(0.64, 0.72, 0.84, 0.92)))

        self.claim_keyword_input = GlassInput(
            hint_text="e.g. claim",
            text=", ".join(cfg.get_claim_keywords()),
            icon_name="bolt",
        )
        save_kw_btn = GlassButton(
            text="Save Keyword",
            icon_name="check",
            variant="glass",
            size_hint_y=None,
            height=dp(44),
        )
        save_kw_btn.bind(on_release=lambda *_: self.save_claim_keyword())
        self.keyword_status = _make_label("", font_size=12.5, bold=True, color=(0.35, 0.94, 0.62, 1))

        claim_card.add_widget(self.claim_keyword_input)
        claim_card.add_widget(save_kw_btn)
        claim_card.add_widget(self.keyword_status)
        body.add_widget(claim_card)

        # Notifications Card
        notif_card = GlassCard(orientation="vertical", size_hint_y=None, padding=dp(18), spacing=dp(10))
        notif_card.bind(minimum_height=notif_card.setter("height"))
        notif_card.add_widget(_section_header("bell", "Claim Notifications", "#F59E0B"))
        notif_card.add_widget(
            _make_label(
                "Get alerted on your phone/PC and Discord when a ticket is claimed. For Discord alerts on a single account, paste a private channel Webhook URL.",
                font_size=12.5,
                color=(0.64, 0.72, 0.84, 0.92),
            )
        )

        toggles_row = BoxLayout(orientation="horizontal", size_hint_y=None, height=dp(42), spacing=dp(8))
        self.push_toggle_btn = GlassButton(
            text="Push: ON",
            icon_name="bell",
            variant="success",
            font_size=dp(12.5),
        )
        self.push_toggle_btn.bind(on_release=lambda *_: self.toggle_push_alerts())

        self.sound_toggle_btn = GlassButton(
            text="Sound: ON",
            icon_name="bolt",
            variant="success",
            font_size=dp(12.5),
        )
        self.sound_toggle_btn.bind(on_release=lambda *_: self.toggle_sound_alerts())
        toggles_row.add_widget(self.push_toggle_btn)
        toggles_row.add_widget(self.sound_toggle_btn)
        notif_card.add_widget(toggles_row)

        self.dm_user_input = GlassInput(
            hint_text="Discord DM User ID (requires 2nd token)",
            icon_name="user",
        )
        self.webhook_input = GlassInput(
            hint_text="Discord Webhook URL (works for any token)",
            icon_name="bell",
        )
        notif_card.add_widget(self.dm_user_input)
        notif_card.add_widget(self.webhook_input)

        notif_btns = BoxLayout(orientation="horizontal", size_hint_y=None, height=dp(44), spacing=dp(8))
        save_notif_btn = GlassButton(
            text="Save Alerts",
            icon_name="check",
            variant="prominent",
        )
        save_notif_btn.bind(on_release=lambda *_: self.save_notification_settings())
        test_notif_btn = GlassButton(
            text="Test Alert",
            icon_name="bell",
            variant="glass",
        )
        test_notif_btn.bind(on_release=lambda *_: self.test_notifications())
        notif_btns.add_widget(save_notif_btn)
        notif_btns.add_widget(test_notif_btn)
        notif_card.add_widget(notif_btns)

        self.notif_status = _make_label("", font_size=12.5, bold=True, color=(0.35, 0.94, 0.62, 1))
        notif_card.add_widget(self.notif_status)
        body.add_widget(notif_card)

        scroll.add_widget(body)
        screen.add_widget(scroll)
        return screen

    # ── Lifecycle ────────────────────────────────────────────────────────

    def on_start(self):
        self.claim_keyword_input.text = ", ".join(cfg.get_claim_keywords())
        self._load_notification_ui()
        notifier.register_in_app_callback(self._on_in_app_notification)
        bot_engine.state.add_listener(self._on_bot_event)
        Clock.schedule_interval(self._trigger_snapshot_poll, 2.0)
        self._trigger_snapshot_poll()

        if not service_bridge.is_remote_mode() and cfg.get_accounts() and cfg.get_monitoring_active():
            Clock.schedule_once(lambda dt: self._run_bridge_async(service_bridge.start_all), 0.6)

    def _on_in_app_notification(self, title: str, body: str):
        Clock.schedule_once(lambda dt: self._show_banner(title, body))

    def _show_banner(self, title: str, body: str):
        if self._banner_hide_ev:
            self._banner_hide_ev.cancel()
        self.banner_title.text = title
        self.banner_body.text = body
        root_h = self._root_widget.height if self._root_widget.height > 0 else dp(760)
        target_y = root_h - self.banner_card.height - dp(12)
        self.banner_card.y = root_h + dp(12)
        self.banner_card.opacity = 1
        Animation.cancel_all(self.banner_card, "y", "opacity")
        Animation(y=target_y, opacity=1, d=0.30, t="out_back").start(self.banner_card)
        self._banner_hide_ev = Clock.schedule_once(self._hide_banner, 4.0)

    def _hide_banner(self, dt=None):
        root_h = self._root_widget.height if self._root_widget.height > 0 else dp(760)
        Animation.cancel_all(self.banner_card, "y", "opacity")
        anim = Animation(y=root_h + dp(12), opacity=0, d=0.22, t="in_quad")
        anim.start(self.banner_card)

    # ── Navigation ───────────────────────────────────────────────────────

    def switch_tab(self, tab_name: str):
        self._current_tab = tab_name
        self.sm.current = tab_name
        runners = (self._latest_snapshot or {}).get("runners")
        if tab_name == "servers":
            self._last_servers_key = None
            self._refresh_account_pills(runners)
            self._refresh_servers(runners)
        elif tab_name == "settings":
            self._last_saved_accounts_key = None
            self._refresh_saved_accounts(runners)

    def go_back_to_servers(self):
        self.dock.select_tab("servers")

    def _run_bridge_async(self, fn, *args):
        self._snapshot_seq += 1
        op_seq = self._snapshot_seq

        def _worker():
            try:
                fn(*args)
                snap = service_bridge.get_snapshot()
                Clock.schedule_once(lambda dt: self._apply_snapshot(snap, seq=op_seq))
            except Exception:
                pass
        threading.Thread(target=_worker, daemon=True).start()
        Clock.schedule_once(lambda _dt: self._trigger_snapshot_poll(), 0.15)

    # ── Multi-Token Controls ─────────────────────────────────────────────

    def toggle_account_bot(self, account_id: str, currently_running: bool):
        self._last_accounts_key = None
        if currently_running:
            self._run_bridge_async(service_bridge.stop_account, account_id)
        else:
            self.status_pill.set_status("connecting", "Starting")
            self._run_bridge_async(service_bridge.start_account, account_id)

    def toggle_all_bots(self):
        snap = self._latest_snapshot or service_bridge.get_snapshot()
        self._last_accounts_key = None
        if snap.get("any_running"):
            self._run_bridge_async(service_bridge.stop_all)
        else:
            self.status_pill.set_status("connecting", "Starting")
            self._run_bridge_async(service_bridge.start_all)

    def add_token_account(self):
        token = self.token_input.text.strip()
        if not token:
            self.token_status.color = (0.98, 0.45, 0.50, 1)
            self.token_status.text = "Please paste a Discord user token first."
            return
        if not cfg.is_valid_discord_token(token):
            self.token_status.color = (0.98, 0.45, 0.50, 1)
            self.token_status.text = "Invalid Discord token format (expected 3 dot-separated parts)."
            return

        acc = cfg.add_account(token)
        self.token_input.text = ""
        if not self._selected_account_id:
            self._selected_account_id = acc["id"]
        service_bridge.reload_config()
        self._last_accounts_key = None
        self._last_saved_accounts_key = None
        self._last_pills_key = None
        self._last_servers_key = None

        label = f"@{acc['username']}" if acc.get("username") else f"ID {acc.get('user_id') or acc['id'][:6]}"
        self.token_status.color = (0.35, 0.94, 0.62, 1)
        self.token_status.text = f"Saved {label} (encrypted locally). Start it from Home."
        self._refresh_saved_accounts()
        self._refresh_ui()

    def remove_token_account(self, account_id: str):
        service_bridge.remove_account(account_id)
        cfg.remove_account(account_id)
        service_bridge.reload_config()
        accounts = cfg.get_accounts()
        if self._selected_account_id == account_id:
            self._selected_account_id = accounts[0]["id"] if accounts else ""
        self._last_accounts_key = None
        self._last_saved_accounts_key = None
        self._last_pills_key = None
        self._last_servers_key = None
        self._refresh_saved_accounts()
        self._refresh_ui()

    def save_claim_keyword(self):
        raw = self.claim_keyword_input.text.strip()
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        if parts:
            cfg.set_claim_keywords(parts)
            service_bridge.reload_config()
            self.keyword_status.color = (0.35, 0.94, 0.62, 1)
            self.keyword_status.text = f"Saved keywords: {', '.join(cfg.get_claim_keywords())}"
        else:
            self.keyword_status.color = (0.98, 0.45, 0.50, 1)
            self.keyword_status.text = "Enter at least one keyword."

    def _load_notification_ui(self):
        ns = cfg.get_notification_settings()
        push_on = ns.get("push_enabled", True)
        sound_on = ns.get("sound_enabled", True)
        self.push_toggle_btn.text = "Push: ON" if push_on else "Push: OFF"
        self.push_toggle_btn.variant = "success" if push_on else "glass"
        self.sound_toggle_btn.text = "Sound: ON" if sound_on else "Sound: OFF"
        self.sound_toggle_btn.variant = "success" if sound_on else "glass"
        self.dm_user_input.text = ns.get("discord_dm_user_id", "")
        self.webhook_input.text = ns.get("discord_webhook_url", "")

    def toggle_push_alerts(self):
        ns = cfg.get_notification_settings()
        cfg.update_notification_settings(push_enabled=not ns.get("push_enabled", True))
        service_bridge.reload_config()
        self._load_notification_ui()

    def toggle_sound_alerts(self):
        ns = cfg.get_notification_settings()
        cfg.update_notification_settings(sound_enabled=not ns.get("sound_enabled", True))
        service_bridge.reload_config()
        self._load_notification_ui()

    def save_notification_settings(self):
        dm_id = self.dm_user_input.text.strip()
        webhook = self.webhook_input.text.strip()
        if dm_id and not cfg.is_valid_snowflake(dm_id):
            self.notif_status.color = (0.98, 0.45, 0.50, 1)
            self.notif_status.text = "Discord DM User ID must be a 17-22 digit ID."
            return False
        if webhook and not cfg.is_valid_discord_webhook(webhook):
            self.notif_status.color = (0.98, 0.45, 0.50, 1)
            self.notif_status.text = "Webhook URL must be a valid https://discord.com/api/webhooks/... URL."
            return False
        cfg.update_notification_settings(discord_dm_user_id=dm_id, discord_webhook_url=webhook)
        service_bridge.reload_config()
        self.notif_status.color = (0.35, 0.94, 0.62, 1)
        self.notif_status.text = "Notification settings saved."
        return True

    def test_notifications(self):
        if not self.save_notification_settings():
            return
        service_bridge.test_notification()
        self.notif_status.color = (0.35, 0.94, 0.62, 1)
        self.notif_status.text = "Test alert sent!"

    # ── Server Detail & Filters ──────────────────────────────────────────

    def open_server_detail(self, account_id: str, guild_id: str):
        self._detail_account_id = account_id
        self._detail_server_id = guild_id
        srv = cfg.get_server(account_id, guild_id)
        acc = cfg.get_account(account_id)
        acct_label = f"@{acc['username']}" if acc.get("username") else account_id
        self.detail_server_name.text = srv.get("name", guild_id)
        self.detail_account_badge.text = f"Account: {acct_label}"
        self.sm.current = "server_detail"
        self._refresh_detail()

    def toggle_current_server(self):
        aid = self._detail_account_id
        gid = self._detail_server_id
        if not aid or not gid:
            return
        srv = cfg.get_server(aid, gid)
        cfg.set_server_enabled(aid, gid, not srv.get("enabled", False))
        service_bridge.reload_config()
        self._last_servers_key = None
        self._refresh_detail()

    def _refresh_detail(self):
        aid = self._detail_account_id
        gid = self._detail_server_id
        if not aid or not gid:
            return

        srv = cfg.get_server(aid, gid)
        enabled = srv.get("enabled", False)
        self.detail_enabled_label.text = "Auto-Claim: ON" if enabled else "Auto-Claim: OFF"
        self.detail_power_icon.icon_color = "#34D399" if enabled else "#94A3B8"
        self.detail_toggle_btn.text = "Disable" if enabled else "Enable"
        self.detail_toggle_btn.variant = "danger" if enabled else "success"

        cmode = "command" if str(srv.get("claim_mode", "button")).lower() == "command" else "button"
        ccmd = str(srv.get("claim_command") or ",c").strip() or ",c"
        self.mode_button_btn.variant = "prominent" if cmode == "button" else "glass"
        self.mode_command_btn.variant = "prominent" if cmode == "command" else "glass"
        self.mode_command_btn.text = f"Command ({ccmd})"
        self.claim_command_input.text = ccmd
        self.claim_mode_status.text = ""

        ch_id = srv.get("notification_channel_id", 0)
        self.notif_channel_input.text = str(ch_id) if ch_id else ""
        self.notif_channel_status.text = ""
        min_amt = float(srv.get("min_amount", 0) or 0)
        max_amt = float(srv.get("max_amount", 0) or 0)
        self.min_amount_input.text = (str(int(min_amt)) if min_amt.is_integer() else str(min_amt)) if min_amt > 0 else ""
        self.max_amount_input.text = (str(int(max_amt)) if max_amt.is_integer() else str(max_amt)) if max_amt > 0 else ""
        self.amount_range_status.text = ""
        self.prefix_error.text = ""
        self.user_error.text = ""
        self.role_error.text = ""

        self.prefixes_chips.clear_widgets()
        for prefix in cfg.get_prefixes(aid, gid):
            self.prefixes_chips.add_widget(
                GlassChip(
                    text=prefix,
                    icon_name="tag",
                    accent_hex="#60A5FA",
                    on_remove=lambda p=prefix, a=aid, g=gid: self._remove_filter("prefix", a, g, p),
                )
            )

        self.users_list_detail.clear_widgets()
        for user in cfg.get_tracked_users(aid, gid):
            uid = user["id"] if isinstance(user, dict) else user
            name = user.get("name", "") if isinstance(user, dict) else ""
            label = f"{name} ({uid})" if name and name != uid else uid
            self.users_list_detail.add_widget(
                GlassChip(
                    text=label,
                    icon_name="user",
                    accent_hex="#A78BFA",
                    on_remove=lambda u=uid, a=aid, g=gid: self._remove_filter("user", a, g, u),
                )
            )

        self.roles_list_detail.clear_widgets()
        for role in cfg.get_tracked_roles(aid, gid):
            rid = role["id"] if isinstance(role, dict) else role
            name = role.get("name", "") if isinstance(role, dict) else ""
            label = f"{name} ({rid})" if name and name != rid else rid
            self.roles_list_detail.add_widget(
                GlassChip(
                    text=label,
                    icon_name="shield",
                    accent_hex="#38BDF8",
                    on_remove=lambda r=rid, a=aid, g=gid: self._remove_filter("role", a, g, r),
                )
            )

    def _remove_filter(self, kind: str, account_id: str, guild_id: str, item_id: str):
        if kind == "prefix":
            cfg.remove_prefix(account_id, guild_id, item_id)
        elif kind == "user":
            cfg.remove_tracked_user(account_id, guild_id, item_id)
        elif kind == "role":
            cfg.remove_tracked_role(account_id, guild_id, item_id)
        service_bridge.reload_config()
        self._last_servers_key = None
        self._refresh_detail()

    def add_prefix(self):
        text = self.prefix_input.text.strip()
        self.prefix_error.text = ""
        if not text:
            self.prefix_error.text = "Enter a prefix first (e.g. purchase-)."
            return
        if self._detail_account_id and self._detail_server_id:
            if not cfg.add_prefix(self._detail_account_id, self._detail_server_id, text):
                self.prefix_error.text = "Prefix already exists or is invalid."
                return
            service_bridge.reload_config()
            self.prefix_input.text = ""
            self._last_servers_key = None
            self._refresh_detail()

    def add_tracked_user(self):
        uid = self.user_id_input.text.strip()
        self.user_error.text = ""
        if not cfg.is_valid_snowflake(uid):
            self.user_error.text = "User ID must be a 17-22 digit Discord ID."
            return
        if self._detail_account_id and self._detail_server_id:
            if not cfg.add_tracked_user(self._detail_account_id, self._detail_server_id, uid):
                self.user_error.text = "User ID already added."
                return
            service_bridge.reload_config()
            self.user_id_input.text = ""
            self._last_servers_key = None
            self._refresh_detail()

    def add_tracked_role(self):
        rid = self.role_id_input.text.strip()
        self.role_error.text = ""
        if not cfg.is_valid_snowflake(rid):
            self.role_error.text = "Role ID must be a 17-22 digit Discord ID."
            return
        if self._detail_account_id and self._detail_server_id:
            if not cfg.add_tracked_role(self._detail_account_id, self._detail_server_id, rid):
                self.role_error.text = "Role ID already added."
                return
            service_bridge.reload_config()
            self.role_id_input.text = ""
            self._last_servers_key = None
            self._refresh_detail()

    def set_server_claim_mode(self, mode: str):
        if not self._detail_account_id or not self._detail_server_id:
            return
        cfg.set_claim_mode(self._detail_account_id, self._detail_server_id, mode)
        service_bridge.reload_config()
        self._last_servers_key = None
        self._refresh_detail()
        self.claim_mode_status.color = (0.35, 0.94, 0.62, 1)
        if mode == "command":
            cmd = cfg.get_claim_command(self._detail_account_id, self._detail_server_id)
            self.claim_mode_status.text = f"Switched to Command mode ({cmd})."
        else:
            self.claim_mode_status.text = "Switched to Button Click mode."

    def save_server_claim_command(self):
        if not self._detail_account_id or not self._detail_server_id:
            return
        cmd = self.claim_command_input.text.strip()
        if not cmd:
            cmd = ",c"
        cfg.set_claim_command(self._detail_account_id, self._detail_server_id, cmd)
        service_bridge.reload_config()
        self._last_servers_key = None
        self._refresh_detail()
        self.claim_mode_status.color = (0.35, 0.94, 0.62, 1)
        self.claim_mode_status.text = f"Saved command: {cmd}"

    def _parse_amount_input(self, raw_text: str) -> float:
        cleaned = raw_text.strip().lstrip("$€£₹").replace(",", "")
        if not cleaned or cleaned == "0":
            return 0.0
        val = float(cleaned)
        if val < 0:
            raise ValueError
        return val

    def _fmt_amount(self, val: float) -> str:
        return str(int(val)) if val.is_integer() else str(val)

    def save_server_amount_range(self):
        if not self._detail_account_id or not self._detail_server_id:
            return
        try:
            mn = self._parse_amount_input(self.min_amount_input.text)
            mx = self._parse_amount_input(self.max_amount_input.text)
        except ValueError:
            self.amount_range_status.color = (0.98, 0.45, 0.50, 1)
            self.amount_range_status.text = "Enter valid positive numbers (e.g. 50 and 500)."
            return

        if mn > 0 and mx > 0 and mn > mx:
            self.amount_range_status.color = (0.98, 0.45, 0.50, 1)
            self.amount_range_status.text = "Min amount cannot be greater than Max amount."
            return

        cfg.set_amount_range(self._detail_account_id, self._detail_server_id, mn, mx)
        service_bridge.reload_config()
        self._last_servers_key = None
        self.min_amount_input.text = self._fmt_amount(mn) if mn > 0 else ""
        self.max_amount_input.text = self._fmt_amount(mx) if mx > 0 else ""
        self.amount_range_status.color = (0.35, 0.94, 0.62, 1)

        if mn == 0 and mx == 0:
            self.amount_range_status.text = "Amount range disabled (claims all)."
        elif mn > 0 and mx > 0:
            self.amount_range_status.text = f"Saved: only claim tickets between {self._fmt_amount(mn)} and {self._fmt_amount(mx)}."
        elif mn > 0:
            self.amount_range_status.text = f"Saved: only claim tickets >= {self._fmt_amount(mn)}."
        else:
            self.amount_range_status.text = f"Saved: only claim tickets <= {self._fmt_amount(mx)}."

    def save_server_notif_channel(self):
        if not self._detail_account_id or not self._detail_server_id:
            return
        raw = self.notif_channel_input.text.strip()
        if not raw:
            cfg.set_notification_channel(self._detail_account_id, self._detail_server_id, 0)
            service_bridge.reload_config()
            self.notif_channel_status.color = (0.35, 0.94, 0.62, 1)
            self.notif_channel_status.text = "Server alert channel cleared."
            return
        if not cfg.is_valid_snowflake(raw):
            self.notif_channel_status.color = (0.98, 0.45, 0.50, 1)
            self.notif_channel_status.text = "Channel ID must be a 17-22 digit Discord ID."
            return
        cfg.set_notification_channel(self._detail_account_id, self._detail_server_id, int(raw))
        service_bridge.reload_config()
        self.notif_channel_status.color = (0.35, 0.94, 0.62, 1)
        self.notif_channel_status.text = f"Saved channel ID {raw}."

    # ── Account Selector & Server List ───────────────────────────────────

    def select_server_account(self, account_id: str):
        self._selected_account_id = account_id
        self._show_all_servers = False
        self._last_servers_key = None
        runners = (self._latest_snapshot or {}).get("runners")
        self._refresh_account_pills(runners)
        self._refresh_servers(runners, reset_scroll=True)

    def _refresh_account_pills(self, runners_data: list[dict] = None):
        if runners_data is None:
            runners_data = (self._latest_snapshot or {}).get("runners")
            if runners_data is None:
                runners_data = service_bridge.get_snapshot().get("runners", [])
        if runners_data and not any(r["account_id"] == self._selected_account_id for r in runners_data):
            self._selected_account_id = runners_data[0]["account_id"]

        pills_key = (
            self._selected_account_id,
            tuple((r["account_id"], r["display_name"]) for r in runners_data),
        )
        if pills_key == self._last_pills_key and len(self.account_pills_row.children) > 0:
            return
        self._last_pills_key = pills_key

        self.account_pills_row.clear_widgets()
        if not runners_data:
            self.account_pills_row.add_widget(
                _make_label("No accounts configured", font_size=12.5, color=(0.64, 0.72, 0.84, 0.9), height=36)
            )
            return

        for r in runners_data:
            selected = r["account_id"] == self._selected_account_id
            label_txt = r["display_name"]
            pill_w = max(dp(106), dp(38 + len(label_txt) * 7.5))
            btn = GlassButton(
                text=label_txt,
                icon_name="user",
                variant="prominent" if selected else "glass",
                font_size=dp(12.5),
                size_hint=(None, None),
                size=(pill_w, dp(38)),
            )
            btn.bind(on_release=lambda *_, aid=r["account_id"]: self.select_server_account(aid))
            self.account_pills_row.add_widget(btn)

    def _apply_search_filter(self, dt=None):
        self._search_ev = None
        runners = (self._latest_snapshot or {}).get("runners")
        self._refresh_servers(runners, reset_scroll=True)

    def on_server_search(self, query: str):
        self._server_search_query = query.strip().lower()
        self._show_all_servers = False
        if self._search_ev:
            self._search_ev.cancel()
        self._search_ev = Clock.schedule_once(self._apply_search_filter, 0.16)

    def on_server_search_validate(self, query: str):
        self._server_search_query = query.strip().lower()
        self._show_all_servers = False
        if self._search_ev:
            self._search_ev.cancel()
        self._apply_search_filter()

    def clear_server_search(self):
        if self._search_ev:
            self._search_ev.cancel()
            self._search_ev = None
        self.server_search_input.text = ""
        self._server_search_query = ""
        self._show_all_servers = False
        runners = (self._latest_snapshot or {}).get("runners")
        self._refresh_servers(runners, reset_scroll=True)

    def _expand_all_servers(self):
        self._show_all_servers = True
        self._last_servers_key = None
        runners = (self._latest_snapshot or {}).get("runners")
        self._refresh_servers(runners)

    def _refresh_servers(self, runners_data: list[dict] = None, reset_scroll: bool = False):
        if runners_data is None:
            runners_data = (self._latest_snapshot or {}).get("runners")
            if runners_data is None:
                runners_data = service_bridge.get_snapshot().get("runners", [])
        if not runners_data:
            if not self._last_servers_key == ("no_accounts",):
                self._last_servers_key = ("no_accounts",)
                self.servers_list.clear_widgets()
                self.servers_list.add_widget(
                    _make_label(
                        "No accounts saved yet. Add a token in Settings first.",
                        font_size=13.5,
                        color=(0.64, 0.72, 0.84, 0.92),
                    )
                )
            return

        if not self._selected_account_id or not any(r["account_id"] == self._selected_account_id for r in runners_data):
            self._selected_account_id = runners_data[0]["account_id"]
            self._refresh_account_pills(runners_data)

        aid = self._selected_account_id
        servers = cfg.get_all_servers(aid)
        query = self._server_search_query

        if query:
            items = [
                (gid, srv)
                for gid, srv in servers.items()
                if query in srv.get("name", "").lower() or query in gid.lower()
            ]
        else:
            items = list(servers.items())

        items.sort(key=lambda item: (not item[1].get("enabled", False), item[1].get("name", "").lower()))

        max_rows = len(items) if self._show_all_servers else (60 if query else 30)
        visible_items = items[:max_rows]

        servers_key = (
            aid,
            query,
            self._show_all_servers,
            len(items),
            tuple(
                (
                    gid,
                    srv.get("name", ""),
                    srv.get("enabled", False),
                    len(srv.get("prefixes", [])),
                    len(srv.get("tracked_users", [])),
                    len(srv.get("tracked_roles", [])),
                    float(srv.get("min_amount", 0) or 0),
                    float(srv.get("max_amount", 0) or 0),
                    str(srv.get("claim_mode", "button")),
                    str(srv.get("claim_command", ",c")),
                )
                for gid, srv in visible_items
            ),
        )
        if servers_key == self._last_servers_key and len(self.servers_list.children) > 0:
            return
        self._last_servers_key = servers_key

        self.servers_list.clear_widgets()
        if reset_scroll and hasattr(self, "servers_scroll"):
            self.servers_scroll.scroll_y = 1.0

        runner_info = next((r for r in runners_data if r["account_id"] == aid), None)
        acct_name = runner_info["display_name"] if runner_info else aid

        if not servers:
            self.servers_list.add_widget(
                _make_label(
                    f"No servers discovered yet for {acct_name}. Start this account on Home to load its servers.",
                    font_size=13.5,
                    color=(0.64, 0.72, 0.84, 0.92),
                )
            )
            return

        if not items:
            self.servers_list.add_widget(
                _make_label(
                    f"No servers matching '{self.server_search_input.text.strip()}' under {acct_name}.",
                    font_size=13.5,
                    color=(0.64, 0.72, 0.84, 0.92),
                )
            )
            return

        for gid, srv in visible_items:
            enabled = srv.get("enabled", False)
            min_amt = float(srv.get("min_amount", 0) or 0)
            max_amt = float(srv.get("max_amount", 0) or 0)
            if min_amt > 0 and max_amt > 0:
                amt_part = f"   |   Amt: {self._fmt_amount(min_amt)}-{self._fmt_amount(max_amt)}"
            elif min_amt > 0:
                amt_part = f"   |   Min: {self._fmt_amount(min_amt)}"
            elif max_amt > 0:
                amt_part = f"   |   Max: {self._fmt_amount(max_amt)}"
            else:
                amt_part = ""
            cmode = "command" if str(srv.get("claim_mode", "button")).lower() == "command" else "button"
            ccmd = str(srv.get("claim_command") or ",c").strip() or ",c"
            mode_part = f"   |   Cmd: {ccmd}" if cmode == "command" else ""
            meta_txt = (
                f"Prefixes: {len(srv.get('prefixes', []))}"
                f"{amt_part}{mode_part}   |   "
                f"Users: {len(srv.get('tracked_users', []))}   |   "
                f"Roles: {len(srv.get('tracked_roles', []))}"
            )
            row = CompactServerRow(
                name=srv.get("name", gid),
                meta=meta_txt,
                enabled=enabled,
            )
            row.bind(on_release=lambda *_, a=aid, g=gid: self.open_server_detail(a, g))
            self.servers_list.add_widget(row)

        if len(items) > len(visible_items):
            more_btn = GlassButton(
                text=f"Showing {len(visible_items)} of {len(items)} — Tap to Show All",
                variant="glass",
                font_size=dp(12.5),
                size_hint_y=None,
                height=dp(42),
            )
            more_btn.bind(on_release=lambda *_: self._expand_all_servers())
            self.servers_list.add_widget(more_btn)

    # ── UI Refresh ───────────────────────────────────────────────────────

    def _refresh_home_accounts(self, runners_data: list[dict]):
        key = tuple(
            (r["account_id"], r["display_name"], r["is_running"], r["is_connected"], r["guild_count"], r["last_error"])
            for r in runners_data
        )
        if key == self._last_accounts_key and len(self.home_accounts_list.children) > 0:
            return
        self._last_accounts_key = key

        self.home_accounts_list.clear_widgets()
        if not runners_data:
            self.home_accounts_list.add_widget(
                _make_label(
                    "No accounts added yet. Open Settings to paste your first Discord token.",
                    font_size=13,
                    color=(0.64, 0.72, 0.84, 0.92),
                )
            )
            return

        for r in runners_data:
            if r["is_connected"]:
                sub = f"Online  |  {r['guild_count']} servers"
                tint = [0.10, 0.72, 0.45, 0.11]
                rim = [0.34, 0.90, 0.65, 0.28]
                sub_col = (0.55, 0.95, 0.74, 0.95)
            elif r["is_running"]:
                sub = "Connecting to Discord..."
                tint = [0.96, 0.65, 0.14, 0.10]
                rim = [0.99, 0.78, 0.35, 0.30]
                sub_col = (1.0, 0.88, 0.60, 0.95)
            else:
                sub = r["last_error"] if r["last_error"] else "Stopped"
                tint = [1, 1, 1, 0.06]
                rim = [1, 1, 1, 0.16]
                sub_col = (0.98, 0.55, 0.58, 0.95) if r["last_error"] else (0.64, 0.72, 0.84, 0.90)

            card = GlassCard(
                orientation="horizontal",
                size_hint_y=None,
                height=dp(68),
                padding=(dp(14), dp(10)),
                spacing=dp(10),
                radius=dp(16),
                tint_color=tint,
                border_color=rim,
                highlight_alpha=0.05,
            )

            info_col = BoxLayout(orientation="vertical", spacing=dp(2))
            name_lbl = _make_label(r["display_name"], font_size=14.5, bold=True, color=(1, 1, 1, 1), height=20)
            sub_lbl = _make_label(sub, font_size=12, color=sub_col, height=18)
            info_col.add_widget(name_lbl)
            info_col.add_widget(sub_lbl)

            action_btn = GlassButton(
                text="Stop" if r["is_running"] else "Start",
                icon_name="stop" if r["is_running"] else "play",
                variant="danger" if r["is_running"] else "prominent",
                font_size=dp(12.5),
                size_hint=(None, None),
                size=(dp(94), dp(40)),
                pos_hint={"center_y": 0.5},
            )
            action_btn.bind(
                on_release=lambda *_, aid=r["account_id"], run=r["is_running"]: self.toggle_account_bot(aid, run)
            )

            card.add_widget(info_col)
            card.add_widget(action_btn)
            self.home_accounts_list.add_widget(card)

    def _refresh_saved_accounts(self, runners_data: list[dict] = None):
        accounts = cfg.get_accounts()
        if runners_data is None:
            runners_data = (self._latest_snapshot or {}).get("runners") or []
        runners = {r["account_id"]: r for r in runners_data}
        key = tuple(
            (acc["id"], acc.get("username", ""), acc["token"][-6:] if acc.get("token") else "")
            for acc in accounts
        )
        if key == self._last_saved_accounts_key and len(self.saved_accounts_list.children) > 0:
            return
        self._last_saved_accounts_key = key

        self.saved_accounts_list.clear_widgets()
        if not accounts:
            self.saved_accounts_list.add_widget(
                _make_label("No accounts saved yet.", font_size=13, color=(0.64, 0.72, 0.84, 0.90))
            )
            return

        for acc in accounts:
            aid = acc["id"]
            r = runners.get(aid)
            name = r["display_name"] if r else (f"@{acc['username']}" if acc.get("username") else aid)
            tail = acc.get("token", "")[-6:]
            label = f"{name}   (...{tail})" if tail else name
            self.saved_accounts_list.add_widget(
                GlassChip(
                    text=label,
                    icon_name="user",
                    accent_hex="#A78BFA",
                    on_remove=lambda a=aid: self.remove_token_account(a),
                )
            )

    def _trigger_snapshot_poll(self, dt=None):
        """Fetch service/bot snapshot off the main UI thread so scrolling & typing never lag."""
        if self._poll_in_flight:
            return
        self._poll_in_flight = True
        self._snapshot_seq += 1
        poll_seq = self._snapshot_seq

        def _worker():
            try:
                snap = service_bridge.get_snapshot()
                Clock.schedule_once(lambda _dt: self._apply_snapshot(snap, seq=poll_seq))
            except Exception:
                pass
            finally:
                self._poll_in_flight = False

        threading.Thread(target=_worker, daemon=True).start()

    def _refresh_ui(self, dt=None):
        self._trigger_snapshot_poll()

    def _apply_snapshot(self, snap: dict, seq: int = 0):
        if seq and seq < self._applied_seq:
            return
        if seq:
            self._applied_seq = seq
        self._latest_snapshot = snap
        runners_data = snap.get("runners", [])

        total = len(runners_data)
        connected = sum(1 for r in runners_data if r["is_connected"])
        running = sum(1 for r in runners_data if r["is_running"])

        if connected > 0:
            txt = "Online" if total == 1 else f"{connected}/{total} Online"
            self.status_pill.set_status("online", txt)
        elif running > 0:
            self.status_pill.set_status("connecting", "Connecting")
        else:
            self.status_pill.set_status("offline", "Offline")

        if snap.get("any_running"):
            self.start_all_btn.text = "Stop All"
            self.start_all_btn.icon_name = "stop"
            self.start_all_btn.variant = "danger"
        else:
            self.start_all_btn.text = "Start All"
            self.start_all_btn.icon_name = "play"
            self.start_all_btn.variant = "prominent"

        total_claimed = snap.get("total_claimed", 0)
        claims = snap.get("claims", [])

        # On Android, show in-app banner if the background service claimed a new ticket
        if service_bridge.is_remote_mode() and total_claimed > self._last_seen_claimed_count and claims:
            latest = claims[0]
            self._show_banner(
                f"Ticket Claimed: #{latest['channel']}",
                f"{latest['guild']}  |  @{latest.get('account_name', '')}",
            )
        self._last_seen_claimed_count = total_claimed

        self.total_claimed_label.text = str(total_claimed)
        self.online_count_label.text = f"{connected} / {total}"

        self._refresh_home_accounts(runners_data)

        if self._current_tab == "servers":
            self._refresh_account_pills(runners_data)
            # Avoid interrupting Android keyboard/IME while user is actively typing
            if not self.server_search_input._input.focus or self._last_servers_key is None:
                self._refresh_servers(runners_data)
        elif self._current_tab == "settings":
            self._refresh_saved_accounts(runners_data)

        self._refresh_claims(claims)

    def _refresh_claims(self, claims: list[dict] = None):
        if claims is None:
            claims = bot_engine.state.get_claims()
        if not claims:
            self._last_claims_key = ()
            self.no_claims_label.opacity = 1
            self.no_claims_label.height = dp(24)
            return

        self.no_claims_label.opacity = 0
        self.no_claims_label.height = 0

        shown = claims[:10]
        claims_key = tuple(
            (c.get("channel"), c.get("guild"), c.get("account_name"), c.get("time"))
            for c in shown
        )
        if claims_key == self._last_claims_key and len(self.claims_list.children) == len(shown):
            return
        self._last_claims_key = claims_key

        self.claims_list.clear_widgets()
        for claim in shown:
            row = GlassCard(
                orientation="horizontal",
                size_hint_y=None,
                height=dp(54),
                padding=(dp(12), dp(8)),
                spacing=dp(10),
                radius=dp(16),
                tint_color=[0.10, 0.74, 0.46, 0.10],
                border_color=[0.32, 0.88, 0.62, 0.25],
                highlight_alpha=0.05,
            )
            row.add_widget(
                SvgIcon(
                    icon_name="bolt",
                    icon_color="#34D399",
                    size_hint=(None, None),
                    size=(dp(18), dp(18)),
                    pos_hint={"center_y": 0.5},
                )
            )
            text_col = BoxLayout(orientation="vertical", spacing=dp(1))
            ch_lbl = _make_label(f"#{claim['channel']}", font_size=13.5, bold=True, color=(0.98, 0.99, 1.0, 1), height=18)
            acct = claim.get("account_name", "")
            sub_txt = f"{claim['guild']}  |  @{acct}  |  {claim['time']}" if acct else f"{claim['guild']}  |  {claim['time']}"
            sub_lbl = _make_label(
                sub_txt,
                font_size=11.5,
                color=(0.66, 0.75, 0.86, 0.92),
                height=16,
            )
            text_col.add_widget(ch_lbl)
            text_col.add_widget(sub_lbl)
            row.add_widget(text_col)
            self.claims_list.add_widget(row)

    def _on_bot_event(self, event: str, data: dict):
        if self._event_refresh_ev is None:
            def _fire(_dt):
                self._event_refresh_ev = None
                self._trigger_snapshot_poll()
            self._event_refresh_ev = Clock.schedule_once(_fire, 0.20)


# ── Android Foreground Service ───────────────────────────────────────────────

_android_perm_requested = False


def request_android_permissions():
    global _android_perm_requested
    if platform != "android" or _android_perm_requested:
        return
    _android_perm_requested = True
    try:
        from android.permissions import request_permissions  # type: ignore
        request_permissions(["android.permission.POST_NOTIFICATIONS"])
    except Exception:
        pass


def _start_android_service_sync(service_arg: str = "start_all"):
    request_android_permissions()
    try:
        from android import mActivity  # type: ignore
        from jnius import autoclass    # type: ignore

        pkg_name = "org.ticketclaimer.ticketclaimer"
        if mActivity is not None:
            try:
                pkg_name = str(mActivity.getPackageName()) or pkg_name
            except Exception:
                pass
        service = autoclass(f"{pkg_name}.ServiceTicketbot")
        service.start(mActivity, service_arg or "")
    except Exception as e:
        print(f"Could not start Android service: {e}")


def start_android_service(service_arg: str = "start_all"):
    """Start the Android foreground service on the JVM-attached main thread."""
    if platform != "android":
        return
    if threading.current_thread() is threading.main_thread():
        _start_android_service_sync(service_arg)
    else:
        Clock.schedule_once(lambda _dt: _start_android_service_sync(service_arg), 0)


def _install_exception_hooks():
    """Log unhandled UI or thread exceptions without crashing silently."""
    err_log = logging.getLogger("app-error")
    err_log.setLevel(logging.ERROR)

    def _handle_sys(exc_type, exc_value, exc_tb):
        err_log.error(f"Unhandled exception: {exc_type.__name__}: {exc_value}")

    def _handle_thread(args):
        err_log.error(f"Unhandled thread exception: {args.exc_type.__name__}: {args.exc_value}")

    sys.excepthook = _handle_sys
    threading.excepthook = _handle_thread


if __name__ == "__main__":
    _install_exception_hooks()
    cfg.load()
    service_bridge.set_service_starter(start_android_service)
    if platform == "android":
        request_android_permissions()
        if cfg.get_accounts() and cfg.get_monitoring_active():
            start_android_service("start_all")
    TicketClaimerApp().run()

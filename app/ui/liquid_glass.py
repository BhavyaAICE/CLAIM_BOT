"""
Apple-inspired Liquid Glass UI components for Kivy.
Implements translucent layered glass surfaces, specular rim highlights,
smooth ambient backdrop lighting, crisp vector SVG icons, and spring press physics.
"""

import io
import xml.etree.ElementTree as ET
from pathlib import Path

from PIL import Image as PILImage, ImageDraw, ImageFilter

from kivy.animation import Animation
from kivy.core.image import Image as CoreImage
from kivy.graphics import (
    Color,
    Line,
    PopMatrix,
    PushMatrix,
    Rectangle,
    RoundedRectangle,
    Scale,
    Translate,
)
from kivy.graphics.svg import Svg
from kivy.metrics import dp
from kivy.properties import (
    BooleanProperty,
    ListProperty,
    NumericProperty,
    ObjectProperty,
    StringProperty,
)
from kivy.uix.behaviors import ButtonBehavior
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.label import Label
from kivy.uix.textinput import TextInput
from kivy.uix.widget import Widget

ICONS_DIR = Path(__file__).resolve().parent.parent / "assets" / "icons"

_SVG_CACHE: dict[str, str] = {}
_BACKDROP_TEXTURE = None


def _load_svg_source(name: str) -> str:
    if name not in _SVG_CACHE:
        svg_path = ICONS_DIR / f"{name}.svg"
        if svg_path.exists():
            _SVG_CACHE[name] = svg_path.read_text(encoding="utf-8")
        else:
            _SVG_CACHE[name] = ""
    return _SVG_CACHE[name]


def _get_backdrop_texture():
    """Generate a luminous obsidian + ambient orb texture once using Pillow."""
    global _BACKDROP_TEXTURE
    if _BACKDROP_TEXTURE is not None:
        return _BACKDROP_TEXTURE

    w, h = 420, 780
    base = PILImage.new("RGBA", (w, h), (7, 10, 20, 255))

    orbs = [
        # (cx, cy, radius, rgba)
        (int(w * 0.16), int(h * 0.14), 220, (59, 130, 246, 125)),   # Apple Blue top-left
        (int(w * 0.88), int(h * 0.30), 210, (139, 92, 246, 105)),   # Soft Indigo mid-right
        (int(w * 0.22), int(h * 0.66), 200, (14, 165, 233, 85)),    # Cyan lower-left
        (int(w * 0.82), int(h * 0.86), 230, (99, 102, 241, 110)),   # Deep Violet bottom-right
    ]

    for cx, cy, r, rgba in orbs:
        layer = PILImage.new("RGBA", (w, h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(layer)
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=rgba)
        layer = layer.filter(ImageFilter.GaussianBlur(radius=90))
        base = PILImage.alpha_composite(base, layer)

    buf = io.BytesIO()
    base.save(buf, format="PNG")
    buf.seek(0)
    _BACKDROP_TEXTURE = CoreImage(buf, ext="png").texture
    return _BACKDROP_TEXTURE


class AmbientBackground(Widget):
    """Full-screen dark obsidian canvas with soft glowing light pools for glass refraction."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        tex = _get_backdrop_texture()
        with self.canvas.before:
            Color(1, 1, 1, 1)
            self._rect = Rectangle(texture=tex, pos=self.pos, size=self.size)
        self.bind(pos=self._sync, size=self._sync)

    def _sync(self, *_):
        self._rect.pos = self.pos
        self._rect.size = self.size


class SvgIcon(Widget):
    """Vector SVG icon rendered directly via Kivy's OpenGL Svg tessellator."""

    icon_name = StringProperty("")
    icon_color = StringProperty("#FFFFFF")
    preserve_colors = BooleanProperty(False)

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._svg = None
        self.bind(
            pos=self._redraw,
            size=self._redraw,
            icon_name=self._rebuild,
            icon_color=self._rebuild,
            preserve_colors=self._rebuild,
        )
        if self.icon_name:
            self._rebuild()

    def _rebuild(self, *_):
        self.canvas.clear()
        self._svg = None
        if not self.icon_name:
            return
        xml_str = _load_svg_source(self.icon_name)
        if not xml_str:
            return
        if not self.preserve_colors and self.icon_color:
            xml_str = xml_str.replace("#ffffff", self.icon_color).replace("#FFFFFF", self.icon_color)

        svg = Svg()
        try:
            svg.set_tree(ET.ElementTree(ET.fromstring(xml_str)))
            self._svg = svg
        except ET.ParseError:
            self._svg = None
            return
        self._redraw()

    def _redraw(self, *_):
        self.canvas.clear()
        if not self._svg or self.width <= 0 or self.height <= 0:
            return
        sw = max(self._svg.width or 24.0, 1.0)
        sh = max(self._svg.height or 24.0, 1.0)
        scale = min(self.width / sw, self.height / sh)
        dx = self.x + (self.width - sw * scale) * 0.5
        dy = self.y + (self.height - sh * scale) * 0.5
        with self.canvas:
            PushMatrix()
            Translate(dx, dy)
            Scale(scale, scale, 1)
            self.canvas.add(self._svg)
            PopMatrix()


class GlassCard(BoxLayout):
    """Apple Liquid Glass container with translucent fill, specular lensing band, and 1px glass rim."""

    radius = NumericProperty(dp(22))
    tint_color = ListProperty([1, 1, 1, 0.085])
    border_color = ListProperty([1, 1, 1, 0.22])
    highlight_alpha = NumericProperty(0.08)

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        with self.canvas.before:
            self._shadow_color = Color(0, 0, 0, 0.34)
            self._shadow = RoundedRectangle(pos=self.pos, size=self.size, radius=[self.radius])

            self._bg_color = Color(*self.tint_color)
            self._bg = RoundedRectangle(pos=self.pos, size=self.size, radius=[self.radius])

            self._sheen_color = Color(1, 1, 1, self.highlight_alpha)
            self._sheen = RoundedRectangle(
                pos=self.pos,
                size=self.size,
                radius=[self.radius, self.radius, dp(6), dp(6)],
            )

            self._rim_color = Color(*self.border_color)
            self._rim = Line(
                rounded_rectangle=(self.x, self.y, self.width, self.height, self.radius),
                width=1.05,
            )

        self.bind(
            pos=self._sync,
            size=self._sync,
            radius=self._sync,
            tint_color=self._sync_colors,
            border_color=self._sync_colors,
            highlight_alpha=self._sync_colors,
        )

    def _sync_colors(self, *_):
        self._bg_color.rgba = self.tint_color
        self._rim_color.rgba = self.border_color
        self._sheen_color.a = self.highlight_alpha

    def _sync(self, *_):
        r = min(self.radius, min(self.width, self.height) * 0.5) if self.width > 0 and self.height > 0 else self.radius
        self._shadow.pos = (self.x, self.y - dp(3))
        self._shadow.size = self.size
        self._shadow.radius = [r]

        self._bg.pos = self.pos
        self._bg.size = self.size
        self._bg.radius = [r]

        sheen_h = min(dp(26), self.height * 0.34)
        self._sheen.pos = (self.x + dp(1), self.top - sheen_h - dp(1))
        self._sheen.size = (max(0, self.width - dp(2)), max(0, sheen_h))
        self._sheen.radius = [r, r, dp(4), dp(4)]

        self._rim.rounded_rectangle = (self.x, self.y, self.width, self.height, r)


_BUTTON_VARIANTS = {
    "glass": {
        "bg": [1, 1, 1, 0.13],
        "rim": [1, 1, 1, 0.28],
        "sheen": 0.12,
        "text": [1, 1, 1, 0.96],
        "icon": "#FFFFFF",
    },
    "prominent": {
        "bg": [0.16, 0.51, 0.98, 0.88],
        "rim": [0.68, 0.86, 1.0, 0.60],
        "sheen": 0.20,
        "text": [1, 1, 1, 1],
        "icon": "#FFFFFF",
    },
    "success": {
        "bg": [0.12, 0.74, 0.45, 0.85],
        "rim": [0.58, 0.95, 0.76, 0.55],
        "sheen": 0.18,
        "text": [1, 1, 1, 1],
        "icon": "#FFFFFF",
    },
    "danger": {
        "bg": [0.90, 0.24, 0.34, 0.85],
        "rim": [1.0, 0.65, 0.70, 0.55],
        "sheen": 0.18,
        "text": [1, 1, 1, 1],
        "icon": "#FFFFFF",
    },
}


class GlassButton(ButtonBehavior, BoxLayout):
    """Pill-shaped Liquid Glass button with pointer-down feedback and spring release."""

    text = StringProperty("")
    icon_name = StringProperty("")
    variant = StringProperty("glass")
    font_size = NumericProperty(dp(14))
    _press_scale = NumericProperty(1.0)
    _flare = NumericProperty(0.0)

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.orientation = "horizontal"
        self.padding = (dp(16), dp(8))
        self.spacing = dp(8)

        with self.canvas.before:
            self._push = PushMatrix()
            self._translate_center = Translate(0, 0)
            self._scale = Scale(1, 1, 1)
            self._translate_back = Translate(0, 0)

            self._shadow_color = Color(0, 0, 0, 0.28)
            self._shadow = RoundedRectangle(pos=self.pos, size=self.size, radius=[dp(22)])

            self._bg_color = Color(1, 1, 1, 0.13)
            self._bg = RoundedRectangle(pos=self.pos, size=self.size, radius=[dp(22)])

            self._sheen_color = Color(1, 1, 1, 0.12)
            self._sheen = RoundedRectangle(pos=self.pos, size=self.size, radius=[dp(22)])

            self._flare_color = Color(1, 1, 1, 0.0)
            self._flare_rect = RoundedRectangle(pos=self.pos, size=self.size, radius=[dp(22)])

            self._rim_color = Color(1, 1, 1, 0.28)
            self._rim = Line(rounded_rectangle=(self.x, self.y, self.width, self.height, dp(22)), width=1.1)

        with self.canvas.after:
            self._pop = PopMatrix()

        self._left_spacer = Widget(size_hint_x=1)
        self._icon = SvgIcon(
            size_hint=(None, None),
            size=(dp(17), dp(17)),
            pos_hint={"center_y": 0.5},
        )
        self._label = Label(
            text=self.text,
            font_size=self.font_size,
            bold=True,
            color=(1, 1, 1, 0.98),
            size_hint=(None, 1),
            halign="center",
            valign="middle",
        )
        self._label.bind(texture_size=self._fit_label)
        self._right_spacer = Widget(size_hint_x=1)

        self.add_widget(self._left_spacer)
        self.add_widget(self._icon)
        self.add_widget(self._label)
        self.add_widget(self._right_spacer)

        self.bind(
            pos=self._sync,
            size=self._sync,
            text=self._sync_content,
            icon_name=self._sync_content,
            variant=self._sync_variant,
            font_size=self._sync_content,
            _press_scale=self._sync_transform,
            _flare=self._sync_flare,
        )
        self._sync_variant()
        self._sync_content()

    def _fit_label(self, *_):
        self._label.width = self._label.texture_size[0] + dp(4)

    def _sync_variant(self, *_):
        style = _BUTTON_VARIANTS.get(self.variant, _BUTTON_VARIANTS["glass"])
        self._bg_color.rgba = style["bg"]
        self._rim_color.rgba = style["rim"]
        self._sheen_color.a = style["sheen"]
        self._label.color = style["text"]
        self._icon.icon_color = style["icon"]

    def _sync_content(self, *_):
        self._label.text = self.text
        self._label.font_size = self.font_size
        if self.icon_name:
            self._icon.icon_name = self.icon_name
            self._icon.width = dp(17)
            self._icon.opacity = 1
        else:
            self._icon.width = 0
            self._icon.opacity = 0

    def _sync_transform(self, *_):
        cx = self.x + self.width * 0.5
        cy = self.y + self.height * 0.5
        self._translate_center.xy = (cx, cy)
        self._scale.xyz = (self._press_scale, self._press_scale, 1)
        self._translate_back.xy = (-cx, -cy)

    def _sync_flare(self, *_):
        self._flare_color.a = self._flare

    def _sync(self, *_):
        r = max(dp(12), min(self.width, self.height) * 0.5)
        self._sync_transform()

        self._shadow.pos = (self.x, self.y - dp(2))
        self._shadow.size = self.size
        self._shadow.radius = [r]

        self._bg.pos = self.pos
        self._bg.size = self.size
        self._bg.radius = [r]

        sheen_h = self.height * 0.48
        self._sheen.pos = (self.x + dp(1), self.top - sheen_h - dp(1))
        self._sheen.size = (max(0, self.width - dp(2)), max(0, sheen_h))
        self._sheen.radius = [r, r, dp(4), dp(4)]

        self._flare_rect.pos = self.pos
        self._flare_rect.size = self.size
        self._flare_rect.radius = [r]

        self._rim.rounded_rectangle = (self.x, self.y, self.width, self.height, r)

    def on_touch_down(self, touch):
        if self.collide_point(*touch.pos) and not self.disabled:
            Animation.cancel_all(self, "_press_scale", "_flare")
            Animation(_press_scale=0.95, _flare=0.14, d=0.07, t="out_quad").start(self)
        return super().on_touch_down(touch)

    def on_touch_up(self, touch):
        if self._press_scale < 1.0 or self._flare > 0.0:
            Animation.cancel_all(self, "_press_scale", "_flare")
            Animation(_press_scale=1.0, _flare=0.0, d=0.22, t="out_back").start(self)
        return super().on_touch_up(touch)


class GlassIconButton(ButtonBehavior, BoxLayout):
    """Circular translucent Liquid Glass icon button (44dp+ touch target)."""

    icon_name = StringProperty("")
    icon_color = StringProperty("#FFFFFF")
    bg_color = ListProperty([1, 1, 1, 0.11])
    rim_color = ListProperty([1, 1, 1, 0.24])
    _press_scale = NumericProperty(1.0)

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.padding = dp(11)
        with self.canvas.before:
            self._push = PushMatrix()
            self._t1 = Translate(0, 0)
            self._sc = Scale(1, 1, 1)
            self._t2 = Translate(0, 0)
            self._bg_col = Color(*self.bg_color)
            self._bg = RoundedRectangle(pos=self.pos, size=self.size, radius=[dp(22)])
            self._rim_col = Color(*self.rim_color)
            self._rim = Line(rounded_rectangle=(self.x, self.y, self.width, self.height, dp(22)), width=1.05)
        with self.canvas.after:
            self._pop = PopMatrix()

        self._icon = SvgIcon(icon_name=self.icon_name, icon_color=self.icon_color)
        self.add_widget(self._icon)

        self.bind(
            pos=self._sync,
            size=self._sync,
            icon_name=self._sync_icon,
            icon_color=self._sync_icon,
            bg_color=self._sync_colors,
            rim_color=self._sync_colors,
            _press_scale=self._sync_transform,
        )

    def _sync_icon(self, *_):
        self._icon.icon_name = self.icon_name
        self._icon.icon_color = self.icon_color

    def _sync_colors(self, *_):
        self._bg_col.rgba = self.bg_color
        self._rim_col.rgba = self.rim_color

    def _sync_transform(self, *_):
        cx = self.x + self.width * 0.5
        cy = self.y + self.height * 0.5
        self._t1.xy = (cx, cy)
        self._sc.xyz = (self._press_scale, self._press_scale, 1)
        self._t2.xy = (-cx, -cy)

    def _sync(self, *_):
        r = min(self.width, self.height) * 0.5
        self._sync_transform()
        self._bg.pos = self.pos
        self._bg.size = self.size
        self._bg.radius = [r]
        self._rim.rounded_rectangle = (self.x, self.y, self.width, self.height, r)

    def on_touch_down(self, touch):
        if self.collide_point(*touch.pos) and not self.disabled:
            Animation.cancel_all(self, "_press_scale")
            Animation(_press_scale=0.90, d=0.07, t="out_quad").start(self)
        return super().on_touch_down(touch)

    def on_touch_up(self, touch):
        if self._press_scale < 1.0:
            Animation.cancel_all(self, "_press_scale")
            Animation(_press_scale=1.0, d=0.22, t="out_back").start(self)
        return super().on_touch_up(touch)


class GlassInput(BoxLayout):
    """Frosted glass text field with leading SVG icon and luminous blue focus rim."""

    hint_text = StringProperty("")
    text = StringProperty("")
    icon_name = StringProperty("")
    password = BooleanProperty(False)
    on_text_cb = ObjectProperty(None, allownone=True)
    on_validate_cb = ObjectProperty(None, allownone=True)

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.orientation = "horizontal"
        self.size_hint_y = None
        self.height = dp(48)
        self.padding = (dp(14), dp(6))
        self.spacing = dp(10)

        with self.canvas.before:
            self._bg_color = Color(1, 1, 1, 0.08)
            self._bg = RoundedRectangle(pos=self.pos, size=self.size, radius=[dp(16)])
            self._rim_color = Color(1, 1, 1, 0.20)
            self._rim = Line(rounded_rectangle=(self.x, self.y, self.width, self.height, dp(16)), width=1.05)

        self._icon = SvgIcon(
            size_hint=(None, None),
            size=(dp(18), dp(18)),
            icon_color="#94A3B8",
            pos_hint={"center_y": 0.5},
        )
        self._input = TextInput(
            multiline=False,
            background_normal="",
            background_active="",
            background_color=(0, 0, 0, 0),
            foreground_color=(0.97, 0.98, 1.0, 1),
            hint_text_color=(0.58, 0.64, 0.74, 0.9),
            cursor_color=(0.38, 0.68, 1.0, 1),
            selection_color=(0.24, 0.55, 0.98, 0.35),
            font_size=dp(14),
            padding=(0, dp(10), 0, dp(8)),
            write_tab=False,
        )

        self.add_widget(self._icon)
        self.add_widget(self._input)

        self._input.bind(
            text=self._on_inner_text,
            focus=self._on_focus,
            on_text_validate=self._on_validate,
        )
        self.bind(
            pos=self._sync,
            size=self._sync,
            hint_text=self._sync_props,
            text=self._sync_text,
            icon_name=self._sync_props,
            password=self._sync_props,
        )
        self._sync_props()

    def _sync_props(self, *_):
        self._input.hint_text = self.hint_text
        self._input.password = self.password
        if self.icon_name:
            self._icon.icon_name = self.icon_name
            self._icon.width = dp(18)
            self._icon.opacity = 1
        else:
            self._icon.width = 0
            self._icon.opacity = 0

    def _sync_text(self, instance, value):
        if self._input.text != value:
            self._input.text = value

    def _on_inner_text(self, instance, value):
        if self.text != value:
            self.text = value
        if self.on_text_cb:
            self.on_text_cb(value)

    def _on_validate(self, *_):
        if self.on_validate_cb:
            self.on_validate_cb(self._input.text)

    def _on_focus(self, instance, focused):
        if focused:
            self._bg_color.rgba = (1, 1, 1, 0.12)
            self._rim_color.rgba = (0.38, 0.68, 1.0, 0.85)
            self._rim.width = 1.4
            self._icon.icon_color = "#60A5FA"
        else:
            self._bg_color.rgba = (1, 1, 1, 0.08)
            self._rim_color.rgba = (1, 1, 1, 0.20)
            self._rim.width = 1.05
            self._icon.icon_color = "#94A3B8"

    def _sync(self, *_):
        self._bg.pos = self.pos
        self._bg.size = self.size
        self._rim.rounded_rectangle = (self.x, self.y, self.width, self.height, dp(16))


class CompactServerRow(ButtonBehavior, BoxLayout):
    """Lightweight server card with 2 GPU instructions for smooth 60fps scrolling."""

    def __init__(self, name: str, meta: str, enabled: bool, **kwargs):
        super().__init__(**kwargs)
        self.orientation = "vertical"
        self.size_hint_y = None
        self.height = dp(82)
        self.padding = (dp(14), dp(10))
        self.spacing = dp(4)

        tint = (0.10, 0.72, 0.45, 0.12) if enabled else (1, 1, 1, 0.075)
        rim = (0.34, 0.90, 0.65, 0.34) if enabled else (1, 1, 1, 0.18)

        with self.canvas.before:
            self._bg_col = Color(*tint)
            self._bg = RoundedRectangle(pos=self.pos, size=self.size, radius=[dp(18)])
            self._rim_col = Color(*rim)
            self._rim = Line(
                rounded_rectangle=(self.x, self.y, self.width, self.height, dp(18)),
                width=1.0,
            )

        top_row = BoxLayout(orientation="horizontal", size_hint_y=None, height=dp(24), spacing=dp(8))
        name_lbl = Label(
            text=name,
            font_size=dp(15),
            bold=True,
            color=(0.98, 0.99, 1.0, 1.0),
            halign="left",
            valign="middle",
            shorten=True,
            shorten_from="right",
        )
        name_lbl.bind(size=lambda w, s: setattr(w, "text_size", (s[0], None)))

        badge = Label(
            text="ACTIVE" if enabled else "OFF",
            font_size=dp(11),
            bold=True,
            color=(0.35, 0.95, 0.64, 1) if enabled else (0.60, 0.68, 0.78, 0.85),
            size_hint=(None, 1),
            width=dp(52),
            halign="right",
            valign="middle",
        )
        badge.bind(size=lambda w, s: setattr(w, "text_size", (s[0], None)))
        top_row.add_widget(name_lbl)
        top_row.add_widget(badge)

        bot_row = BoxLayout(orientation="horizontal", size_hint_y=None, height=dp(22), spacing=dp(8))
        meta_lbl = Label(
            text=meta,
            font_size=dp(12),
            color=(0.66, 0.74, 0.86, 0.92),
            halign="left",
            valign="middle",
            shorten=True,
            shorten_from="right",
        )
        meta_lbl.bind(size=lambda w, s: setattr(w, "text_size", (s[0], None)))

        action_lbl = Label(
            text="Configure >",
            font_size=dp(12),
            bold=True,
            color=(0.45, 0.76, 1.0, 0.98) if not enabled else (0.38, 0.95, 0.68, 0.98),
            size_hint=(None, 1),
            width=dp(82),
            halign="right",
            valign="middle",
        )
        action_lbl.bind(size=lambda w, s: setattr(w, "text_size", (s[0], None)))
        bot_row.add_widget(meta_lbl)
        bot_row.add_widget(action_lbl)

        self.add_widget(top_row)
        self.add_widget(bot_row)
        self.bind(pos=self._sync, size=self._sync)

    def _sync(self, *_):
        self._bg.pos = self.pos
        self._bg.size = self.size
        self._rim.rounded_rectangle = (self.x, self.y, self.width, self.height, dp(18))


class GlassChip(BoxLayout):
    """Compact Liquid Glass item pill with leading SVG icon, text, and SVG close action."""

    text = StringProperty("")
    icon_name = StringProperty("tag")
    accent_hex = StringProperty("#60A5FA")

    def __init__(self, on_remove=None, **kwargs):
        super().__init__(**kwargs)
        self.orientation = "horizontal"
        self.size_hint_y = None
        self.height = dp(42)
        self.padding = (dp(12), dp(4), dp(6), dp(4))
        self.spacing = dp(10)

        with self.canvas.before:
            self._bg_color = Color(1, 1, 1, 0.09)
            self._bg = RoundedRectangle(pos=self.pos, size=self.size, radius=[dp(14)])
            self._rim_color = Color(1, 1, 1, 0.18)
            self._rim = Line(rounded_rectangle=(self.x, self.y, self.width, self.height, dp(14)), width=1.0)

        self._icon = SvgIcon(
            icon_name=self.icon_name,
            icon_color=self.accent_hex,
            size_hint=(None, None),
            size=(dp(16), dp(16)),
            pos_hint={"center_y": 0.5},
        )
        self._label = Label(
            text=self.text,
            font_size=dp(13.5),
            color=(0.95, 0.97, 1.0, 0.96),
            halign="left",
            valign="middle",
            shorten=True,
            shorten_from="right",
        )
        self._label.bind(size=lambda w, s: setattr(w, "text_size", (s[0], None)))

        self._close_btn = GlassIconButton(
            icon_name="close",
            icon_color="#F87171",
            bg_color=[0.94, 0.27, 0.35, 0.16],
            rim_color=[0.98, 0.45, 0.52, 0.35],
            size_hint=(None, None),
            size=(dp(32), dp(32)),
            padding=dp(8),
            pos_hint={"center_y": 0.5},
        )
        if on_remove:
            self._close_btn.bind(on_release=lambda *_: on_remove())

        self.add_widget(self._icon)
        self.add_widget(self._label)
        self.add_widget(self._close_btn)
        self.bind(pos=self._sync, size=self._sync)

    def _sync(self, *_):
        self._bg.pos = self.pos
        self._bg.size = self.size
        self._rim.rounded_rectangle = (self.x, self.y, self.width, self.height, dp(14))


class _DockTab(ButtonBehavior, BoxLayout):
    """Single tab inside the floating Liquid Glass dock."""

    def __init__(self, tab_id: str, title: str, icon_name: str, on_select, **kwargs):
        super().__init__(**kwargs)
        self.tab_id = tab_id
        self.orientation = "vertical"
        self.padding = (dp(4), dp(8))
        self.spacing = dp(3)

        self._icon = SvgIcon(
            icon_name=icon_name,
            icon_color="#94A3B8",
            size_hint=(None, None),
            size=(dp(20), dp(20)),
            pos_hint={"center_x": 0.5},
        )
        self._label = Label(
            text=title,
            font_size=dp(11),
            bold=True,
            color=(0.62, 0.68, 0.78, 0.92),
            size_hint_y=None,
            height=dp(15),
            halign="center",
            valign="middle",
        )
        self.add_widget(self._icon)
        self.add_widget(self._label)
        self.bind(on_release=lambda *_: on_select(self.tab_id))

    def set_active(self, active: bool):
        if active:
            self._icon.icon_color = "#60A5FA"
            self._label.color = (0.96, 0.98, 1.0, 1.0)
        else:
            self._icon.icon_color = "#94A3B8"
            self._label.color = (0.58, 0.65, 0.75, 0.88)


class GlassPillDock(BoxLayout):
    """iOS 26 floating Liquid Glass tab bar with morphing active pill highlight."""

    active_tab = StringProperty("home")
    _pill_x = NumericProperty(0.0)
    _pill_w = NumericProperty(0.0)

    def __init__(self, on_tab_change=None, **kwargs):
        super().__init__(**kwargs)
        self.orientation = "horizontal"
        self.size_hint_y = None
        self.height = dp(64)
        self.padding = dp(6)
        self.spacing = dp(4)
        self._on_tab_change = on_tab_change
        self._tabs: dict[str, _DockTab] = {}

        with self.canvas.before:
            self._shadow_color = Color(0, 0, 0, 0.42)
            self._shadow = RoundedRectangle(pos=self.pos, size=self.size, radius=[dp(32)])

            self._bg_color = Color(0.09, 0.13, 0.22, 0.78)
            self._bg = RoundedRectangle(pos=self.pos, size=self.size, radius=[dp(32)])

            self._sheen_color = Color(1, 1, 1, 0.08)
            self._sheen = RoundedRectangle(pos=self.pos, size=self.size, radius=[dp(32)])

            # Sliding morph pill for active tab
            self._pill_color = Color(0.24, 0.56, 0.98, 0.24)
            self._pill = RoundedRectangle(pos=self.pos, size=(dp(80), dp(52)), radius=[dp(26)])
            self._pill_rim_color = Color(0.55, 0.80, 1.0, 0.42)
            self._pill_rim = Line(rounded_rectangle=(self.x, self.y, dp(80), dp(52), dp(26)), width=1.05)

            self._rim_color = Color(1, 1, 1, 0.24)
            self._rim = Line(rounded_rectangle=(self.x, self.y, self.width, self.height, dp(32)), width=1.1)

        tabs_spec = [
            ("home", "Home", "home"),
            ("servers", "Servers", "server"),
            ("settings", "Settings", "settings"),
        ]
        for tab_id, title, icon in tabs_spec:
            tab = _DockTab(tab_id, title, icon, self.select_tab)
            self._tabs[tab_id] = tab
            self.add_widget(tab)

        self.bind(pos=self._sync, size=self._sync, _pill_x=self._sync_pill, _pill_w=self._sync_pill)
        self._update_tab_styles()

    def select_tab(self, tab_id: str):
        if tab_id not in self._tabs:
            return
        self.active_tab = tab_id
        self._update_tab_styles()
        self._animate_pill_to(tab_id)
        if self._on_tab_change:
            self._on_tab_change(tab_id)

    def _update_tab_styles(self):
        for tid, widget in self._tabs.items():
            widget.set_active(tid == self.active_tab)

    def _animate_pill_to(self, tab_id: str):
        tab = self._tabs.get(tab_id)
        if not tab or tab.width <= 0:
            return
        Animation.cancel_all(self, "_pill_x", "_pill_w")
        Animation(_pill_x=tab.x, _pill_w=tab.width, d=0.28, t="out_back").start(self)

    def _sync_pill(self, *_):
        if self._pill_w <= 0:
            return
        py = self.y + dp(6)
        ph = max(dp(20), self.height - dp(12))
        pr = ph * 0.5
        self._pill.pos = (self._pill_x, py)
        self._pill.size = (self._pill_w, ph)
        self._pill.radius = [pr]
        self._pill_rim.rounded_rectangle = (self._pill_x, py, self._pill_w, ph, pr)

    def _sync(self, *_):
        r = self.height * 0.5
        self._shadow.pos = (self.x, self.y - dp(4))
        self._shadow.size = self.size
        self._shadow.radius = [r]

        self._bg.pos = self.pos
        self._bg.size = self.size
        self._bg.radius = [r]

        sheen_h = self.height * 0.45
        self._sheen.pos = (self.x + dp(2), self.top - sheen_h - dp(1))
        self._sheen.size = (max(0, self.width - dp(4)), max(0, sheen_h))
        self._sheen.radius = [r, r, dp(6), dp(6)]

        self._rim.rounded_rectangle = (self.x, self.y, self.width, self.height, r)

        tab = self._tabs.get(self.active_tab)
        if tab and tab.width > 0:
            self._pill_x = tab.x
            self._pill_w = tab.width
            self._sync_pill()
